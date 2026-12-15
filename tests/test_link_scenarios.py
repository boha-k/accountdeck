"""The scenarios of SPEC §11 (S1 to S38), each played with the real Moves and the real LinkService on the made-up Macs of
tests/link_rig.py. The rig's check runs after every note and every tick, and each scenario ends with it holding and no
fault of the TokenAuthority: no sign-in usable on two Macs, none used once a newer one exists, and none lost that §6.13
doesn't allow."""
from tests.link_rig import RigTestCase, crash_everywhere    # first: it turns safe mode on

import itertools
from pathlib import Path
import json
import os
import time
import unittest
from unittest import mock

from accountdeck.core import DeckError, is_frozen
from accountdeck.link import deck as deck_module, protocol, words
from accountdeck.link import moves as moves_module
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
                mac._let_jobs_end()     # not one that waits for a session to end: only the rig's time ends that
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
        mac._let_jobs_end()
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

    def test_s4_made_while_a_return_is_open_which_is_declined_claude_code(self):
        """The same for Claude Code: finding P8-1 (the moves), fixed in `0492ba8`. It was dropped: `_close` → `_react` →
        `_whose_fault` renewed the sign-in that came back (`cli.renew_now`), so it looked newer than the new one, and
        the delivery was `aborted` with its `link-out` deleted. §6.5: "This Mac holds the account now (a "declined"
        brought it back...): the new sign-in replaces the record here"."""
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
                main._let_jobs_end()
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
    def test_s9_only_the_database_from_before_an_own_account_and_the_take(self):
        """The other half of P8-3 (§0A A33): the Laptop's database from before it added an account of its own (Solo,
        which goes to the Main Mac) and before it borrowed Work, put back by hand while its app is on Solo. A33 gives
        Work's record its row back; Solo's records have no row and are not this holding's, and stay as they are.
        Nothing is lost and nobody asks."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                saved = laptop.copy()
                laptop.add(provider, SOLO, live=True)
                settle(rig)
                lend_and_take(rig, laptop, work)
                laptop.use(SOLO)
                settle(rig)
                laptop.stop()
                laptop.put_back(saved, "database")
                laptop.start()
                settle(rig)
                rig.live(300, step=60)
                settle(rig)
                self.assertEqual((rig.where(work)["on"], main.asks(), laptop.asks()), (["Laptop"], set(), set()))
                rig.nothing_lost()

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


class S16Tests(ScenarioTestCase):
    """S16: three Macs."""

    def three_macs(self, provider):
        rig = self.rig()
        main, pro, air = rig.mac("Main"), rig.mac("Pro"), rig.mac("Air")
        main.add(provider, HOME, live=True)
        return rig, main, pro, air

    def test_s16_an_account_goes_pro_main_air(self):
        """Work came with the MacBook Pro: the merge plan gives it to the Main Mac (K4), where it waits for the owner
        (Use It Here); then the Air borrows it, gives it back, and the Pro borrows it again."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, pro, air = self.three_macs(provider)
                work = pro.add(provider, WORK)
                rig.link(main, pro, air)
                settle(rig, main, pro, air)
                rig.live(SETTLE, step=60)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                key = main.engine.store.find(provider, work.identity)["id"]    # a Codex row from R5 has no email
                ask(main, "link-accept", {"provider": provider, "ids": [key]})       # §0A A18 point 1 d
                lend_and_take(rig, air, work)
                self.assertEqual(rig.where(work)["on"], ["Air"])
                give_back(rig, air, work)
                lend_and_take(rig, pro, work)
                self.assertEqual(rig.where(work)["on"], ["Pro"])
                rig.nothing_lost()

    def test_s16_a_forgotten_lend_that_a_third_mac_took(self):
        """The Main Mac lends Work to the Air; its folder is then put back from before that lend (§6.11): the item says
        the Air has Work, and the Pro, the third Mac, changes nothing."""
        for provider, what in itertools.product(APPS, ("data", "database")):
            with self.subTest(provider=provider, what=what):
                rig, main, pro, air = self.three_macs(provider)
                work = main.add(provider, WORK)
                rig.link(main, pro, air)
                settle(rig, main, pro, air)
                saved = main.copy()
                lend_and_take(rig, air, work)
                put_back(main, saved, what)
                settle(rig)
                rig.live(300, step=60)
                self.assertEqual(rig.where(work)["on"], ["Air"])
                give_back(rig, air, work)
                lend_and_take(rig, pro, work)
                self.assertEqual(rig.where(work)["on"], ["Pro"])
                rig.nothing_lost()


class S24Tests(ScenarioTestCase):
    def test_s24_lent_again_while_the_return_is_still_listed(self):
        """§0A A12: Work has just come back to the Main Mac and is lent again, while the Laptop still lists its return as
        `sent`; the Laptop's folder from that moment is put back. That return's `link-out` was a give that was taken: it
        never fills a row (§0A A31 point 5), so the copy has no Work and the restore says so (§6.13); Work is not
        usable on two Macs."""
        for provider, what in itertools.product(APPS, ("data", "database")):
            with self.subTest(provider=provider, what=what):
                rig, main, laptop, work = self.two_macs(provider)
                lend_and_take(rig, laptop, work)
                rig.saved = []
                main.at(do=lambda: rig.saved.append(laptop.copy()), when=lambda: main.move_state(work) == "took"
                        and laptop.move_state(work) == "sent")
                ask(laptop, "link-give-back", {"account": laptop.account(work)["id"]})
                settle(rig)
                self.assertEqual((rig.where(work)["on"], len(rig.saved)), (["Main"], 1))
                lend_and_take(rig, laptop, work)
                if what == "data":
                    rig.may_lose(work)
                put_back(laptop, rig.saved[0], what)
                settle(rig)
                rig.live(300, step=60)
                self.assertLessEqual(len(rig.where(work)["on"]), 1)
                rig.nothing_lost(*[work] * (what == "data"))


class S25Tests(ScenarioTestCase):
    def test_s25_a_put_away_sign_in_in_a_drawer_for_a_month(self):
        """The Laptop came with a sign-in of its own for Work, which the Main Mac also has: rule 1 of §7.4 puts the
        Laptop's away. The Laptop then lies in a drawer for a month while the Main Mac goes on renewing Work. When it
        wakes, with the deck of a month ago, its put-away sign-in is never used, and goes only once a fresh deck shows
        that the Main Mac's was renewed since (T5, N53; §6.14)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig = self.rig()
                main, laptop = rig.mac("Main"), rig.mac("Laptop")
                main.add(provider, HOME, live=True, lasts=90 * 86400)      # the made-up provider's last 30 days
                theirs = main.add(provider, WORK, lasts=90 * 86400)
                mine = laptop.add(provider, WORK, lasts=90 * 86400)
                rig.link(main, laptop)
                rig.live(SETTLE + 60)
                self.assertEqual(([one.partition(":")[0] for one in rig.where(mine)["put away"]],
                                  rig.where(theirs)["on"]), (["Laptop"], ["Main"]))
                laptop.sleep()
                rig.live(30 * 86400, step=6 * 3600)
                self.assertEqual((rig.where(theirs)["on"], main.asks()), (["Main"], set()))
                main.renew(theirs)
                laptop.wake()
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual(rig.where(theirs)["on"], ["Main"])
                self.assertEqual(rig.where(mine)["on"], [])
                rig.nothing_lost(mine)


class S30Tests(ScenarioTestCase):
    def test_s30_an_emptied_claude_code_after_a_ghost(self):
        """§0A A18 point 10 (the rig's report, 9 point 1): an old terminal on Work writes back Work's login after Work was
        lent, under Home's name; a new terminal uses it before AccountDeck's next tick, is refused, and Claude Code
        empties its store. Home is not taken for dead: it heals within three ticks. A Home whose sign-in is really over
        still asks."""
        for over in (False, True):
            with self.subTest(home_really_over=over):
                rig, main, laptop, work = self.two_macs("claude_cli")
                home = next(line for line in rig.authority.sign_ins if line.account[1] == main.account(HOME)["identity"])
                main.use(WORK)
                session = main.session()
                main.tick()
                main.use(HOME)
                rig.live(60)
                lend_and_take(rig, laptop, work)
                session.write_back(name=False)
                if over:
                    home.ended = "the provider ended it"
                main.session().renew()
                for _ in range(3):
                    main.tick()
                rig.live(120)
                if over:
                    self.assertIn(("claude_cli", home.identity), main.asks())
                    rig.nothing_lost(home)
                else:
                    self.assertNotIn(("claude_cli", home.identity), main.asks())
                    rig.nothing_lost()


class S33Tests(ScenarioTestCase):
    def test_s33_a_power_cut_between_b3s_clearing_and_the_logins_removal(self):
        """§6.4, §7.1; §0A A24 point 7: the Laptop gives Work back while Claude Code there is on it. B3 clears the name
        in .claude.json, then takes the login out; the power goes between the two, and AccountDeck starts again."""
        rig, main, laptop, work = self.two_macs("claude_cli")
        lend_and_take(rig, laptop, work)
        with laptop.crash(after="file:*.claude.json", power=True) as hook:
            ask(laptop, "link-give-back", {"account": laptop.account(work)["id"]})
            settle(rig)
        self.assertTrue(hook.fired)
        laptop.start()
        settle(rig)
        rig.live(SETTLE, step=60)
        self.assertEqual(len(rig.where(work)["on"]), 1)
        self.assertEqual((main.asks(), laptop.asks()), (set(), set()))
        rig.nothing_lost()


class N58to60Tests(ScenarioTestCase):
    """The review's N58, N59 and N60 (`REVIEW-ATTACK-2.md`): a sign-in the Laptop put away (rule 1 of §7.4) goes to the
    Main Mac, which uses it, and its `link-retired` must not stay behind on the Laptop: each walk ends in an Unlink there,
    whose U4 would bring it back. Unlink isn't built (P3 step 5), so each walk stops before it and looks for that
    `link-retired`: none may hold the sign-in the Main Mac uses. For Codex that would be a working copy on two Macs after
    the Unlink; for Claude Code a used-up one tried once."""

    def put_away(self, provider):
        """(rig, Main, Laptop, the Main Mac's sign-in, the Laptop's own, put away by rule 1)."""
        rig = self.rig()
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add(provider, HOME, live=True)
        theirs, mine = main.add(provider, WORK), laptop.add(provider, WORK)
        rig.link(main, laptop)
        rig.live(SETTLE + 60)
        self.assertEqual([one.partition(":")[0] for one in rig.where(mine)["put away"]], ["Laptop"])
        return rig, main, laptop, theirs, mine

    def first_borrow(self, rig, laptop, theirs):
        """The Laptop borrows the Main Mac's Work and has it: the first lend after rule 1 is taken (P8-4, fixed in
        `332f4e4`)."""
        lend_and_take(rig, laptop, theirs)
        self.assertEqual(rig.where(theirs)["on"], ["Laptop"])

    def left_behind(self, rig, mine, provider):
        """Fails when the Laptop still has `mine` put away while the Main Mac uses it."""
        on, away = rig.where(mine)["on"], [one for one in rig.where(mine)["put away"] if one.startswith("Laptop")]
        if "Main" in on and away:
            raise AssertionError(f"{mine}: the Main Mac uses it and the Laptop still has it put away: {away} "
                                 f"({'an Unlink brings it back, working' if provider == 'codex' else 'used up'})")

    def test_n58_t6_keeps_it_here_and_leaves_its_link_retired(self):
        """The Laptop borrows the Main Mac's Work; that sign-in stops working there; T6 finds the Laptop's own put-away
        one, which replaces the dead record here ("Nothing moves"). Then Work goes back to the Main Mac, which takes and
        uses that sign-in. Claude Code; Codex below."""
        self.n58("claude_cli")

    def test_n58_codex_p8_5(self):
        """N58's walk with Codex, which is on another account of the Laptop's when Work's sign-in ends: with Codex on Work
        its look is only refused, and T6 doesn't act on that (§0A A29 point 1). T6's delivery was never saved here (P8-5,
        fixed in `0bfff7a`). It failed again from `ed7c1d9` to `6acf522`: T6 never started (P8-12, `P8FiveTests`)."""
        self.n58("codex")

    def n58(self, provider):
        rig, main, laptop, theirs, mine = self.put_away(provider)
        self.first_borrow(rig, laptop, theirs)
        if provider == "codex":
            laptop.add(provider, SOLO, live=True)
            settle(rig)
        ended(laptop, theirs)
        settle(rig)
        rig.live(3700, step=300)                        # T6 runs every hour at most
        self.assertEqual(rig.where(mine)["on"], ["Laptop"])
        self.left_behind(rig, mine, provider)
        give_back(rig, laptop, theirs)
        rig.live(SETTLE, step=60)
        self.assertEqual(rig.where(mine)["on"], ["Main"])
        self.left_behind(rig, mine, provider)
        rig.nothing_lost(theirs)

    def test_n59_a_cut_between_link_out_and_link_retired_and_the_database_put_back(self):
        """The Main Mac's own Work dies; T6 sends the Laptop's put-away one, the Main Mac takes it. On the Laptop the power
        goes right after the `link-out` of that delivery is deleted, the cut damages the database, and the start puts
        back AccountDeck's own backup from before the delivery (`db_restored`)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.put_away(provider)
                laptop.engine.store.backup()
                with laptop.crash(after="vault:link-out-* deleted", power=True, must=False) as hook:
                    ended(main, theirs)
                    settle(rig)
                    rig.live(3700, step=300)
                if not hook.fired:
                    raise AssertionError(f"no delivery's link-out was deleted on the Laptop: {rig.where(mine)}")
                laptop.damage_database()
                laptop.start()
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual(rig.where(mine)["on"], ["Main"])
                self.left_behind(rig, mine, provider)
                rig.nothing_lost(theirs)

    def test_n60_lost_keys_while_t6s_delivery_is_unanswered(self):
        """The Main Mac's own Work dies; T6's delivery of the Laptop's put-away one is `sent`, the Main Mac takes it and
        uses it, and its "took" doesn't arrive. The Laptop's link keys are lost and the owner links it again: the
        delivery closes `forgotten` (forget_link), and Moves.after_forget has to delete its `link-retired` (§6.11)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.put_away(provider)
                hook = main.at(do=lambda: rig.partition(main, laptop),
                               when=lambda: any(move["kind"] == "deliver" and move["state"] == "took"
                                                for move in main.tables().moves))
                ended(main, theirs)
                settle(rig)
                rig.live(3700, step=300)
                self.assertTrue(hook.fired)
                self.assertEqual(rig.where(mine)["on"], ["Main"])
                laptop.stop()
                for key in [key for key in rig.keychains.items if key[0] == laptop.keychain and key[1] == "AccountDeck2 link"]:
                    del rig.keychains.items[key]
                laptop.start()
                rig.partition(main, laptop, on=False)
                try:
                    rig.link(main, laptop)
                except NotImplementedError as exc:              # a new link ends the old link's rows (P3)
                    self.skipTest(f"not built: {exc}")
                settle(rig)
                rig.live(SETTLE, step=60)
                self.left_behind(rig, mine, provider)
                self.assertEqual(rig.where(mine)["on"], ["Main"])
                rig.nothing_lost(theirs)


class RestoreAskThreeTests(ScenarioTestCase):
    """The restore's ask 3 (`reports/P3-restore.md`, built in 776902d), with the real service, Claude Code: the Main
    Mac's folder from while it lent Work again (M3, `sent`) is put back, the restore offers M3 again, and the Laptop
    declines it, `unverified`: it can't reach Claude, which leaves the sign-in as it is. Work's sign-in goes back into
    the Main Mac's row, and the link row, which the restore wrote from the item naming the Laptop, becomes the Main
    Mac's at M3's epoch (§6.11 step 4). Then a copy from the middle of that decline, made before Work's record was back,
    is put back: M3's `link-out` is this holding's sign-in, and it comes back (§0A A31 point 5 c). The Air's lends put
    the item ahead of each copy. Point 5 c for Codex is not played: in this walk the rig has no Codex decline that
    leaves the sign-in as it is (a locked keychain stops the Laptop's notes too; an account of its own isn't
    `capacity`; a sign-in of Work typed there makes the Laptop the newer holder, which is another walk)."""

    def declined_again(self, provider="claude_cli"):
        """The walk up to the copy from the middle of the decline, put back. (rig, Main, Air, Work, the spare account)."""
        rig, main, laptop, work = self.two_macs(provider)
        other = main.add(provider, "other@example.test")
        spare = main.add("codex", "other@example.test")
        air = rig.mac("Air")
        rig.link(main, air)
        settle(rig)
        rig.lend(work, laptop)
        settle(rig)
        rig.give_back(work)
        settle(rig)
        rig.partition(main, laptop)
        offered = rig.lend(work, laptop)["move"]
        rig.run()
        saved = main.copy()
        rig.lend(other, air)
        settle(rig)
        rig.authority.refuse(work.identity, "Laptop", step="unreachable")
        put_back(main, saved)                           # it offers M3 again
        copies, key = [], main.account(work)["id"]
        main.at(before=f"vault:{key}", do=lambda: copies.append(main.copy()) if not copies else None, nth=None)
        rig.partition(main, laptop, on=False)
        settle(rig)
        move = next(one for one in main.tables().moves if one["id"] == offered)
        link = main.link.store.account(provider, work.identity)
        self.assertEqual((move["state"], move["reason"], link["holder"], link["epoch"]),
                         ("returned", "unverified", main.id, move["epoch"]))
        self.assertTrue(copies, "Work's record never went back into the Main Mac's vault")
        rig.lend(spare, air)
        settle(rig)
        put_back(main, copies[0])
        self.assertEqual(moves_module._fingerprint(provider, main.record(work)), move["fingerprint"])
        self.assertEqual(rig.where(work)["on"], ["Main"])
        rig.nothing_lost()
        return rig, main, air, work, spare

    def test_a_declined_offer_made_again_is_the_main_macs(self):
        self.declined_again()

    def test_and_then_the_notes_and_one_more_put_back_p8_6(self):
        """P8-6 (the restore's), fixed in `0864b94`: the notes go on, and later the Main Mac's folder is put back once
        more, from an hour after. The link row from the copy still named the Laptop at M3's epoch: the Laptop's next note
        made Work nobody's, and the Main Mac asked for a new sign-in though its row had the one that works. The put-back
        after that lost it. Now the folder's link row is written from the item."""
        rig, main, air, work, spare = self.declined_again()
        settle(rig)
        rig.live(3600, step=300)
        self.assertEqual(main.asks(), set())
        rig.nothing_lost()
        later = main.copy()
        rig.give_back(spare)
        settle(rig)
        rig.lend(spare, air)
        settle(rig)
        put_back(main, later)
        settle(rig)
        self.assertEqual((rig.where(work)["on"], main.asks()), (["Main"], set()))
        rig.nothing_lost()


class P8FourTests(ScenarioTestCase):
    """Finding P8-4 (the moves' engineer's; nothing lost, nothing on two Macs), fixed in `332f4e4`. Rule 1 of §7.4 puts the Laptop's own Work
    away at epoch 0, and the Laptop's ledger item marks it out at epoch 1 (`keyring.py`, `max(1, row["epoch"])`), above
    both Macs' floors, which stay 0. The owner borrows the Main Mac's Work on the Laptop: the lend goes at epoch 1 and
    is declined `stale_epoch` (R1). §6.2's table: "again at the next request or tick, with the newest floor". But
    `Moves._lend_again` goes again only to a one-time key the Laptop hasn't had a move on, and the Laptop makes a new
    one only after a take or `unreadable`: the lend never goes again by itself, and the owner sees the borrow declined.
    Try Again worked (epoch 2). Now T4 raises the floor, so the first lend is taken. Looked at within ten minutes: after
    30 idle minutes a borrowed account goes back by itself (S1)."""

    def test_p8_4_the_first_borrow_after_rule_1_goes_again_by_itself(self):
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, _mine = N58to60Tests.put_away(self, provider)
                borrow(laptop, theirs)
                settle(rig)
                rig.live(600, step=60)
                self.assertEqual(rig.where(theirs)["on"], ["Laptop"])


class P8FiveTests(ScenarioTestCase):
    """Finding P8-5 (the moves' engineer's), fixed in `0bfff7a`: the only working sign-in ended where no Mac could use it. The merge put the
    Laptop's own Codex sign-in of Work away (rule 1 of §7.4); the Laptop borrowed the Main Mac's, which then ended there.
    T6 sends the put-away one as a delivery; the Laptop holds the account (its row is usable, with the dead sign-in), so
    `_keep_delivery` saves it here (§6.5, N58). `accounts.save` refuses it: the merge's retire gave that very sign-in
    away (`left`: "Codex has an old sign-in that this Mac already gave to another Mac"), and only `back=True` lets such a
    one in (T7). `_try` swallows the error at every pass: the delivery stays in `freezing` for good, also through a
    restart, Work asks for a sign-in on both Macs, and the only working sign-in lies in the Laptop's `link-out`. The rig's
    check counts a `link-out` as under way, so it held. `_keep_delivery` now saves it as T7 brings one back.

    Finding P8-12 (the service's, from `ed7c1d9`, REVIEW-SECURITY-2 V8, to `6acf522`, §0A A35 point 6): the same walk
    ended the same way by another road. Once the Laptop's borrowed sign-in is dead, the Main Mac's link row of Work says `signin`, with
    no holder. For such an account `LinkService.dead` now asks only the Main Mac's own row, which is frozen since the lend
    and still says `fresh`; before, the Laptop's holdings (`needs_signin`) said so. So the deck never says Work is dead,
    T6 never offers the put-away sign-in, and seven hours later Work still asks for a sign-in on both Macs while the
    only working one lies in the Laptop's `link-retired`. Now the Mac that the give at that epoch went to says it."""

    def test_p8_5_t6_keeps_a_codex_sign_in_it_had_put_away(self):
        rig, main, laptop, theirs, mine = N58to60Tests.put_away(self, "codex")
        N58to60Tests.first_borrow(self, rig, laptop, theirs)
        laptop.add("codex", SOLO, live=True)            # Codex on another account: a refused renewal says it is dead
        settle(rig)
        ended(laptop, theirs)
        settle(rig)
        rig.live(3700, step=300)                        # T6 runs every hour at most
        still = [move["kind"] for move in laptop.tables().moves if move["closed"] is None and move["identity"] == mine.identity]
        self.assertEqual((rig.where(mine)["on"], still), (["Laptop"], []))


class P8SevenTests(ScenarioTestCase):
    """Finding P8-7 (the moves', §0A A35 point 3; nothing lost, the app stalls). A Codex switch that waits for Codex's sessions to close
    (the owner chose Wait) holds the lock of every Codex account all that time (`switch_codex.py`). Each pass of the
    link that would give one of them back (`_returns` → `_give_back` → `_account`) waits for that lock `lock_wait`
    (30 s; 2 s in the rig) before it gives up, on the engine's tick: the whole tick, with the readings, the alerts and
    the notes, stalls that long, at every tick, for each such account, as long as the switch waits. §6.1 has "a switch of
    that app is pending here" among the "never" conditions: the pass could pass over the account without waiting. It is
    also what makes a walk with such a switch slow (S19, walk 15)."""

    @unittest.expectedFailure
    def test_p8_7_a_tick_while_a_codex_switch_waits_for_its_sessions(self):
        rig, main, laptop, work = self.two_macs("codex")
        lend_and_take(rig, laptop, work)
        laptop.add("codex", SOLO)
        settle(rig)
        session = laptop.session("codex")
        session.renew()
        laptop.confirm("switch", id=laptop.account(SOLO, "codex")["id"], consent="idle")
        ask(main, "link-recall", {"account": main.account(work)["id"], "on": True})
        rig.run()
        began = time.monotonic()
        laptop.tick()
        took = time.monotonic() - began
        session.end()
        settle(rig)
        self.assertEqual(rig.where(work)["on"], ["Main"])
        self.assertLess(took, laptop.engine.timings.lock_wait / 2)


class P8EightTests(ScenarioTestCase):
    """Finding P8-8 (§6.11, the lead's; found by S19's walk 47, whose shortest run is these steps on three Macs). The
    Laptop has borrowed Codex's Work, and a Codex session renews its login there: Codex's auth.json has login 2, the
    saved record login 1, used up. A copy of the whole Laptop is made. The person types another sign-in over Codex's
    (login 2 is gone: the person's doing, and the rig lets it be). Thirty idle minutes later the Laptop gives Work back
    with login 1, and the Main Mac takes it (Codex's look can't tell a used-up login). Then the whole Laptop is put back
    from the copy: Codex's auth.json has login 2 again, the newest and the only one that works, and the Laptop holds
    Work at the older epoch. At the next notes the Laptop retires its copy, which a higher epoch elsewhere outdated, and
    for Codex keeps nothing (§6.11: "it may be the very sign-in the other Mac has"): login 2 is taken out of Codex and
    deleted, and only the Main Mac's used-up login 1 is left. The code does what §6.11 says; the loss is in that rule.
    **Accepted as a limit of 2.4 (§0A A35 point 4): not open work.** It stays an expected failure to show the limit."""

    @unittest.expectedFailure
    def test_p8_8_a_whole_mac_put_back_brings_the_newest_codex_login_back(self):
        rig, main, laptop, work = self.two_macs("codex")
        lend_and_take(rig, laptop, work)
        session = laptop.session("codex")
        session.renew()
        session.end()
        rig.run()
        saved = laptop.copy()
        laptop.type_login("codex", HOME)
        rig.run()
        for seconds, step in ((3600, 300), (600, 60), (600, 60)):      # the walk's: the idle minutes come with these
            rig.live(seconds, step=step)
            rig.run()
        self.assertEqual(rig.where(work)["on"], [])         # lost by the person's hand; the Main Mac has login 1
        self.assertEqual(laptop.move_state(work), "took")    # the return
        put_back(laptop, saved, "whole")
        settle(rig)
        rig.live(600, step=60)
        rig.nothing_lost()


# S17: AccountDeck 2.3.0 in a process of its own, on a Mac's folder and keychain (`tools/check.sh` builds it from its tag
# and names it in ACCOUNTDECK_BASELINES). Its keychain is the rig's, handed over in a file and taken back after; its
# providers never reach anything (the rig's provider is in this process), so it renews nothing.
OLD_ENGINE = r"""
import json, sys
from pathlib import Path
from accountdeck import contract, procs
from accountdeck.config import Paths
from accountdeck.core import DeckError, Vault
from accountdeck.engine import Engine
from accountdeck.platform import credstore
from accountdeck.platform.keychain import VaultCipher
from accountdeck.procs import FakeProcessController
from accountdeck.providers import fake
from accountdeck.providers.claude_cli import ClaudeCLI
from accountdeck.providers.errors import ProviderError
from tests.test_antigravity_store import FakeSecurity

root, chain, handed, user, switch = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), sys.argv[4], json.loads(sys.argv[5])
procs.register_test_root(root)
security = FakeSecurity()
for (file, service, account), value in json.loads(handed.read_text()):
    security.items[(file, service, account)], security.changed[(file, service, account)] = bytes.fromhex(value), 0
procs._popen = security.popen
invalid = []
validate = contract.validate_state


# 2.3.0 in safe mode raises on a state its contract refuses; live, it logs `state.invalid` once and goes on. The alerts
# of kinds 2.4 added are told here instead, and the rest is as in safe mode.
def kinds_it_knows(state):
    errors = validate(state)
    invalid.extend(error for error in errors if ".kind:" in error and error.startswith("alerts["))
    return [error for error in errors if not (".kind:" in error and error.startswith("alerts["))]


contract.validate_state = kinds_it_knows


def offline(*_args, **_kwargs):
    raise ProviderError("network", detail="offline", meta={"class": "unreachable", "unsent": True})


class Codex(fake.FakeCodex):
    def _probe(self, work, identity, refresh):
        offline()


paths = Paths.synthetic(root)
store = credstore.KeychainCredStore(paths, keychain=chain, accounts=(user,))
vault = Vault(paths.data_dir / "vault", protect=VaultCipher(paths.data_dir, keychain=chain))
engine = Engine(paths, providers={"claude": fake.FakeClaude(paths), "codex": Codex(paths),
                                  "claude_cli": ClaudeCLI(paths, offline, store=store)},
                procs=FakeProcessController(paths), vault=vault, status_sources={}, start=False, inline=True,
                antigravity=fake.FakeAntigravity(paths))
seen = {"switched": [], "refused": {}}
try:
    engine.tick()
    for key in switch:
        try:
            plan = engine.action("switch-plan", {"id": key})["plan"]
            engine.action("switch", {"id": key, "plan_id": plan["plan_id"],
                                     **({} if plan["provider"] == "claude_cli" else {"consent": "now"})})
            engine.runner.wait(30)
            report = engine.runner.report() or {}
            if report.get("ok") is False:
                seen["refused"][key] = report.get("code") or "failed"
            else:
                seen["switched"].append(key)
        except DeckError as exc:
            seen["refused"][key] = exc.code
    engine.tick()
    seen["rows"] = {row["id"]: row["owner"] for row in engine.store.accounts()}
    seen["invalid"] = sorted({error.split(": ", 1)[1] for error in invalid})
finally:
    engine.stop()
handed.write_text(json.dumps([[list(key), value.hex()] for key, value in security.items.items()]))
print(json.dumps(seen))
"""


def old_build():
    """The checkout of 2.3.0 that ACCOUNTDECK_BASELINES names, or None."""
    from tests.test_data_compat import baselines
    return dict(baselines()).get("2.3.0")


def rolled_back(mac, *, switch=()):
    """AccountDeck 2.3.0 runs once on this Mac's folder and keychain, in its own process (§3.6: `install.sh` put the
    previous app back), and switches to each account of `switch` it lets it; then 2.4 starts again. Answers what 2.3.0
    saw: {"switched": [ids], "refused": {id: code}, "rows": {id: owner}}."""
    import subprocess
    import sys
    rig, checkout = mac.rig, old_build()
    if mac.engine is not None:
        mac.stop()
    keychains = rig.keychains
    mine = [key for key in keychains.items if key[0] == mac.keychain]
    handed = mac.root / "keychain-for-2.3.0.json"
    handed.write_text(json.dumps([[list(key), keychains.items[key].hex()] for key in mine]))
    rows = mac.tables().accounts.values()
    ids = [row["id"] for who in switch for row in rows if (row["provider"], row["identity"]) == (who.provider, who.identity)]
    result = subprocess.run([sys.executable, "-E", "-s", "-B", "-c", OLD_ENGINE, str(mac.root), mac.keychain,
                             str(handed), "casey", json.dumps(ids)], cwd=checkout, capture_output=True, text=True,
                            timeout=120, check=False,
                            env={**os.environ, "ACCOUNTDECK_SAFE_MODE": "1", "HOME": str(mac.root)})
    if result.returncode:
        raise AssertionError(f"2.3.0 on {mac.name} failed:\n{result.stderr[-3000:]}")
    for key in mine:
        del keychains.items[key]
    for (file, service, account), value in json.loads(handed.read_text()):
        keychains.clock += 1
        keychains.items[(file, service, account)] = bytes.fromhex(value)
        keychains.changed[(file, service, account)] = keychains.clock
    handed.unlink()
    seen = json.loads(result.stdout.strip().splitlines()[-1])
    rig.note(f"{mac.name}: AccountDeck 2.3.0 ran (switched to {len(seen['switched'])}, refused {seen['refused']})")
    rig.check()
    mac.start()
    return seen


class S17Tests(ScenarioTestCase):
    """S17 (§3.6): a rollback to 2.3.0 on either Mac at the moments of §3.6's rows, 2.3.0 trying to switch to Work
    there, then 2.4 again. Work ends on one Mac, as the row's last column says, and nothing is lost."""

    def setUp(self):
        if old_build() is None:
            self.skipTest("no 2.3.0 build: ACCOUNTDECK_BASELINES names none (tools/check.sh makes it from its tag)")

    ROWS = (
        # (name, the move, the Mac rolled back, at what moment, whether 2.3.0 uses Work there, how 2.4 ends that move)
        ("Main, a lend in freezing, row not frozen yet", "lend", "Main", "freezing, usable", True, "aborted"),
        ("Main, a lend in freezing, row frozen", "lend", "Main", "freezing, frozen", False, "aborted"),
        ("Main, a lend in sent", "lend", "Main", "sent", False, "took"),
        ("Main, while the Linked Mac holds it", "held", "Main", None, False, None),
        ("Main, a return in taking", "return", "Main", "taking", False, "took"),
        ("Linked, holding a borrowed account", "held", "Laptop", None, True, None),
        ("Linked, a return in freezing, before B3", "return", "Laptop", "freezing, usable", True, "aborted"),
        ("Linked, a return in sent", "return", "Laptop", "sent", False, "took"),
        ("Linked, a take in taking", "lend", "Laptop", "taking", False, "took"),
    )

    def test_s17_a_rollback_at_each_row(self):
        """The move open at the rollback ends as the row's last column says (a lend that was undone may be asked for
        again by the Laptop, and then goes). 2.3.0 uses Work where the row says it does, and refuses it elsewhere. Its
        state contract refuses the kinds of alert 2.4 added; live, it logs that once (`invalid`, in the report)."""
        self.invalid = set()
        for (name, kind, on, moment, uses, ends), provider in itertools.product(self.ROWS, APPS):
            with self.subTest(row=name, provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                mac = rig[on]
                if kind in ("held", "return"):
                    lend_and_take(rig, laptop, work)
                move = None
                if moment is not None:
                    state, _, how = moment.partition(", ")
                    with mac.crash(when=lambda: mac.move_state(work) == state and (
                            not how or is_frozen(mac.account(work)) == (how == "frozen"))):
                        if kind == "lend":
                            borrow(laptop, work)
                        else:
                            ask(laptop, "link-give-back", {"account": laptop.account(work)["id"]})
                        settle(rig)
                    move = mac.tables().moves[-1]["id"]
                seen = rolled_back(mac, switch=[work])
                self.invalid.update(seen["invalid"])
                if uses:                        # switched, or the app is on it already
                    self.assertNotIn("read_only", seen["refused"].values(), seen)
                    if os.environ.get("ACCOUNTDECK_RIG_TELL"):
                        print(f"\n  {name}, {provider}: switched {seen['switched']}, refused {seen['refused']}, "
                              f"live {mac.live(provider) == work.identity}")
                else:                           # refused, or not seen: a take before R5 has no row yet
                    self.assertEqual((seen["switched"], set(seen["refused"].values()) - {"read_only"}), ([], set()), seen)
                settle(rig)
                rig.live(SETTLE, step=60)
                if move is not None:
                    self.assertEqual(next(one["state"] for one in mac.tables().moves if one["id"] == move), ends)
                else:
                    self.assertEqual(rig.where(work)["on"], ["Laptop"])
                self.assertEqual(len(rig.where(work)["on"]), 1)
                rig.nothing_lost()
        print(f"\nS17: 2.3.0's state contract refused {sorted(self.invalid)}")


TEAM = "team@example.com"
WALKS = os.environ.get("ACCOUNTDECK_RIG_WALKS")      # "50": the seeds 0 to 49; "20-29": those
DEFAULT_WALKS = (2, 3)                                # Claude Code on two Macs, Codex on three
FAILING_WALKS = {                                     # each with the shortest run that fails, an expected failure
    17: (8, 9, 31, 33, 34, 48, 57, 59, 62, 63, 65, 69, 70, 71, 75, 76, 77, 81, 82, 83, 90, 91, 92),     # P8-9
    18: (1, 7, 36, 69),                                                                                 # P8-10
    19: (22, 53, 55, 90, 95),                                                                           # P8-11
    47: (4, 9, 15, 22, 32, 34, 43, 49),                                                                 # P8-8
}


def walk_seeds(said):
    first, _, last = said.partition("-")
    return range(int(first), int(last) + 1) if last else range(int(first))


class Walk:
    """One random walk of S19 and of P1's walks (`reports/P1.md` 11.8), with the real `Moves` and `LinkService`: each
    step is chosen before the walk starts, from its seed alone, so that any subset of them can be played again
    (`shrink`). A step that doesn't fit what the Macs have then (an account they don't hold, a copy not made yet) does
    nothing. The rig's check runs at every tick: no sign-in usable on two Macs, none lost that §6.13 doesn't allow.
    At the end the faults stop, every Mac wakes and runs, and half an hour passes. Then each account that still has a
    login that works must be usable on some Mac, and no Mac may ask for a new sign-in of it (`nothing_lost`). An
    account without one was lost in a way the check let pass when it happened: the provider ended it, the person wrote
    over it by hand, a session kept the new login to itself, a folder or a whole Mac was put back without it.

    A Mac that asks is told as the walk leaves it. A saved login that is used up shows only at its next renewal, which
    comes once its access token runs out (Codex's last days): so after that first look each Mac renews what it holds,
    as it would then, the Macs settle again, and the whole check runs."""

    KINDS = (("borrow", 14), ("give_back", 8), ("recall", 3), ("swap", 3), ("use", 6), ("session", 6),
             ("by_hand", 4), ("live", 10), ("settle", 6), ("crash", 6), ("power", 3), ("copy", 4), ("put_back", 4),
             ("backup", 2), ("damage", 1), ("faults", 3), ("partition", 2), ("sleep", 2), ("clock", 2), ("end", 1))

    def __init__(self, test, seed, steps=100):
        self.test, self.seed = test, seed
        choose = __import__("random").Random(f"walk {seed}")
        names = [name for name, weight in self.KINDS for _ in range(weight)]
        self.provider = APPS[seed % 2]
        self.three = seed % 4 == 3
        self.steps = [(name, choose.randrange(3), choose.randrange(3), choose.random()) for name in
                      (choose.choice(names) for _ in range(steps))]

    # ---- playing ----
    def play(self, only=None):
        """Plays the steps whose indexes are in `only` (all of them without). None, or (index, error) of the first
        failure; index -1 for the end."""
        test, provider = self.test, self.provider
        rig = test.rig(seed=self.seed)
        main = rig.mac("Main")
        self.rig, self.saved, self.backups, self.ended, self.session = rig, {}, set(), [], {}
        self.accounts = [main.add(provider, HOME, live=True), main.add(provider, WORK), main.add(provider, TEAM)]
        self.macs = [main, rig.mac("Laptop")] + ([rig.mac("Air")] if self.three else [])
        rig.link(*self.macs)
        settle(rig, *self.macs)
        index = -1
        try:
            for index, step in enumerate(self.steps):
                if only is None or index in only:
                    self.do(*step)
                    rig.run()
            index = -1
            self.end()
        except Exception as error:      # any error is the walk's failure, and is told with its seed
            return index, error
        finally:
            test._close()
        return None

    def end(self):
        rig = self.rig
        rig.hub.drop(0.0)
        rig.hub.duplicate(0.0)
        rig.hub.reorder(0)
        for one in self.macs:
            for other in self.macs:
                if one is not other:
                    rig.partition(one, other, on=False)
            one.skew = 0.0
            if one.asleep:
                one.wake()
            if one.engine is None:
                one.start()
        for session in self.session.values():
            session.end()
        settle(rig)
        rig.live(SETTLE + IDLE, step=300)
        settle(rig)
        rig.check()
        working = {line.account for line in rig._kept}
        asking = {account: mac.name for mac in self.macs for account in mac.asks() if account in working}
        if asking:
            account, mac = next(iter(asking.items()))
            line = [one for one in rig.authority.sign_ins if one.account == account][-1]
            raise AssertionError(f"{mac} asks for a new sign-in of {line} (seed {self.seed})")
        for mac in self.macs:
            for who in self.accounts:
                if self.holds(mac, who):
                    try:
                        mac.renew(who)
                    except DeckError:
                        pass            # one in use that AccountDeck may not renew now, or one it can't
        settle(rig)
        rig.live(SETTLE + IDLE, step=300)
        settle(rig)
        rig.check()
        working = {line.account for line in rig._kept}
        rig.nothing_lost(*(line for line in rig.authority.sign_ins if line.account not in working))

    def mac(self, i, linked=False):
        macs = self.macs[1:] if linked else self.macs
        mac = macs[i % len(macs)]
        return mac if mac.engine is not None else None

    def who(self, i):
        return self.accounts[i % len(self.accounts)]

    def holds(self, mac, who):
        row = mac.engine.store.find(who.provider, who.identity)
        return row is not None and not is_frozen(row) and mac.record(who) is not None

    def do(self, name, a, b, x):
        rig, provider = self.rig, self.provider
        linked, mac, who = self.mac(a, linked=True), self.mac(a), self.who(b)
        try:
            if name == "borrow" and linked is not None and not self.holds(linked, who):
                borrow(linked, who, **({"again": True} if x < 0.2 else {}))
            elif name == "swap" and linked is not None and not self.holds(linked, who):
                held = [one for one in self.accounts if self.holds(linked, one)]
                if held:
                    borrow(linked, who, swap_for=state_id(linked, held[0]))
            elif name == "give_back" and linked is not None and self.holds(linked, who):
                ask(linked, "link-give-back", {"account": linked.account(who)["id"], "anyway": x < 0.3})
            elif name == "recall" and self.macs[0].engine is not None:
                main = self.macs[0]
                if main.engine.store.find(who.provider, who.identity) is not None:
                    ask(main, "link-recall", {"account": main.account(who)["id"], "on": True})
            elif name == "use" and mac is not None and self.holds(mac, who):
                mac.use(who)
            elif name == "session" and mac is not None:
                kind = "codex" if provider == "codex" else "terminal"
                if mac.name in self.session:
                    session = self.session.pop(mac.name)
                    session.renew()
                    session.end()
                else:
                    session = mac.session(kind)
                    session.renew()
                    if x < 0.5:
                        self.session[mac.name] = session
                    else:
                        session.end()
            elif name == "by_hand" and mac is not None:
                kept = set(rig._kept)
                mac.type_login(provider, (HOME, WORK, TEAM)[b])
                self.ended.extend(kept - set(rig._kept))    # what the person wrote over, which AccountDeck hadn't yet
            elif name == "live":
                rig.live((30, 120, 600, IDLE, 3600)[int(x * 5)], step=60 if x < 0.6 else 300)
            elif name == "settle":
                settle(rig)
            elif name in ("crash", "power") and mac is not None:
                with mac.crash(nth=1 + int(x * 40), power=name == "power", must=False):
                    settle(rig)
                    rig.live(120, step=60)
                if mac.engine is None:
                    mac.start()
            elif name == "copy" and mac is not None:
                self.saved.setdefault(mac.name, []).append(mac.copy())
            elif name == "put_back" and mac is not None and self.saved.get(mac.name):
                copies = self.saved[mac.name]
                put_back(mac, copies[int(x * len(copies))], ("data", "database", "whole")[b])
            elif name == "backup" and mac is not None:
                mac.engine.store.backup()
                self.backups.add(mac.name)
            elif name == "damage" and mac is not None and mac.name in self.backups:
                mac.stop()
                mac.damage_database()
                mac.start()
            elif name == "faults":
                rig.hub.drop((0.0, 0.1, 0.3)[a])
                rig.hub.duplicate((0.0, 0.2, 0.5)[b])
                rig.hub.reorder(int(x * 4))
            elif name == "partition" and len(self.macs) > 1:
                rig.partition(self.macs[0], self.macs[1 + a % (len(self.macs) - 1)], on=x < 0.5)
            elif name == "sleep" and mac is not None:
                mac.sleep()
                rig.live((300, 3600, 4 * 3600)[b], step=600)
                mac.wake()
            elif name == "clock" and mac is not None:
                mac.skew += (-3600, -120, 120, 3600, 86400)[int(x * 5)]
            elif name == "end":
                line = [one for one in rig.authority.sign_ins if one.account == who.account][-1]
                line.ended = "ended by the provider in the walk"
                self.ended.append(line)
        except DeckError:
            pass                        # refused, as a person sees it: busy, not now
        except AssertionError as error:
            if "(seed " in str(error):
                raise                   # the check
            # a step of the rig that didn't come about (a switch refused)

    # ---- telling ----
    def shrink(self, failed):
        """The shortest run that still fails, as indexes: the steps up to the failure, then halves, quarters... and
        single steps taken out while it still fails (at most 80 more runs)."""
        index = failed[0] if failed[0] >= 0 else len(self.steps) - 1
        keep, size, tries = list(range(index + 1)), max(1, (index + 1) // 2), 0
        while size >= 1 and tries < 80:
            start, changed = 0, False
            while start < len(keep) and tries < 80:
                trial = keep[:start] + keep[start + size:]
                tries += 1
                if trial and self.play(set(trial)) is not None:
                    keep, changed = trial, True
                else:
                    start += size
            size = size // 2 if not changed or size > 1 else 0
        return keep

    def told(self, keep, failed):
        index, error = failed
        lines = [f"walk seed {self.seed} ({self.provider}{', three Macs' if self.three else ''}) fails at "
                 f"{'the end' if index < 0 else f'step {index}'}: {str(error).splitlines()[0]}",
                 f"  its shortest failing run, {len(keep)} steps: ACCOUNTDECK_RIG_WALK={self.seed}:"
                 + ",".join(map(str, keep))]
        lines += [f"    {i}: {self.steps[i][0]} {self.steps[i][1:]}" for i in keep]
        return "\n".join(lines)


class WayOut(Walk):
    """A walk whose end switches Codex on the Main Mac to another account and lets thirteen days pass (P8-11's way
    out), then checks that Work's newest working sign-in is on the Main Mac, which asks for nothing."""

    def end(self):
        rig, main = self.rig, self.macs[0]
        _home, work, team = self.accounts
        main.use(team)
        settle(rig)
        rig.live(13 * 86400, step=4 * 3600)
        settle(rig)
        rig.check()
        kept = {str(line): rig.where(line) for line in rig.authority.sign_ins if line.account == work.account}
        kept = {line: where for line, where in kept.items() if not where["lost"]}
        if [where["on"] for where in kept.values()] != [["Main"]] or main.asks():
            raise AssertionError(f"Work after the way out: {kept}, the Main Mac asks for {main.asks()} (seed {self.seed})")
        working = {line.account for line in rig._kept}
        rig.nothing_lost(*(line for line in rig.authority.sign_ins if line.account not in working))


class S19Tests(ScenarioTestCase):
    """S19: seeded walks of 100 steps. By default the seeds in DEFAULT_WALKS; ACCOUNTDECK_RIG_WALKS=50 plays the seeds 0
    to 49 as well (or "20-29": those). A seed that fails in the full run goes into the default set: its shortest failing
    run, as an expected failure with its finding's number (FAILING_WALKS), which the full run then passes over. A walk
    that fails is told with its seed and its shortest failing run; ACCOUNTDECK_RIG_WALK=seed:i,j,... plays just those
    steps of that walk again, in place of the default walks."""

    def test_s19_the_default_walks(self):
        only = os.environ.get("ACCOUNTDECK_RIG_WALK")
        if only:
            seed, _, steps = only.partition(":")
            keep = sorted({int(i) for i in steps.split(",")}) if steps else None
            walk = Walk(self, int(seed))
            failed = walk.play(None if keep is None else set(keep))
            if failed is not None:
                raise AssertionError(walk.told(keep or [], failed)) from failed[1]
            return
        self.walks(DEFAULT_WALKS)

    def failing(self, seed):
        walk = Walk(self, seed)
        failed = walk.play(set(FAILING_WALKS[seed]))
        if failed is not None:
            raise AssertionError(walk.told(list(FAILING_WALKS[seed]), failed)) from failed[1]

    @unittest.expectedFailure
    def test_s19_walk_17_p8_9(self):
        """Walk 17's shortest failing run (Codex, two Macs): P8-9 (the moves', §0A A35 point 1), Team's sign-in usable
        on both Macs. The Laptop gives
        Team back while it can't reach the Main Mac; its database is damaged and comes back from its backup; the whole
        Main Mac is put back from before Team was lent. The Main Mac declines the return `unreadable` (its one-time key
        went with the put-back), the Laptop takes Team back (`returned`), and the Main Mac's copy from the put-back is
        usable as well."""
        self.failing(17)

    @unittest.expectedFailure
    def test_s19_walk_18_p8_10(self):
        """Walk 18's shortest failing run (Claude Code): P8-10 (the moves', §0A A35 point 2). The Laptop holds Work; the person signs in to Work by
        hand on the Main Mac (§7.4: left in Claude Code, not saved); the provider ends that new sign-in; Work comes back
        from the Laptop into the row, and the Main Mac asks for a new sign-in of Work all the same: the row is
        `reauth_required` from the dead login in Claude Code, while the sign-in that came back works."""
        self.failing(18)

    @unittest.expectedFailure
    def test_s19_walk_19_p8_11(self):
        """Walk 19's shortest failing run (Codex, three Macs): P8-11. The person signs in to Work by hand on the Air,
        whose T1 puts that sign-in away, as the Main Mac's Work looks healthy. On the Main Mac a session uses Work's
        saved login up, and the person types Home over the new one; then the Main Mac switches Codex back to Work, with
        the used-up login, and renews nothing (Codex may be using it). Nothing tells the Main Mac that Work's login is
        dead, so T6 never offers the Air's put-away one, the only one that works: played on by hand, Codex's own renewal
        there is refused and eleven days later nothing has changed. Accepted as a limit of 2.4 (§0A A35 point 5, the
        same as a Codex sign-in that dies while Codex uses it): not open work. Its way out is `test_p8_11_the_way_out`."""
        self.failing(19)

    def test_p8_11_the_way_out(self):
        """§0A A35 point 5: walk 19's shortest run, then Codex on the Main Mac is switched to another account and time
        passes. Once Work's saved login is due for AccountDeck's own renewal, which is refused, T6 on the Air offers
        its put-away sign-in, and Work works on the Main Mac again without a new sign-in. In this walk that came between
        five and nine days after the switch (the made-up Codex's access token lasts ten), not at the switch itself."""
        walk = WayOut(self, 19)
        failed = walk.play(set(FAILING_WALKS[19]))
        if failed is not None:
            raise AssertionError(walk.told(list(FAILING_WALKS[19]), failed)) from failed[1]

    @unittest.expectedFailure
    def test_s19_walk_47_p8_8(self):
        """Walk 47's shortest failing run (Codex, three Macs): P8-8, which `P8EightTests` plays on two Macs. Accepted as
        a limit of 2.4 (§0A A35 point 4): not open work."""
        self.failing(47)

    @unittest.skipUnless(WALKS, f"the full S19 runs with ACCOUNTDECK_RIG_WALKS=50 (here only seeds {DEFAULT_WALKS}, and "
                                f"the shortest failing runs of {sorted(FAILING_WALKS)})")
    def test_s19_fifty_seeded_runs_of_a_hundred_steps(self):
        self.walks([seed for seed in walk_seeds(WALKS) if seed not in DEFAULT_WALKS and seed not in FAILING_WALKS])

    def walks(self, seeds):
        told, tell = [], os.environ.get("ACCOUNTDECK_RIG_TELL")
        for seed in seeds:
            walk, began = Walk(self, seed), time.monotonic()
            failed = walk.play()
            if tell:
                print(f"\nS19 walk {seed}: {'fails' if failed else 'passes'} in {time.monotonic() - began:.1f} s",
                      flush=True)
            if failed is not None:
                told.append(walk.told(walk.shrink(failed), failed))
                if tell:
                    print(told[-1], flush=True)
        if told:
            self.fail(f"{len(told)} of {len(seeds)} walks fail:\n" + "\n".join(told))


LEFTOVERS = ("link-out-", "link-in-", "link-retired-")


class HundredLendsTests(ScenarioTestCase):
    """The moves' step 7, given to P8 by the lead: the Main Mac lends Work and the Laptop gives it back (`Moves.lend`,
    `Moves.give_back`, as a Switch there and Give It Back ask for them, and asked again while they answer `later` or
    `waiting` and nothing is under way), a hundred times in a row, with 30% of all notes dropped at random (seeded), both apps. Each move is waited for, with time
    passing, until it is over on both Macs. At the end nothing is lost, nothing is on two Macs, no move is open, and
    neither vault has a `link-out`, `link-in`, `link-retired` or unfinished switch left. Each Linked Mac's switch of
    R7 leaves its finished record, as every switch does since 2.3.0 (`FileTransaction.commit`): a hundred lends, a
    hundred such records on the Laptop. About two minutes: it runs with the full S19."""

    @unittest.skipUnless(WALKS, "runs with ACCOUNTDECK_RIG_WALKS set, with the full S19 (about two minutes)")
    def test_a_hundred_lends_at_30_percent_loss(self):
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider, seed=7)
                rig.hub.drop(0.3)
                for number in range(100):
                    for there, act in (("Laptop", lambda: rig.lend(work, laptop)), ("Main", lambda: rig.give_back(work))):
                        for _ in range(40):
                            if rig.where(work)["on"] == [there] and not self.open_moves(main, laptop):
                                break
                            if rig.where(work)["on"] != [there] and not self.open_moves(main, laptop):
                                try:
                                    act()       # again while it answers `later` or `waiting`, as a request is asked again
                                except DeckError:
                                    pass        # busy, as the owner would be told
                            rig.live(30, step=10)
                        else:
                            self.fail(f"lend {number + 1}: not on the {there} after 20 minutes: {rig.where(work)}, "
                                      f"open {self.open_moves(main, laptop)}")
                rig.hub.drop(0.0)
                settle(rig)
                rig.check()
                rig.nothing_lost()
                self.assertEqual(self.open_moves(main, laptop), [])
                self.assertEqual({mac.name: self.left(mac) for mac in (main, laptop)}, {"Main": [], "Laptop": []})

    @staticmethod
    def open_moves(*macs):
        return [(mac.name, move["kind"], move["state"]) for mac in macs for move in mac.tables().moves
                if move["closed"] is None]

    @staticmethod
    def left(mac):
        names = [path.name.partition(".")[0] for path in mac.paths.data_dir.glob("vault/*")]
        unfinished = [name for name in names if name.startswith("transaction-")
                      and (mac.engine.vault.get(name) or {}).get("status") not in ("complete", "rolled_back")]
        return sorted({name for name in names if name.startswith(LEFTOVERS)} | set(unfinished))


if __name__ == "__main__":
    unittest.main()
