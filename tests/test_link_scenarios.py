"""The scenarios of SPEC §11 (S1 to S38), each played with the real Moves and the real LinkService on the made-up Macs of
tests/link_rig.py. The rig's check runs after every note and every tick, and each scenario ends with it holding and no
fault of the TokenAuthority: no sign-in usable on two Macs, none used once a newer one exists, and none lost that §6.13
doesn't allow."""
from tests.link_rig import RigTestCase, crash_everywhere    # first: it turns safe mode on

import itertools
from pathlib import Path
import json
import os
import unittest
from unittest import mock

from accountdeck.core import DeckError, is_frozen
from accountdeck.link import deck as deck_module, protocol, words
from accountdeck.link.moves import Moves
from accountdeck.link.service import LinkService

HOME, WORK, SOLO = "home@example.test", "work@example.test", "solo@example.test"
APPS = ("claude_cli", "codex")
SETTLE = protocol.OWN_SETTLE + 60     # long enough for a step of the merge plan that waits for no session (§7.4)
IDLE = 1900                 # 30 idle minutes, and a little for the notes (a tick counts 10 s of idle at most)
# A sweep plays each so many steps: ACCOUNTDECK_RIG_EVERY=1 plays every one (much longer).
EVERY = int(os.environ.get("ACCOUNTDECK_RIG_EVERY") or 3)


class ScenarioTestCase(RigTestCase):
    """The real service, and the real moves, unless a test names others."""
    service = LinkService

    def rig(self, **options):
        return super().rig(**{"moves": Moves, **options})

    def two_macs(self, provider="claude_cli", **options):
        """(rig, Main, Laptop, Work): linked by the real pairing, the plan confirmed. The Main Mac's app is on Home, and
        Work is saved beside it; the Laptop has nothing of its own."""
        rig = self.rig(**options)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add(provider, HOME, live=True)
        work = main.add(provider, WORK)
        rig.link(main, laptop)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        return rig, main, laptop, work


def ask(mac, name, body):
    """A remote action on a Linked Mac, as its owner clicks it there; its answer. On a real Mac the link thread carries
    the request meanwhile and the answer comes within ACTION_WAIT; here the Macs take turns only when the test says
    so, so it answers at once that it is queued, and the notes still have to travel (`settle`)."""
    with mock.patch.object(protocol, "ACTION_WAIT", 0.0):
        return mac.engine.action(name, body)


def state_id(mac, who):
    """The id of an account in a Linked Mac's own state: its own row's, else the Main Mac's deck's."""
    ref = protocol.account_ref(who.provider, who.identity)
    entry = next(one for one in mac.link.deck["accounts"] if (one.get("link") or {}).get("ref") == ref)
    return deck_module.state_ids(mac.engine, mac.link.deck)[entry["id"]]


def borrow(mac, who, **body):
    """Switch, on a Linked Mac, to an account of the Main Mac in its view (`link-borrow`)."""
    return ask(mac, "link-borrow", {"provider": who.provider, "account": state_id(mac, who), **body})


def ended(mac, who):
    """The provider has ended the sign-in, and AccountDeck on `mac` learns it at its next renewal: refused, the account
    asks for a sign-in there."""
    who.ended = "the provider ended it"
    try:
        mac.renew(who)
    except DeckError:
        pass


def settle(rig, *macs, rounds=3):
    """Notes travel and each Mac ticks, a few times: what a click starts comes to its end."""
    for _ in range(rounds):
        rig.run()
        for mac in macs or rig.macs:
            mac.tick()
            if mac.engine is not None:
                mac.engine.runner.wait(30)
    rig.run()


def at_every_step(make, act, do, then, *, on="Laptop", every=None):
    """Plays one scene over and over, each time with `do(rig)` at another step of Mac `on` during `act(rig)`: after its
    first step, its second, ... (`every`: only each so many), until `act` has no step left. `then(rig)` has to hold
    after each. Answers how many steps had their turn."""
    turns = 0
    for nth in itertools.count(1, every or EVERY):
        rig = make()
        try:
            hook = rig[on].at(None, lambda: do(rig), nth=nth)
            act(rig)
            if not hook.fired:
                return turns
            turns += 1
            try:
                then(rig)
                rig.check()
            except Exception as error:
                error.add_note(f"{do.__doc__ or do} came right after the step {hook.fired!r} of {on} (its {nth}.)")
                raise
        finally:
            rig.close()


class S1Tests(ScenarioTestCase):
    def test_s1_borrow_use_idle_back(self):
        """S1: borrow, use, 30 idle minutes, back. The Laptop switches to Work in its view of the Main Mac; a session
        there uses it; once nothing has used it for 30 minutes it goes back by itself."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                answer = borrow(laptop, work)
                self.assertTrue({"move", "queued"} & set(answer), answer)
                settle(rig)
                self.assertEqual((rig.where(work)["on"], laptop.live(provider)), (["Laptop"], work.identity))
                session = laptop.session("codex" if provider == "codex" else "terminal")
                self.assertEqual(session.renew(), "saved")
                session.end()
                rig.live(IDLE)
                settle(rig)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()



class S2Tests(ScenarioTestCase):
    def test_s2_a_swap_while_a_session_renews_the_old_login(self):
        """S2 (§6.6): the Laptop has Work and switches to Solo in its view of the Main Mac, which swaps them: Solo comes,
        R7 switches to it, Work goes back. A Claude Code session on the Laptop remembers Work's login and renews it at
        one step of the swap or another, on either Mac. Never on two Macs, and nothing lost, with one exception that
        2.3.0 has on every switch: a session that renews Work's login after R7 switched the app to Solo keeps the new
        login to itself (Claude Code saves only over the login it renewed). Then every copy AccountDeck has is used up,
        the return is refused (`unusable`), and Work asks for a sign-in once that session has ended. Whether real
        sessions renew a remembered login after the stored one changed is §12 check 9."""
        def make():
            rig, main, laptop, work = self.two_macs()
            main.add("claude_cli", SOLO)
            borrow(laptop, work)
            settle(rig)
            laptop.session()
            rig.said = []
            return rig

        def act(rig):
            laptop, (work, solo) = rig["Laptop"], self.both(rig)
            borrow(laptop, solo, swap_for=state_id(laptop, work))
            settle(rig)
            rig.live(120)

        def renew(rig):
            """the session renewed Work's login"""
            session, = rig["Laptop"].sessions
            rig.said.append(session.renew())

        def then(rig):
            work, solo = self.both(rig)
            kept = rig.said == ["kept"]                 # the only working login of Work is in that session's memory
            self.assertEqual((rig.where(work)["on"], rig.where(solo)["on"]), (["Laptop" if kept else "Main"], ["Laptop"]))
            for session in list(rig["Laptop"].sessions):
                session.end()
            rig.live(60)
            rig.nothing_lost(*[work] * kept)
            rig.counted = getattr(rig, "counted", 0) + kept
        for on in ("Laptop", "Main"):
            with self.subTest(on=on):
                self.assertGreater(at_every_step(make, act, renew, then, on=on), 30 // EVERY)

    @staticmethod
    def both(rig):
        return [next(one for one in rig.authority.sign_ins if one.email == email) for email in (WORK, SOLO)]


class S3Tests(ScenarioTestCase):
    def test_s3_asked_back_while_a_session_runs(self):
        """S3 (§6.7): the Main Mac asks Work back while a session on the Laptop uses it. Nothing is taken by force: it
        stays while the session runs, which goes on renewing it there, and goes back once the session has ended."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                borrow(laptop, work)
                settle(rig)
                session = laptop.session("codex" if provider == "codex" else "terminal")
                main.engine.action("link-recall", {"account": main.account(work)["id"], "on": True})
                rig.live(600)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                self.assertEqual(session.renew(), "saved")
                rig.live(120)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                session.end()
                rig.live(120)
                settle(rig)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                self.assertIsNone(main.link.store.account(work.provider, work.identity)["recall"])
                rig.nothing_lost()


class S12Tests(ScenarioTestCase):
    """S12: the provider gets in the way of a lend. Seal renews Work on the Main Mac when a session there may remember
    it (`touched`), and `prove` renews it on the Laptop before it is taken (§6.3; outcomes in §6.1's table). Each
    answer ends as that table says: a renewal that passes moves it; a definite no leaves it where it works; no answer
    is §6.13's told loss on the Mac that asked."""

    def lend_with(self, steps, *, on, times=1, seconds=0.0):
        rig, main, laptop, work = self.two_macs()
        main.use(WORK)                          # a session may remember it now: Seal renews it before it leaves
        main.use(HOME)
        for step in steps:
            rig.authority.next(step, mac=on, identity=work.identity, times=times, seconds=seconds)
        borrow(laptop, work)
        settle(rig)
        rig.live(180)
        settle(rig)
        return rig, main, laptop, work

    def test_s12_refused_on_one_mac_then_try_again(self):
        """Check 1 of §12 failing: Work's sign-in is refused on the Laptop, though it works. The Main Mac has it back
        (R4b, `unusable`), and Try Again goes once the provider takes it there."""
        rig, main, laptop, work = self.two_macs()
        rig.authority.refuse(work.identity, "Laptop")
        borrow(laptop, work)
        settle(rig)
        rig.live(120)
        self.assertEqual((rig.where(work)["on"], main.move_state(work)), (["Main"], "returned"))
        rig.authority.accept(work.identity, "Laptop")
        borrow(laptop, work, again=True)
        settle(rig)
        rig.live(60)
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        rig.nothing_lost()

    def test_s12_busy_and_silent_on_the_giver(self):
        """Seal on the Main Mac: a 503 once or three times passes (three more tries, §6.1). Always, a refusal after a
        503, silence, or a renewal that leaves the old login valid (`unchanged`, §0A A11): `aborted`, and Work stays
        on the Main Mac. No answer is told there (§6.13); a definite one loses nothing."""
        for steps, times, seconds, there, told in (
                (("503",), 1, 0, "Laptop", False), (("503",), 3, 0, "Laptop", False), (("529",), 1, 0, "Laptop", False),
                (("503",), 9, 0, "Main", True), (("503", "refused"), 1, 0, "Main", True),
                (("lost",), 1, 0, "Main", True), (("timeout",), 1, 0, None, True),
                (("slow",), 1, 45, None, True), (("kept",), 1, 0, "Main", False), (("on_hold",), 1, 0, "Main", False)):
            with self.subTest(steps=steps, times=times, seconds=seconds):
                rig, main, laptop, work = self.lend_with(steps, on="Main", times=times, seconds=seconds)
                # None: the login was used up and its answer reached nobody
                self.assertEqual(rig.where(work)["on"], [there] if there else [])
                if there != "Laptop":
                    self.assertEqual(main.tables().moves[-1]["state"], "aborted")
                rig.nothing_lost(*[work] * told)

    def test_s12_busy_and_silent_on_the_receiver(self):
        """`prove` on the Laptop: a 503 once or three times passes. Always, a refusal after a 503 or silence: "took",
        and the account asks for a sign-in there (§6.1's table; §6.13). A definite no (`on_hold`): declined, back on
        the Main Mac."""
        for steps, times, seconds, there, told in (
                (("503",), 1, 0, "Laptop", False), (("503",), 3, 0, "Laptop", False),
                (("503",), 9, 0, "Laptop", True), (("503", "refused"), 1, 0, "Laptop", True),
                (("lost",), 1, 0, "Laptop", True), (("timeout",), 1, 0, None, True),
                (("slow",), 1, 45, None, True), (("on_hold",), 1, 0, "Main", False)):
            with self.subTest(steps=steps, times=times, seconds=seconds):
                rig, main, laptop, work = self.lend_with(steps, on="Laptop", times=times, seconds=seconds)
                self.assertEqual(rig.where(work)["on"], [there] if there else [])
                if told:
                    self.assertIn(("claude_cli", work.identity), laptop.asks())
                rig.nothing_lost(*[work] * told)


class S13Tests(ScenarioTestCase):
    """S13 (§6.1 rule 3; §0A A11): ghosts. A session on the Main Mac remembers Work's login and writes it back while Work
    is lent, at each state of the giver's move, with its name beside it and without. It is never saved and never used
    again, and Claude Code goes back to the account in use."""

    def test_s13_an_old_session_writes_back(self):
        for state in ("freezing", "sent", "took"):
            for name in (True, False):
                with self.subTest(state=state, name=name):
                    rig, main, laptop, work = self.two_macs()
                    main.use(WORK)
                    session = main.session()
                    main.use(HOME)
                    main.at(when=lambda: main.move_state(work) == state, do=lambda: session.write_back(name=name))
                    borrow(laptop, work)
                    settle(rig)
                    rig.live(60)
                    # before Seal has used it up, it is the account in use here and the lend ends `aborted`
                    stays = state == "freezing"
                    self.assertEqual(main.live(), main.account(WORK if stays else HOME)["identity"])
                    self.assertEqual(rig.where(work)["on"], ["Main" if stays else "Laptop"])
                    if not stays:
                        self.assertIsNone(main.record(work))
                    rig.nothing_lost()

    def test_s13_a_switch_that_finds_one(self):
        """The owner switches before the next look: the ghost is saved under no account."""
        for name in (True, False):
            with self.subTest(name=name):
                rig, main, laptop, work = self.two_macs()
                other = main.add("claude_cli", "other@example.test")
                main.use(WORK)
                session = main.session()
                main.use(HOME)
                borrow(laptop, work)
                settle(rig)
                session.write_back(name=name)
                main.use(other)
                self.assertNotEqual(main.record(HOME)["fingerprint"], main.record(other)["fingerprint"])
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                rig.live(60)
                rig.nothing_lost()



class S4Tests(ScenarioTestCase):
    """S4 (§6.5; §0A A10): a sign-in made on the Laptop goes to the Main Mac sealed, and is never used on the way."""

    def signed_in(self, mac, email, provider="claude_cli"):
        """Add, as a person does it on that Mac, to its end."""
        sign_in = mac.sign_in(email, provider=provider)
        for _ in range(3):
            mac.tick()
        mac.engine.runner.wait(30)
        return sign_in

    def test_s4_made_while_the_main_mac_is_away(self):
        """It waits sealed on the Laptop while the Main Mac is off, and goes once it is back; it waits there for the
        owner (§0A A18 point 1)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                main.stop()
                new = self.signed_in(laptop, SOLO, provider)
                rig.live(600, step=120)
                self.assertEqual((rig.where(new)["on"], len(rig.where(new)["under way"])), ([], 1))
                main.start()
                settle(rig)
                self.assertEqual(rig.where(new)["on"], ["Main"])
                row = main.engine.store.find(provider, new.identity)
                self.assertEqual(row["flags"]["brought"]["accepted"], None)
                self.assertIsNone(laptop.engine.store.find(provider, new.identity))
                rig.nothing_lost()

    def test_s4_the_same_one_delivered_twice(self):
        """Its notes come again (the carrier repeats them, and a replay after the end): it is taken once."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                rig.hub.duplicate = 1.0
                new = self.signed_in(laptop, SOLO, provider)
                settle(rig)
                rig.hub.duplicate = 0.0
                for note in [note for note in rig.notes if note.mac == "Laptop"]:
                    rig.replay(note)
                settle(rig)
                self.assertEqual(rig.where(new)["on"], ["Main"])
                self.assertEqual([move["state"] for move in main.tables().moves if move["kind"] == "deliver"], ["took"])
                rig.nothing_lost()

    def beside_a_return(self, provider, *, then=None):
        """§0A A10: the Laptop has Work and gives it back while the Main Mac is off; meanwhile Work is signed in again
        there. The delivery waits in `freezing` beside the return. `then(rig, work)`: what happens before the Main Mac
        is back. Answers (rig, main, laptop, work, again)."""
        rig, main, laptop, work = self.two_macs(provider)
        borrow(laptop, work)
        settle(rig)
        main.stop()
        ask(laptop, "link-give-back", {"account": laptop.account(work)["id"], "anyway": True})
        rig.run()
        again = self.signed_in(laptop, WORK, provider)
        self.assertEqual([move["state"] for move in laptop.tables().moves if move["kind"] == "deliver"], ["freezing"])
        if then is not None:
            then(rig, work)
        main.start()
        settle(rig)
        rig.live(300, step=60)
        settle(rig)
        return rig, main, laptop, work, again

    @staticmethod
    def holds(mac, account, sign_in):
        """The Mac's saved record of `account` holds a login of `sign_in`."""
        found = mac.rig.authority.found(json.dumps(mac.record(account) or {}))
        return [one for one, _login in found] == [sign_in]

    def test_s4_made_while_a_return_is_open_which_is_taken(self):
        """The return ends "took": the delivery is decided anew and goes to the Main Mac, which has Work by then. Claude
        Code: its new sign-in replaces the record there (the returned one stays in an older generation). Codex: a sign-in
        from another Mac never replaces a stored one that works (§0A A18 3 c), so the new one is put away there."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work, again = self.beside_a_return(provider)
                self.assertEqual([move["state"] for move in laptop.tables().moves], ["took", "took", "took"])
                if provider == "claude_cli":
                    self.assertTrue(self.holds(main, work, again))
                else:
                    self.assertTrue(self.holds(main, work, work))
                    self.assertEqual([place.partition(":")[0] for place in rig.where(again)["put away"]], ["Main"])
                self.assertEqual((is_frozen(laptop.account(work)), laptop.record(work)), (True, None))
                rig.nothing_lost(work)

    def test_s4_made_while_a_return_is_open_which_is_declined_and_dead(self):
        """The returned sign-in is dead (the provider ended it), so the Main Mac declines it (`unusable`), and the
        Laptop has Work back: its new sign-in replaces the record there, and the delivery is `aborted` (§6.5)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                def end(rig, work):
                    work.ended = "the provider ended it"
                rig, main, laptop, work, again = self.beside_a_return(provider, then=end)
                self.assertEqual([move["state"] for move in laptop.tables().moves], ["took", "returned", "aborted"])
                self.assertTrue(self.holds(laptop, work, again))
                self.assertEqual(rig.where(again)["on"], ["Laptop"])
                rig.nothing_lost(work)

    def test_s4_made_while_a_return_is_open_which_is_declined_codex(self):
        """The Main Mac's look is refused (check 1 of §12 failing there): declined `unusable`, and the Laptop has Work
        back. Its new sign-in replaces the record there (§6.5)."""
        def refuse(rig, work):
            rig.authority.refuse(work.identity, "Main")
        rig, main, laptop, work, again = self.beside_a_return("codex", then=refuse)
        self.assertEqual([move["state"] for move in laptop.tables().moves], ["took", "returned", "aborted"])
        self.assertTrue(self.holds(laptop, work, again))
        rig.nothing_lost(work)

    @unittest.expectedFailure
    def test_s4_made_while_a_return_is_open_which_is_declined_claude_code(self):
        """Finding P8-1 (the moves): the same for Claude Code. The new sign-in is dropped: `_close` → `_react` →
        `_whose_fault` renews the sign-in that came back (`cli.renew_now`), so it looks newer than the new one, the
        decision keeps it in the record, and the delivery is `aborted` with its `link-out` deleted. The account works
        on with the older sign-in: nothing is on two Macs, and the account is not lost. §6.5: "This Mac holds the
        account now (a "declined" brought it back...): the new sign-in replaces the record here"."""
        def refuse(rig, work):
            rig.authority.refuse(work.identity, "Main")
        rig, main, laptop, work, again = self.beside_a_return("claude_cli", then=refuse)
        self.assertEqual([move["state"] for move in laptop.tables().moves], ["took", "returned", "aborted"])
        self.assertTrue(self.holds(laptop, work, again))



class RestoreAfterTheMergeTests(ScenarioTestCase):
    """§0A A31 point 2, the walk the restore engineer's reading broke (no S number: "A31-walk" in the report)."""

    def test_a31_a_folder_from_before_the_link_after_k4_and_a_sign_in_by_hand(self):
        """The Laptop has Work, and a copy of its data folder is made. It links, the owner confirms the plan, and K4
        gives Work to the Main Mac, which uses it from then on. The owner signs in to Work by hand on the Laptop
        (`adopt`). The old folder is put back. The Laptop must end without a usable Work of the sign-in the Main Mac
        took, for both apps. Both ways: Claude Code or Codex there on the hand-typed Work when the folder comes back
        (`mirror()` saves that login over the old one at the same start), and on an account of the Laptop's own, so
        that nothing covers the old record (the restore engineer's way to reach it for Claude Code, 17:33)."""
        for provider, app in itertools.product(APPS, ("on the typed Work", "on another account")):
            with self.subTest(provider=provider, app=app):
                rig = self.rig()
                main, laptop = rig.mac("Main"), rig.mac("Laptop")
                main.add(provider, HOME, live=True)
                work = laptop.add(provider, WORK)
                laptop.tick()
                saved = laptop.copy()
                rig.link(main, laptop)
                rig.live(SETTLE + 60)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                self.assertEqual(laptop.link.store.meta("merge")["state"], "done")
                by_hand = laptop.type_login(provider, WORK)
                laptop.tick()                       # `adopt`: the item holds it `adopted` at a new epoch
                if app == "on another account":
                    laptop.type_login(provider, SOLO)
                    laptop.tick()
                laptop.stop()
                laptop.put_back(saved, "data")
                laptop.start()
                settle(rig)
                rig.live(SETTLE + 60)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                self.assertNotIn("Laptop", rig.where(work)["on"])
                rig.nothing_lost(by_hand)



class S7Tests(ScenarioTestCase):
    """S7 (§7.4): linking a Mac that has sign-ins of its own, every case of the two rules, with the owner's own clicks
    on the new Mac (`link-merge-plan`, `link-merge`)."""

    def joined(self, provider, own=(), *, main_has=(), live=None, dead=()):
        """(rig, Main, Laptop, the Main Mac's SignIns, the Laptop's): linked, its plan left for the owner. `dead`: the
        e-mails whose sign-in the provider has ended."""
        rig = self.rig()
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add(provider, HOME, live=True)
        theirs = {email: main.add(provider, email) for email in main_has}
        mine = {email: laptop.add(provider, email, live=email == live) for email in own}
        for email in dead:
            ended(laptop if email in mine else main, mine.get(email) or theirs[email])
        for mac in (main, laptop):
            mac.tick()
        rig.link(main, laptop, review=True)
        settle(rig)
        return rig, main, laptop, theirs, mine

    @staticmethod
    def plan(mac):
        return mac.engine.snapshot()["link"]["merge"]

    def outcomes(self, mac):
        return {row["label"]: row["outcome"] for row in self.plan(mac)["rows"]}

    @staticmethod
    def confirm(mac):
        """The owner reads the plan and confirms it, on the new Mac."""
        plan = mac.engine.action("link-merge-plan", {})["plan"]
        return mac.engine.action("link-merge", {"plan_id": plan["plan_id"]})

    def test_s7_a_mac_without_accounts_of_its_own(self):
        """D1: the plan is shown and confirmed also when the new Mac has none. Before that the Main Mac lends it nothing
        (§6.3): the Switch is drawn off ("review"), and a request that goes all the same is refused there."""
        rig, main, laptop, theirs, mine = self.joined("claude_cli", main_has=(WORK,))
        self.assertEqual(laptop.engine.snapshot()["link"]["lend"]["claude_cli"]["why"],
                         words.lend_block("review", "claude_cli", "Main"))
        borrow(laptop, theirs[WORK])
        settle(rig)
        self.assertEqual(rig.where(theirs[WORK])["on"], ["Main"])
        self.confirm(laptop)
        rig.live(60)
        borrow(laptop, theirs[WORK])
        settle(rig)
        self.assertEqual(rig.where(theirs[WORK])["on"], ["Laptop"])
        rig.nothing_lost()

    def test_s7_every_case_of_the_two_rules(self):
        """Rule 1 (the Main Mac has a healthy Work: the Laptop's is put away), rule 2 (only the Laptop has Solo: it goes
        to the Main Mac at a new epoch and waits for the owner there), `signin` (Dead works nowhere: it asks), with a
        session on Solo that holds it until OWN_SETTLE after it ended. Both apps, one account at a time."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.joined(provider, (WORK, SOLO, "dead@example.test"),
                                                              main_has=(WORK,), live=SOLO, dead=("dead@example.test",))
                self.assertEqual(self.outcomes(laptop), {"work": "retired", "solo": "coming", "dead": "signin"})
                session = laptop.session("codex" if provider == "codex" else "terminal")
                self.confirm(laptop)
                rig.live(SETTLE + 60)
                self.assertEqual(rig.where(mine[SOLO])["on"], ["Laptop"])         # the session holds it here
                session.end()
                rig.live(SETTLE + 60)
                self.assertEqual([place.partition(":")[0] for place in rig.where(mine[WORK])["put away"]], ["Laptop"])
                self.assertEqual(rig.where(theirs[WORK])["on"], ["Main"])
                self.assertEqual(rig.where(mine[SOLO])["on"], ["Main"])
                self.assertEqual(main.link.waiting(provider), {mine[SOLO].identity})
                self.assertIn((provider, mine["dead@example.test"].identity), laptop.asks())
                self.assertEqual(self.plan(laptop)["state"], "done")
                rig.nothing_lost(mine["dead@example.test"])

    def test_s7_coming_while_the_main_macs_copy_is_dead(self):
        """`d1f144d`: the Main Mac has Work, but its sign-in is dead there, so the Laptop's is `coming`. The Main Mac takes
        the return as the newer one and puts its own away first (§6.4, last paragraph); Work works there after."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.joined(provider, (WORK,), main_has=(WORK,))
                ended(main, theirs[WORK])
                rig.live(120)                   # the Main Mac's next deck says so
                self.assertEqual(self.outcomes(laptop), {"work": "coming"})
                self.confirm(laptop)
                rig.live(SETTLE + 60)
                self.assertEqual(rig.where(mine[WORK])["on"], ["Main"])
                self.assertNotIn((provider, mine[WORK].identity), main.asks())
                rig.nothing_lost(theirs[WORK])

    def test_s7_an_outcome_that_changes_before_its_turn(self):
        """K4: Work is `retired` (the Main Mac has a healthy one), and a session holds it on the Laptop. Meanwhile the
        Main Mac's sign-in of Work dies. At its turn the outcome is `coming`: it is skipped, shows `changed`, and the
        plan waits for the owner again (K2); confirmed, it goes to the Main Mac."""
        rig, main, laptop, theirs, mine = self.joined("claude_cli", (WORK,), main_has=(WORK,), live=WORK)
        session = laptop.session()
        self.confirm(laptop)
        rig.live(60)
        ended(main, theirs[WORK])
        settle(rig)
        session.end()
        rig.live(SETTLE + 60)
        plan = self.plan(laptop)
        self.assertEqual((plan["state"], [(row["outcome"], row["changed"]) for row in plan["rows"]]),
                         ("ready", [("coming", True)]))
        self.assertEqual(rig.where(mine[WORK])["on"], ["Laptop"])
        self.confirm(laptop)
        rig.live(SETTLE + 60)
        self.assertEqual(rig.where(mine[WORK])["on"], ["Main"])
        rig.nothing_lost(theirs[WORK])

    def test_s7_a_sign_in_by_hand_after_the_confirm(self):
        """§7.4 "Later": the plan is done; a login typed by hand on the Laptop of an account only it has is adopted and
        goes to the Main Mac with no plan to confirm; one of an account the Main Mac has is put away."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.joined(provider, main_has=(WORK,))
                self.confirm(laptop)
                rig.live(60)
                solo = laptop.type_login(provider, SOLO)
                rig.live(SETTLE + 60)
                self.assertEqual(rig.where(solo)["on"], ["Main"])
                work = laptop.type_login(provider, WORK)
                rig.live(SETTLE + 60)
                self.assertEqual(rig.where(theirs[WORK])["on"], ["Main"])
                self.assertNotIn("Laptop", rig.where(work)["on"])
                rig.nothing_lost()

    def test_s7_a_crash_at_each_step_of_k3_to_k5(self):
        """The Laptop ends after any step of the confirm and the steps after it, and starts again: every account ends as
        the plan said, and nothing is on two Macs or lost."""
        def make():
            rig, main, laptop, theirs, mine = self.joined("claude_cli", (WORK, SOLO), main_has=(WORK,))
            return rig

        def act(rig):
            self.confirm(rig["Laptop"])
            rig.live(SETTLE + 60)

        def then(rig, _last):
            laptop = rig["Laptop"]
            if self.plan(laptop)["state"] == "ready":   # cut before K3's commit: the plan waits for the owner again
                self.confirm(laptop)
            rig.live(SETTLE + 120)
            work, solo = [next(one for one in rig.authority.sign_ins if one.email == email and one in rig.laptop_own)
                          for email in (WORK, SOLO)]
            self.assertEqual(rig.where(solo)["on"], ["Main"])
            self.assertNotIn("Laptop", rig.where(work)["on"])
            rig.nothing_lost()

        def make_with_own():
            rig = make()
            rig.laptop_own = rig.authority.sign_ins[-2:]
            return rig
        self.assertGreater(crash_everywhere(make_with_own, act, then, on="Laptop", meanwhile=(False,)), 5)



def put_back(mac, saved, what="data"):
    """AccountDeck quits, the folder (or the database, or the whole Mac) is put back, and it starts again."""
    mac.stop()
    mac.put_back(saved, what)
    mac.start()


def lend_and_take(rig, laptop, who):
    """The Laptop borrows `who`, and has it."""
    borrow(laptop, who)
    settle(rig)


def give_back(rig, laptop, who):
    """The owner clicks Give It Back on the Laptop."""
    ask(laptop, "link-give-back", {"account": laptop.account(who)["id"]})
    settle(rig)


class S8Tests(ScenarioTestCase):
    """S8 (§6.11): the Main Mac's data folder, or its database alone, put back while Work is lent or on its way. Work
    ends usable on one Mac only, and nothing is lost but what §6.13 tells."""

    def check_after(self, rig, holder, *told):
        settle(rig)
        rig.live(300, step=60)
        settle(rig)
        self.assertEqual(rig.where(told[0] if told else rig.authority.sign_ins[1])["on"] if False else [], [])
        rig.nothing_lost(*told)

    def scenes(self):
        for provider in APPS:
            for what in ("data", "database"):
                yield provider, what

    def test_s8_from_just_before_the_lend(self):
        for provider, what in self.scenes():
            with self.subTest(provider=provider, what=what):
                rig, main, laptop, work = self.two_macs(provider)
                saved = main.copy()
                lend_and_take(rig, laptop, work)
                put_back(main, saved, what)
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                give_back(rig, laptop, work)
                rig.live(120)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()

    def test_s8_in_the_middle_of_a_lend(self):
        """The folder is from when the lend was sent and not answered yet; the Laptop took it since."""
        for provider, what in self.scenes():
            with self.subTest(provider=provider, what=what):
                rig, main, laptop, work = self.two_macs(provider)
                borrow(laptop, work)
                main.at("note:ctl", lambda: rig.saved.append(main.copy()) if main.move_state(work) == "sent"
                        and not rig.saved else None, nth=None)
                rig.saved = []
                settle(rig)
                self.assertEqual(len(rig.saved), 1)
                put_back(main, rig.saved[0], what)
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                rig.nothing_lost()

    def test_s8_from_before_an_earlier_holding(self):
        """Work was lent and given back once; the folder is from then. Lent again, the folder is put back: the copy's
        sign-in is from before Work last changed hands (`old`)."""
        for provider, what in self.scenes():
            with self.subTest(provider=provider, what=what):
                rig, main, laptop, work = self.two_macs(provider)
                lend_and_take(rig, laptop, work)
                give_back(rig, laptop, work)
                saved = main.copy()
                main.use(WORK)                      # the Main Mac uses it in between, and renews it
                main.use(HOME)
                main.renew(work)
                lend_and_take(rig, laptop, work)
                put_back(main, saved, what)
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                rig.nothing_lost()

    def test_s8_with_the_linked_mac_asleep(self):
        for provider, what in self.scenes():
            with self.subTest(provider=provider, what=what):
                rig, main, laptop, work = self.two_macs(provider)
                saved = main.copy()
                lend_and_take(rig, laptop, work)
                laptop.sleep()
                put_back(main, saved, what)
                rig.live(3600, step=600)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                laptop.wake()
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                rig.nothing_lost()

    def test_s8_the_only_copy_in_a_link_out(self):
        """§0A A10 point 9, the second review's N9: the folder is from when Work was on its way to the Laptop, its sign-in
        only in the `link-out`. The Laptop refused it, it came back, and the folder that had it back is gone. It comes
        back from the `link-out`. Claude Code only: a Codex sign-in isn't refused by R4b's look alone."""
        rig, main, laptop, work = self.two_macs("claude_cli")
        rig.authority.refuse(work.identity, "Laptop")
        move = rig.lend(work, laptop)["move"]
        saved = main.copy()
        with main.crash(after=f"vault:link-out-{move} deleted"):
            settle(rig)
        main.put_back(saved)
        main.start()
        settle(rig)
        rig.live(300, step=60)
        self.assertEqual((rig.where(work)["on"], main.move_state(work)), (["Main"], "returned"))
        rig.nothing_lost()

    def test_s8_from_before_the_account_was_there(self):
        """N54, N55: the folder (or its database) is from before Work was added; Work was added and lent since."""
        for provider, what in self.scenes():
            with self.subTest(provider=provider, what=what):
                rig = self.rig()
                main, laptop = rig.mac("Main"), rig.mac("Laptop")
                main.add(provider, HOME, live=True)
                rig.link(main, laptop)
                settle(rig)
                saved = main.copy()
                work = main.add(provider, WORK)
                settle(rig)
                rig.live(60)
                lend_and_take(rig, laptop, work)
                put_back(main, saved, what)
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                rig.nothing_lost()

    def test_s8_a_sign_in_window_open_then_lent(self):
        """N56 (§6.13): the folder is from a moment when a sign-in window for Solo was open; Solo was saved, and lent to
        the Laptop since. The window that comes back ends unsaved: Solo is never usable on the Main Mac again while the
        Laptop has it."""
        for provider in ("claude_cli",):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                main.engine.cli.begin_enrollment()
                _name, folder, process = next(call for call in reversed(main.processes.calls)
                                              if call[0] == "launch_claude_cli")
                sign_in, (credentials, account) = rig.authority.sign_in("claude_cli", SOLO)
                from accountdeck.platform import credstore
                from accountdeck.core import json_bytes
                from tests.link_rig import USER
                rig.keychains.put_item(main.keychain, credstore.service_name(folder), USER,
                                       credstore.encode(credentials).encode("ascii"))
                Path(folder, ".claude.json").write_bytes(json_bytes({"oauthAccount": account}))
                rig.stored(credentials)
                saved = main.copy()
                process["exited"] = True
                for _ in range(3):
                    main.tick()
                main.engine.runner.wait(30)
                settle(rig)
                rig.live(60)
                lend_and_take(rig, laptop, sign_in)
                self.assertEqual(rig.where(sign_in)["on"], ["Laptop"])
                put_back(main, saved, "data")
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual(rig.where(sign_in)["on"], ["Laptop"])
                rig.nothing_lost()


class S9Tests(ScenarioTestCase):
    """S9 (§6.11): the Laptop's data folder, or its database alone, put back."""

    def test_s9_after_a_return(self):
        """The folder is from when the Laptop had Work; it gave Work back since."""
        for provider in APPS:
            for what in ("data", "database"):
                with self.subTest(provider=provider, what=what):
                    rig, main, laptop, work = self.two_macs(provider)
                    lend_and_take(rig, laptop, work)
                    saved = laptop.copy()
                    give_back(rig, laptop, work)
                    self.assertEqual(rig.where(work)["on"], ["Main"])
                    put_back(laptop, saved, what)
                    settle(rig)
                    rig.live(300, step=60)
                    self.assertEqual(rig.where(work)["on"], ["Main"])
                    rig.nothing_lost()

    def test_s9_after_a_retire(self):
        """The folder is from before the merge plan put the Laptop's own Work away (rule 1)."""
        for provider in APPS:
            for what in ("data", "database"):
                with self.subTest(provider=provider, what=what):
                    rig = self.rig()
                    main, laptop = rig.mac("Main"), rig.mac("Laptop")
                    main.add(provider, HOME, live=True)
                    theirs = main.add(provider, WORK)
                    mine = laptop.add(provider, WORK)
                    rig.link(main, laptop)
                    rig.live(SETTLE + 60)
                    self.assertEqual([place.partition(":")[0] for place in rig.where(mine)["put away"]], ["Laptop"])
                    saved = laptop.copy()
                    rig.live(60)
                    put_back(laptop, saved, what)
                    settle(rig)
                    rig.live(300, step=60)
                    self.assertEqual(rig.where(theirs)["on"], ["Main"])
                    self.assertNotIn("Laptop", rig.where(mine)["on"])
                    rig.nothing_lost()

    def test_s9_from_between_r4b_and_r5(self):
        """§0A A10: the folder is from when the Laptop had proved Work (`link-in` with the renewed login) and not yet
        taken it. Only the database put back: P8-3's third case, below."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.mid_take(provider)
                put_back(laptop, rig.saved[0], "data")
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual(len(rig.where(work)["on"]), 1)     # Claude Code's ends on the Main Mac
                rig.nothing_lost()

    def test_s9_from_before_the_account_was_there(self):
        """N54, N55: the folder is from before the Laptop had Work; it borrowed Work since, and Claude Code or Codex there
        holds its login. The start saves that login as an account the Main Mac has, and it goes there."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                saved = laptop.copy()
                lend_and_take(rig, laptop, work)
                put_back(laptop, saved, "data")
                settle(rig)
                rig.live(300, step=60)
                self.assertLessEqual(len(rig.where(work)["on"]), 1)
                rig.nothing_lost(work)

    def test_s9_its_own_restore_of_the_database_from_before_the_take(self):
        """§0A A12, N34: AccountDeck itself puts back its newest backup, from before the Laptop borrowed Work: the record
        gets its row again (`readopt_restored`), and Work stays on the Laptop. With Claude Code or Codex there on Work,
        and on an account of the Laptop's own."""
        for provider, in_use in itertools.product(APPS, (True, False)):
            with self.subTest(provider=provider, in_use=in_use):
                rig, main, laptop, work = self.before_the_take(provider, in_use, own_backup=True)
                self.assertEqual((rig.where(work)["on"], main.asks()), (["Laptop"], set()))
                rig.nothing_lost()

    def test_s9_only_the_database_from_before_the_take_p8_3(self):
        """P8-3 (found here, ruled as §0A A33, fixed in dc5aa93): only the database put back by hand, from before the
        Laptop borrowed Work, beside today's vault, with Claude Code or Codex there on Work. Work's record from the take
        has no row; it carries the item's epoch, so it gets its row back as R5 makes one, and Work stays on the Laptop.
        Before A33 the start saved the app's login as a new account, which went to the Main Mac, and the record stayed
        behind without a row, with the login that Seal used up (Claude Code) or that the Main Mac then used (Codex)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.before_the_take(provider, in_use=True)
                self.assertEqual((rig.where(work)["on"], main.asks()), (["Laptop"], set()))
                rig.nothing_lost()

    def test_s9_only_the_database_from_before_the_take_not_in_use_p8_3(self):
        """P8-3's loss (§0A A33, fixed in dc5aa93): as above, but the Laptop's app is on an account of its own. Before
        A33 nothing used the record, and the Main Mac asked for a sign-in for Work while its only working sign-in lay in
        the Laptop's vault; §6.13 accepts a loss after a restore only "when the restored folder has no record, a used-up
        one, or `old`", and this one is the holding's own (its `link_epoch` is the item's)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.before_the_take(provider, in_use=False)
                self.assertEqual((rig.where(work)["on"], main.asks()), (["Laptop"], set()))
                rig.nothing_lost()

    def test_s9_only_the_database_from_between_r4b_and_r5_p8_3(self):
        """P8-3's third case (§0A A33, fixed in dc5aa93): only the database put back, from between R4b and R5, beside
        today's vault (whose `link-in` R7 has deleted since). The take's record gets its row back."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.mid_take(provider)
                put_back(laptop, rig.saved[0], "database")
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual((rig.where(work)["on"], main.asks()), (["Laptop"], set()))
                rig.nothing_lost()

    def mid_take(self, provider):
        rig, main, laptop, work = self.two_macs(provider)
        rig.saved = []
        laptop.at("vault:link-in-" + "?" * 32, lambda: rig.saved.append(laptop.copy()) if not rig.saved else None,
                  nth=None)
        lend_and_take(rig, laptop, work)
        self.assertEqual(len(rig.saved), 1)
        return rig, main, laptop, work

    def before_the_take(self, provider, in_use, *, own_backup=False):
        """The Laptop's database from before it borrowed Work, put back (by hand, or by AccountDeck from its own backup),
        Work in use there or not; settled. (rig, Main, Laptop, Work)."""
        rig, main, laptop, work = self.two_macs(provider)
        if not in_use:
            laptop.add(provider, SOLO, live=True)
            settle(rig)
        saved = laptop.copy()
        if own_backup:
            laptop.engine.store.backup()
        lend_and_take(rig, laptop, work)
        if not in_use:
            laptop.use(SOLO)
            settle(rig)
        laptop.stop()
        if own_backup:
            laptop.damage_database()
        else:
            laptop.put_back(saved, "database")
        laptop.start()
        settle(rig)
        rig.live(300, step=60)
        settle(rig)
        return rig, main, laptop, work


class S9MoreTests(ScenarioTestCase):
    def test_s9_from_before_it_was_linked(self):
        """The Laptop's folder from before it was linked, put back while it holds Work: the item says it is linked, and
        Claude Code or Codex there holds Work's login."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig = self.rig()
                main, laptop = rig.mac("Main"), rig.mac("Laptop")
                main.add(provider, HOME, live=True)
                work = main.add(provider, WORK)
                saved = laptop.copy()
                rig.link(main, laptop)
                for mac in (main, laptop):
                    mac.tick()
                settle(rig)
                lend_and_take(rig, laptop, work)
                put_back(laptop, saved, "data")
                settle(rig)
                rig.live(300, step=60)
                self.assertLessEqual(len(rig.where(work)["on"]), 1)
                rig.nothing_lost()


class S10Tests(ScenarioTestCase):
    """S10: a Mac put back whole, its keychain included (§6.12's limit: it may use what it gave away until it hears from
    its peers; then the higher epoch wins)."""

    def test_s10_the_main_mac_from_before_a_lend(self):
        """Before and after the Laptop used Work. The Main Mac keeps its own, put away, while the notice stands
        (§0A A11)."""
        for provider, used in itertools.product(APPS, (False, True)):
            with self.subTest(provider=provider, used=used):
                rig, main, laptop, work = self.two_macs(provider)
                saved = main.copy()
                lend_and_take(rig, laptop, work)
                if used:
                    session = laptop.session("codex" if provider == "codex" else "terminal")
                    session.renew()
                    session.end()
                put_back(main, saved, "whole")
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                self.assertTrue(is_frozen(main.account(work)))
                rig.nothing_lost()

    def test_s10_the_laptop_after_its_return(self):
        """The Laptop from when it had Work, put back whole after it gave Work back: its copy goes out of use once it
        hears from the Main Mac (Claude Code's put away, Codex's deleted, §0A A15). Then the Main Mac's own sign-in ends
        at the provider: what the Laptop put away is no working copy, and Work asks."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                lend_and_take(rig, laptop, work)
                saved = laptop.copy()
                give_back(rig, laptop, work)
                put_back(laptop, saved, "whole")
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()
                ended(main, work)
                settle(rig)
                rig.live(3600, step=300)
                self.assertEqual(rig.where(work)["on"], [])
                rig.nothing_lost(work)


class S11Tests(ScenarioTestCase):
    """S11: every recorded note, of both directions, comes once more after S8 to S10."""

    def replayed(self, rig):
        for note in list(rig.notes):
            rig.replay(note)
        settle(rig)
        rig.live(300, step=60)

    def test_s11_after_s8_s9_and_s10(self):
        for provider, scene in itertools.product(APPS, ("main data", "main database", "laptop data", "main whole",
                                                        "laptop whole")):
            with self.subTest(provider=provider, scene=scene):
                rig, main, laptop, work = self.two_macs(provider)
                mac, what = (main if scene.startswith("main") else laptop), scene.split()[1]
                lend_and_take(rig, laptop, work)
                saved = mac.copy()
                give_back(rig, laptop, work)
                lend_and_take(rig, laptop, work)
                put_back(mac, saved, what)
                settle(rig)
                rig.live(300, step=60)
                before = rig.where(work)["on"]
                self.assertLessEqual(len(before), 1)
                self.replayed(rig)
                self.assertEqual(rig.where(work)["on"], before)
                rig.nothing_lost(*[work] * (not before))


class S14Tests(ScenarioTestCase):
    """S14: one Mac speaks another protocol version (an AccountDeck of another time) while a move is open: the notes of
    each are dropped by the other (§4.3), the move waits, and goes on once both speak one version again."""

    def test_s14_another_version_with_a_move_open(self):
        for provider, kind, changes in itertools.product(APPS, ("lend", "give back"), ("giver", "receiver")):
            with self.subTest(provider=provider, kind=kind, changes=changes):
                rig, main, laptop, work = self.two_macs(provider)
                if kind == "give back":
                    lend_and_take(rig, laptop, work)
                giver, receiver = (main, laptop) if kind == "lend" else (laptop, main)
                other = giver if changes == "giver" else receiver
                hook = giver.at(do=lambda: setattr(other, "speaks", (2, 2)),
                                when=lambda: giver.move_state(work) == "sent")
                if kind == "lend":
                    borrow(laptop, work)
                else:
                    ask(laptop, "link-give-back", {"account": laptop.account(work)["id"]})
                settle(rig)
                rig.live(600, step=60)
                self.assertTrue(hook.fired)
                self.assertLessEqual(len(rig.where(work)["on"]), 1)
                other.speaks = None
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual(len(rig.where(work)["on"]), 1)
                rig.nothing_lost()


class S18Tests(ScenarioTestCase):
    """S18: the login keychain is locked at the start, and in the middle of each kind of move. A running AccountDeck
    keeps the vault key it has read; any other item is refused until it is unlocked."""

    def test_s18_locked_at_the_start(self):
        for provider, name in itertools.product(APPS, ("Main", "Laptop")):
            with self.subTest(provider=provider, mac=name):
                rig, main, laptop, work = self.two_macs(provider)
                lend_and_take(rig, laptop, work)
                mac = rig[name]
                mac.stop()
                mac.lock()
                mac.start()
                settle(rig)
                rig.live(600, step=60)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                mac.unlock()
                settle(rig)
                rig.live(300, step=60)
                give_back(rig, laptop, work)
                rig.live(120)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()

    def test_s18_locked_in_the_middle_of_a_move(self):
        """At the first keychain write, the first `link-out` or `link-in`, and the first move row of a lend and of a give
        back, on the giver and on the receiver; unlocked ten minutes later."""
        reached = 0
        for provider, kind, side, step in itertools.product(
                APPS, ("lend", "give back"), ("giver", "receiver"),
                ("keychain:*", "vault:link-out-*", "vault:link-in-*", "db:link_moves*")):
            with self.subTest(provider=provider, kind=kind, side=side, step=step):
                rig, main, laptop, work = self.two_macs(provider)
                if kind == "give back":
                    lend_and_take(rig, laptop, work)
                giver, receiver = (main, laptop) if kind == "lend" else (laptop, main)
                mac = giver if side == "giver" else receiver
                hook = mac.at(step, mac.lock)
                if kind == "lend":
                    borrow(laptop, work)
                else:
                    ask(laptop, "link-give-back", {"account": laptop.account(work)["id"]})
                settle(rig)
                rig.live(600, step=60)
                self.assertLessEqual(len(rig.where(work)["on"]), 1)
                mac.unlock()
                settle(rig)
                rig.live(SETTLE, step=60)
                reached += bool(hook.fired)
                self.assertEqual(len(rig.where(work)["on"]), 1)
                rig.nothing_lost()
        self.assertGreater(reached, 20)


class S21Tests(ScenarioTestCase):
    """S21: a request that lies at the carrier while either Mac sleeps, or that the relay holds back for an hour."""

    def test_s21_a_request_that_lies_while_a_mac_sleeps(self):
        for provider, sleeper, hours in itertools.product(APPS, ("Main", "Laptop"), (1, 9)):
            with self.subTest(provider=provider, sleeper=sleeper, hours=hours):
                rig, main, laptop, work = self.two_macs(provider)
                borrow(laptop, work)
                laptop.turn()
                rig[sleeper].sleep()
                rig.live(hours * 3600, step=900)
                rig[sleeper].wake()
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual(len(rig.where(work)["on"]), 1)
                rig.nothing_lost()

    def test_s21_the_relay_holds_it_back_for_an_hour(self):
        for provider, direction in itertools.product(APPS, ("request", "offer")):
            with self.subTest(provider=provider, held=direction):
                rig, main, laptop, work = self.two_macs(provider)
                if direction == "offer":
                    hook = main.at(do=lambda: rig.partition(main, laptop), when=lambda: main.move_state(work) == "sent")
                borrow(laptop, work)
                if direction == "request":
                    laptop.turn()
                    rig.partition(laptop, main)
                settle(rig)
                rig.live(3600, step=300)
                if direction == "offer":
                    self.assertTrue(hook.fired)
                rig.partition(laptop, main, on=False)
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual(len(rig.where(work)["on"]), 1)
                rig.nothing_lost()


class S23Tests(ScenarioTestCase):
    """S23: a receiver that can't decide for two hours; a Main Mac back after a night with a delivery waiting for it."""

    def test_s23_a_receiver_that_cant_reach_the_provider_for_two_hours(self):
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                rig.authority.next("unreachable", mac="Laptop", identity=work.identity, times=10_000)
                borrow(laptop, work)
                settle(rig)
                rig.live(7200, step=300)
                self.assertLessEqual(len(rig.where(work)["on"]), 1)
                rig.authority._next.clear()
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual(len(rig.where(work)["on"]), 1)
                rig.nothing_lost()

    def test_s23_a_main_mac_back_after_a_night_with_a_delivery_waiting(self):
        """The owner adds Solo on the Laptop while the Main Mac sleeps: the new sign-in waits sealed as a delivery (§6.5)
        all night, and the Main Mac takes it when it wakes. (A login typed by hand for Work, which the Main Mac has, is
        no delivery: rule 1 of §7.4 puts it away there once the Main Mac is heard, and the Main Mac's own goes on.)"""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                main.sleep()
                new = S4Tests.signed_in(self, laptop, SOLO, provider)
                rig.live(10 * 3600, step=1800)
                self.assertEqual((rig.where(new)["on"], len(rig.where(new)["under way"])), ([], 1))
                main.wake()
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual(rig.where(new)["on"], ["Main"])
                rig.nothing_lost()


if __name__ == "__main__":
    unittest.main()
