"""The scenarios of SPEC §11 (S1 to S38), each played with the real Moves and the real LinkService on the made-up Macs of
tests/link_rig.py. The rig's check runs after every note and every tick, and each scenario ends with it holding and no
fault of the TokenAuthority: no sign-in usable on two Macs, none used once a newer one exists, and none lost that §6.13
doesn't allow."""
from tests.link_rig import RigTestCase, crash_everywhere, sweep_stride    # first: it turns safe mode on
from tests.link_rig import PACE, VAULT_SUFFIX, cli_profile

import errno
import itertools
from pathlib import Path
import json
import os
import re
import threading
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
# A sweep here plays one step in 3; ACCOUNTDECK_RIG_EVERY=1 plays every one, much longer (link_rig.RIG_EVERY).
EVERY = sweep_stride(3)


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


def from_afar(rig, mac, call):
    """The page of Linked Mac `mac` calls `call`, which waits for the Main Mac's answer as the HTTP handler does, while
    the Macs take turns: (its answer, its DeckError). As `RequestTests.ask` in tests/test_link_deck.py."""
    out = {}

    def page():
        try:
            out["answer"] = call()
        except DeckError as error:
            out["error"] = error
        except Exception as error:          # the test fails with it, not with a thread's print
            out["broke"] = error
    thread = threading.Thread(target=page, daemon=True)
    thread.start()
    until = time.monotonic() + 5
    while not mac.link.requests and thread.is_alive() and time.monotonic() < until:
        time.sleep(0.005)
    rig.run()
    thread.join(10)
    if "broke" in out:
        raise out["broke"]
    return out.get("answer"), out.get("error")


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
                theirs, mine = main.account(work)["id"], laptop.account(work)["id"]

                def minutes_left():
                    """Until it goes back: in the Laptop's own list, in its view of the Main Mac, and on the Main Mac."""
                    return [None if at is None else round((at - rig.clock()) / 60) for at in (
                        next(one["returns_at"] for one in state["accounts"] if one["id"] == key) for state, key in (
                            (laptop.engine.snapshot(), mine), (laptop.engine.snapshot(main=True), theirs),
                            (main.engine.snapshot(), theirs)))]
                rig.live(300)
                self.assertEqual(minutes_left(), [None] * 3)        # a session uses it: nobody knows (two-Macs test F5)
                session.end()
                rig.live(600)
                self.assertEqual(minutes_left(), [20] * 3)
                rig.live(IDLE - 600)
                settle(rig)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()

    def test_s1_codex_auto_switch_waits_for_the_laptop_to_return_the_sign_in(self):
        """The Main Mac needs Work, but only the Laptop can use it. Only after it
        comes back may an automatic switch put Work into the Main Mac's Codex."""
        rig, main, laptop, work = self.two_macs("codex")
        home = main.account(HOME, "codex")
        rig.authority.usage[home["identity"]] = {"rateLimits": {"limitId": "codex", "primary": {
            "usedPercent": 98, "windowDurationMins": 300, "resetsAt": rig.clock() + 7200}}}
        lend_and_take(rig, laptop, work)
        self.assertEqual(main.engine._refresh(home["id"], read_only=True), "ok")
        main.engine.update_settings({"codex_autoswitch": True})
        self.assertFalse(laptop.engine.prefs.get("codex_autoswitch"))
        settle(rig)
        self.assertEqual((main.live("codex"), laptop.live("codex")), (home["identity"], work.identity))
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        give_back(rig, laptop, work)
        self.assertEqual(main.engine._refresh(main.account(work)["id"], read_only=True), "ok")
        settle(rig)
        self.assertEqual((main.live("codex"), rig.where(work)["on"]), (work.identity, ["Main"]))
        rig.nothing_lost()

    def test_s1_an_account_that_is_kept_says_so_on_both_macs(self):
        """§6.4, found in the first live run: Keep It Here is pressed on the Laptop and only its own link row has it. The
        Main Mac, and the Laptop's view of it, said "Goes back 30 min after the last session there" of an account that
        stays where it is."""
        rig, main, laptop, work = self.two_macs("claude_cli")
        borrow(laptop, work)
        settle(rig)
        theirs, mine = main.account(work)["id"], laptop.account(work)["id"]

        def says(keep):
            """On the Main Mac, and in the Laptop's view of it."""
            ask(laptop, "link-keep", {"account": mine, "keep": keep})
            rig.live(60)
            return [next((one["kept"], one["returns_at"] is None, one["returns_text"]) for one in state["accounts"]
                         if one["id"] == theirs) for state in (main.engine.snapshot(), laptop.engine.snapshot(main=True))]
        self.assertEqual(says(True), [(True, True, "Kept on Laptop")] * 2)
        rig.live(2 * IDLE)
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        self.assertEqual([kept for kept, _open, _text in says(False)], [False] * 2)
        settle(rig)
        self.assertEqual(rig.where(work)["on"], ["Main"])           # not used for longer than that: it goes back at once
        rig.nothing_lost()

    def test_s1_a_borrowed_sign_in_that_ended_is_nobodys_in_the_main_macs_view(self):
        """§5.2: the provider ends Work's sign-in while the Laptop's terminals are on it. The Main Mac then says "Sign in
        again": nobody has it. The Laptop's view of the Main Mac went on saying that the Laptop uses it, against the
        contract (which safe mode holds it to)."""
        rig, main, laptop, work = self.two_macs("claude_cli")
        borrow(laptop, work)
        settle(rig)
        work.ended = "the provider ended it"
        rig.live(900)                                       # its next readings are refused
        state = laptop.engine.snapshot(main=True)
        row = next(one for one in state["accounts"] if one["id"] == main.account(work)["id"])
        self.assertEqual((row["place"], row["in_use_on"], [mac["holds"] for mac in state["link"]["macs"]]),
                         ("nowhere", None, [[], []]))

    def test_s1_what_the_lists_say_on_the_way(self):
        """§5.2, §0A A52: a deck from the middle of a lend says "moving", and every Linked Mac read that as "Coming back
        to Main…". On the Laptop, which had the account by then, the Main Mac's view also contradicted the Laptop's own
        `holds`, so the contract refused it. What a Mac has itself, and its own open move, say more than such a deck; to
        the others the deck names the Mac the sign-in goes to."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                air = rig.mac("Air")
                rig.link(main, air)
                settle(rig)
                theirs = main.account(work)["id"]

                def says(mac):
                    """Where Work is in the Mac's own list, and in its view of the Main Mac (safe mode holds both
                    against the contract)."""
                    return [next((one["place"], one["place_text"]) for one in state["accounts"] if one["id"] == key)
                            for state, key in ((mac.engine.snapshot(), state_id(mac, work)),
                                               (mac.engine.snapshot(main=True), theirs))]
                borrow(laptop, work)
                laptop.turn()
                for text in (("moving", "Moving to Laptop…"), ("unknown", "Waiting to hear from Laptop")):
                    main.turn()                                     # the lend goes out; the Laptop hasn't looked yet
                    rig.pass_time(protocol.DECK_GAP if text[0] == "moving" else protocol.UNKNOWN_AFTER)
                    main.tick()
                    main.turn()
                    air.turn()
                    self.assertEqual(says(air), [text, text])
                laptop.turn()                                       # it takes the sign-in, and that deck
                self.assertEqual(says(laptop), [("here", None), ("other", "In use on Laptop")])
                rig.run()                                           # "took" is heard, and no new deck comes yet
                ask(laptop, "link-give-back", {"account": laptop.account(work)["id"], "anyway": True})
                self.assertEqual(laptop.link.deck["accounts"][1]["link"]["status"], "unknown")
                self.assertEqual(says(laptop), [("moving", "Coming back to Main…")] * 2)
                settle(rig)
                rig.pass_time(protocol.DECK_GAP)
                settle(rig)
                self.assertEqual((says(laptop), says(air)), ([("main", None), ("here", None)],) * 2)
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

    def test_s2_only_auto_switch_says_that_the_old_one_was_out(self):
        """Two-Macs test F6: the owner's own Switch while an account is borrowed is told as any borrow. `swapped` ("Work
        was out and went back to Main") and its notice tell of the swap that auto-switch asked for."""
        for owner, told in ((True, ["moved_here", "moved_here"]), (False, ["moved_here", "swapped"])):
            with self.subTest(owner=owner):
                rig, main, laptop, work = self.two_macs()
                solo = main.add("claude_cli", SOLO)
                rig.pass_time(protocol.DECK_GAP)
                settle(rig)
                borrow(laptop, work)
                settle(rig)
                if owner:
                    borrow(laptop, solo, swap_for=state_id(laptop, work))
                else:
                    laptop.link.swap_needed("claude_cli", "out")
                settle(rig)
                rig.live(120)
                self.assertEqual((rig.where(work)["on"], rig.where(solo)["on"]), (["Main"], ["Laptop"]))
                alerts = laptop.engine.store.alerts(include_dismissed=True, limit=100)
                self.assertEqual(sorted(one["window"] for one in alerts if one["window"] in ("moved_here", "swapped")), told)
                self.assertEqual([one["kind"] for one in laptop.engine.snapshot()["link"]["notice"]], [] if owner else ["swap"])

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

    def test_s4_a_saved_codex_sign_in_says_whose_it_is(self):
        """Save Sign-In's report names the account by its id in this Mac's own state, at once (two-Macs test F2). The page
        went by the Main Mac's deck, which still said "signed out" then, and told the owner that it was another account's.
        Where the Laptop has the account, the Main Mac's view has another id for it: its e-mail and name are the same."""
        rig, main, laptop, work = self.two_macs("codex")

        def named(mac, email):
            mac.sign_in(email, provider="codex")
            report = mac.engine.snapshot()["report"]
            self.assertEqual((report["kind"], report["outcome"]), ("finish-login", "success"))
            return report["account"]

        def row(key, **view):
            return next((one["email"], one["label"]) for one in laptop.engine.snapshot(**view)["accounts"] if one["id"] == key)
        theirs = main.account(work)["id"]
        ended(main, work)
        settle(rig)
        self.assertEqual((named(laptop, WORK), state_id(laptop, work)), (theirs, theirs))       # it goes to the Main Mac
        self.assertIsNone(named(laptop, SOLO))                                                  # in nobody's list yet
        settle(rig)
        self.assertEqual(named(main, WORK), theirs)
        borrow(laptop, work)
        settle(rig)
        mine = laptop.account(work)["id"]
        self.assertEqual((named(laptop, WORK), state_id(laptop, work)), (mine, mine))           # it stays on the Laptop
        self.assertEqual(row(mine), row(theirs, main=True))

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

    def test_s7_an_outcome_that_changes_and_changes_back(self):
        """K4, §0A A54 point 4: the Main Mac's Work dies before its turn, so the plan asks again; then the owner signs in
        to it there. Each outcome is what they confirmed, so the plan goes on and asks nothing."""
        rig, main, laptop, theirs, mine = self.joined("codex", (WORK,), main_has=(WORK,))
        self.confirm(laptop)
        ended(main, theirs[WORK])
        rig.live(SETTLE + 60)
        self.assertEqual((self.plan(laptop)["state"], self.outcomes(laptop)), ("ready", {"work": "coming"}))
        main.sign_in(WORK, provider="codex")
        rig.live(SETTLE + 60)
        self.assertEqual((self.plan(laptop)["state"], rig.where(mine[WORK])["on"]), ("done", []))
        rig.nothing_lost()

    def test_s7_unlink_while_the_plan_runs(self):
        """U2, §0A A54 point 1: what hasn't gone yet stays this Mac's own, as Unlink says. The merge went on until the
        Main Mac had it all."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.joined(provider, (WORK, "team@example.com", SOLO))
                self.confirm(laptop)
                rig.live(protocol.OWN_SETTLE - 2, step=5)           # the first one is on its way
                laptop.engine.action("link-unlink", {})
                rig.live(120, step=5)
                self.assertEqual([rig.where(one)["on"] for one in mine.values()], [["Main"], ["Laptop"], ["Laptop"]])
                self.assertEqual(laptop.link.role, "standalone")
                rig.nothing_lost()

    def test_s7_unlink_brings_a_dead_one_back_and_it_stays(self):
        """U4 brings back what was put away, also one the provider has ended since: it asks for a sign-in here. The rules
        for a sign-in made by hand ended it as a leftover while the last word was on its way (two-Macs test F8)."""
        rig, main, laptop, theirs, mine = self.joined("codex", (WORK,), main_has=(WORK,))
        self.confirm(laptop)
        rig.live(SETTLE + 60)
        mine[WORK].ended = "the provider ended it"
        with mock.patch.object(laptop.link.moves, "_say_unlinked", return_value=False):
            laptop.engine.action("link-unlink", {})
            rig.live(30, step=5)
        rig.live(60, step=5)
        self.assertEqual(laptop.link.role, "standalone")
        self.assertIsNotNone(laptop.account(WORK))
        rig.nothing_lost(mine[WORK])

    def test_s7_unlink_says_nothing_about_what_it_brings_back(self):
        """Two-Macs re-check R5: while Unlink runs, a sign-in that U4 has just brought back is none made by hand. No
        notice says that it is put away once no session uses it here."""
        rig, main, laptop, theirs, mine = self.joined("codex", (WORK,), main_has=(WORK,))
        self.confirm(laptop)
        rig.live(SETTLE + 60)
        self.assertEqual(rig.where(mine[WORK])["on"], [])
        with mock.patch.object(laptop.link.moves, "_say_unlinked", return_value=False):
            laptop.engine.action("link-unlink", {})
            rig.live(30, step=5)
            self.assertEqual(rig.where(mine[WORK])["on"], ["Laptop"])
            notices = laptop.engine.snapshot()["link"]["notice"]
            self.assertEqual([one for one in notices if one["kind"] == "by_hand"], [])
        rig.live(60, step=5)
        self.assertEqual((laptop.link.role, rig.where(mine[WORK])["on"]), ("standalone", ["Laptop"]))
        rig.nothing_lost()

    def test_s7_a_codex_sign_in_made_again_while_the_plan_runs(self):
        """Two-Macs test F3: Work is dead on both Macs, and the Laptop's Codex is on its ended login. The new sign-in made
        there reaches the Main Mac, which asks for nothing. The dead login in Codex held it back for good."""
        rig, main, laptop, theirs, mine = self.joined("codex", (WORK,), main_has=(WORK,), live=WORK)
        self.confirm(laptop)
        ended(main, theirs[WORK])
        mine[WORK].ended = "the provider ended it"
        rig.live(1200, step=60)
        new = laptop.sign_in(WORK, provider="codex")
        if self.plan(laptop)["state"] == "ready":
            self.confirm(laptop)
        rig.live(3600, step=60)
        self.assertEqual(rig.where(new)["on"], ["Main"])
        rig.nothing_lost()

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


class S22Tests(ScenarioTestCase):
    """S22 (§0A A12, A38): a Linked Mac names accounts `held` that it doesn't hold (forged, as in W2Tests), and the
    owner removes it on the Main Mac. Its parts were probed (reports/P8-scenarios.md, S22); one of them costs a sign-in,
    a limit of 2.4 (§0A A47)."""

    @unittest.expectedFailure
    def test_s22_a_sign_in_made_while_a_claim_stood_p8_19_a47(self):
        """P8-19, ruled as §0A A47: a limit of 2.4, nothing is built (it takes a forged claim, and costs one Sign In
        Again). Codex. The Laptop names Work `held` at an epoch above the Main Mac's, and the Main Mac puts its own
        sign-in of Work away. The owner signs in to Work again on the Main Mac: the claim stands, so that sign-in is put
        away too. Then the owner removes the Laptop (M1, M2): what was put away for the claim is deleted (§0A A12 point
        4), and the owner's new sign-in stays put away. T7 brings Codex back only on `dead`, and with the Laptop gone
        Work is nobody's, not dead: Work asks for a sign-in. Claude Code loses nothing in the same run."""
        rig, main, laptop, work = self.two_macs("codex")
        epoch = next((link["epoch"] for link in main.tables().linked if link["identity"] == work.identity), 0)
        forged = {"provider": "codex", "identity": work.identity, "main_id": None, "epoch": epoch + 1, "status": "held",
                  "keep": False, "idle_s": 0.0, "login_ends_at": None, "health": "ok"}
        real = laptop.link.moves.holdings
        with mock.patch.object(laptop.link.moves, "holdings", lambda: [*real(), forged]):
            settle(rig)
            rig.live(SETTLE, step=60)
            again = main.sign_in(WORK, provider="codex")
            settle(rig)
            self.assertEqual([one.partition(":")[0] for one in rig.where(again)["put away"]], ["Main"])
            rig.may_lose(work)
            ref = protocol.short_ref("mac", laptop.id)
            plan = main.engine.action("link-remove-plan", {"mac": ref})["plan"]
            main.engine.action("link-remove", {"mac": ref, "plan_id": plan["plan_id"]})
        settle(rig)
        rig.live(86400, step=3600)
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


class S27Tests(ScenarioTestCase):
    """S27 (§0A A11 point 4, A24 point 1, A25, A26 point 2; §6.2, §6.3 R4b): a sign-in that belongs to another account
    comes by each kind of move, for both apps. The Mac that was to take it asks whose it is (Claude Code: the provider,
    once `prove` renewed it; Codex: one look that renews nothing), declines it `unusable`, never uses it, and tells
    `wrong_account` once for that Mac and sign-in, after the quiet hours. An offer of the same one again (a Codex give
    back that goes again by itself, or T6 again every hour) is declined again and tells nothing.

    Such a sign-in can only be planted (`Mac.plant`, what must never happen): a record that names Work and carries a
    stranger's login. For Codex it keeps Work's `account_id` beside the stranger's tokens, so that R3 lets it through and
    only the look can tell; the made-up Codex answers whose a login is only with `TokenAuthority.asks_whose` on, as
    `Codex._probe` does. The stranger's sign-in is excused from the check that names a login filed under another
    account, and Work's own, written over, may be lost."""

    def plant(self, rig, mac, who, key=None):
        """Puts a stranger's login into `who`'s record on `mac`, or into the put-away record `key`; its SignIn."""
        rig.authority.asks_whose = True
        stored = mac.engine.vault.get(key) if key else None
        held = stored["record"] if key else mac.record(who, who.provider)
        stranger, login = rig.authority.sign_in(who.provider, "stranger@example.test")
        if who.provider == "codex":
            planted = {**held, "tokens": {**login["tokens"], "account_id": held["tokens"]["account_id"]}}
        else:
            made = cli_profile(login[0], held["oauthAccount"], mac.clock())
            planted = {**held, "credentials": made["credentials"], "fingerprint": made["fingerprint"],
                       "verified": made["fingerprint"]}
        rig.may_lose(who, stranger)
        rig.excused.add(stranger)
        mac.plant(key or mac.account(who, who.provider)["id"], {**stored, "record": planted} if key else planted)
        rig.take_stock()
        return stranger

    def told(self, rig, receiver, giver, stranger):
        """Lives until `receiver` tells `wrong_account`, but six hours at least, and one hour more: told once, and the
        stranger's sign-in never on `receiver`. Last, the words: they name `giver` and Work (§6.3). A Codex sign-in goes
        (again) after five hours here: it has to idle for 30 minutes, of which a long step of `Rig.live` counts one. The
        alert waits out the quiet hours, ten at most: whether it falls into them is up to this Mac's time zone."""
        begun = rig.clock()
        for _ in range(18 * 3):
            if self.alerts(receiver) and rig.clock() - begun >= 6 * 3600:
                break
            rig.live(1200, step=600)
        rig.live(3600, step=600)
        self.assertEqual(len(self.alerts(receiver)), 1, self.alerts(receiver))
        self.assertNotIn(receiver.name, rig.where(stranger)["on"])
        self.assertEqual(self.alerts(receiver), [(f"{giver.name} sent a sign-in for work that belongs to another account",
                                                  "It was not used.")])

    @staticmethod
    def alerts(mac):
        return [(one["title"], one["message"]) for one in mac.engine.store.alerts() if one["window"] == "wrong_account"]

    def declined(self, receiver, who, kind, *, again=False):
        """Every `kind` of `who` that came to `receiver` was declined `unusable`; with `again`, more than once."""
        seen = [(move["state"], move["reason"]) for move in receiver.tables().moves
                if move["identity"] == who.identity and move["kind"] == kind]
        self.assertEqual(set(seen), {("declined", "unusable")}, seen)
        if again:
            self.assertGreater(len(seen), 1, seen)

    def test_s27_given_back(self):
        """The Laptop gives Work back with a stranger's login in its record: the Main Mac declines it. Codex's goes
        again by itself, 10 minutes doubling to 60 after each (§6.2), and is declined again."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                lend_and_take(rig, laptop, work)
                laptop.use(laptop.add(provider, SOLO))      # Work stays here, out of use: its record goes as it is
                settle(rig)
                stranger = self.plant(rig, laptop, work)
                give_back(rig, laptop, work)
                self.told(rig, main, laptop, stranger)
                self.declined(main, work, "return", again=provider == "codex")

    def test_s27_swapped(self):
        """The Laptop swaps Work, with a stranger's login in its record, for Team: Team is lent and taken, and the return
        half is declined as a give back is."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                team = main.add(provider, TEAM)
                lend_and_take(rig, laptop, work)
                laptop.use(laptop.add(provider, SOLO))
                settle(rig)
                stranger = self.plant(rig, laptop, work)
                borrow(laptop, team, swap_for=state_id(laptop, work))
                settle(rig)
                self.assertEqual([move["state"] for move in main.tables().moves if move["identity"] == team.identity],
                                 ["took"])
                self.told(rig, main, laptop, stranger)
                self.declined(main, work, "return", again=provider == "codex")

    def test_s27_lent_claude_code(self):
        """The Main Mac lends Work with a stranger's login in its record: the Laptop declines it and tells it itself
        (§0A A25 point 2, a Linked Mac's own `wrong_account`). Codex below."""
        self.lent("claude_cli")

    def test_s27_lent_codex_p8_13(self):
        """Finding P8-13 (the moves', of the second kind), fixed in `183f028`: the same with Codex. The Laptop declines
        it, tells it once, and never uses it. Until `183f028` the alert said "Main sent a sign-in for stranger that
        belongs to another account": the Laptop has no row of Work, so `Moves._label` named the account from the record
        itself, whose id token is the stranger's. Now it names the account the move was for ("a sign-in for work"), as
        §6.3 says."""
        self.lent("codex")

    def lent(self, provider):
        rig, main, laptop, work = self.two_macs(provider)
        stranger = self.plant(rig, main, work)
        borrow(laptop, work)
        settle(rig)
        self.declined(laptop, work, "lend")
        self.told(rig, laptop, main, stranger)

    def test_s27_delivered(self):
        """The Main Mac's own Work ends, and T6 sends the Laptop's put-away sign-in of it, which is a stranger's: the
        Main Mac declines it. Claude Code's is deleted then (`unusable` after a renewal); Codex's stays put away, and T6
        offers it again every hour, which tells nothing more (§0A A24 point 1, A26 point 2)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = N58to60Tests.put_away(self, provider)
                (path,) = laptop.paths.data_dir.glob("vault/link-retired-*" + VAULT_SUFFIX)
                stranger = self.plant(rig, laptop, mine, key=path.name.removesuffix(VAULT_SUFFIX))
                ended(main, theirs)
                settle(rig)
                self.told(rig, main, laptop, stranger)
                self.declined(main, mine, "deliver", again=provider == "codex")
                away = [one.partition(":")[0] for one in rig.where(stranger)["put away"]]
                self.assertEqual(away, ["Laptop"] if provider == "codex" else [])


class S28Tests(ScenarioTestCase):
    """S28 (§0A A18): a Linked Mac in the wrong hands. All of it was probed on two Macs (reports/P8-scenarios.md, S28):
    17 accounts brought, a Codex one with a made-up end, a switch to one, a removal, a rename to the Main Mac's name,
    the shared alerts off, the five alerts dismissed, four silent days while it holds Work, a note too long, then
    Remove This Mac. Here: the part that no other test plays and that could lose a sign-in, and P8-20."""

    def test_s28_remove_this_mac_keeps_what_the_owner_accepted(self):
        """§0A A18 point 1 g: the Laptop brought Lambda and Mu, and the owner accepted Lambda at the Main Mac. Remove
        This Mac's plan names both, and which was accepted; Mu goes with the Laptop, Lambda stays and works on the Main
        Mac. No other test has an accepted one at the removal (test_link_moves has one that nobody accepted): a change
        that took it too would lose the owner's sign-in."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                lam = S4Tests.signed_in(self, laptop, "lambda@example.test", provider)
                mu = S4Tests.signed_in(self, laptop, "mu@example.test", provider)
                settle(rig)
                rows = {who: main.engine.store.find(provider, who.identity) for who in (lam, mu)}
                main.engine.action("link-accept", {"provider": provider, "ids": [rows[lam]["id"]]})
                ref = protocol.short_ref("mac", laptop.id)
                plan = main.engine.action("link-remove-plan", {"mac": ref})["plan"]
                self.assertEqual(sorted((one["account"], one["accepted"]) for one in plan["brought"]),
                                 sorted([(rows[lam]["id"], True), (rows[mu]["id"], False)]))
                rig.may_lose(mu)
                main.engine.action("link-remove", {"mac": ref, "plan_id": plan["plan_id"]})
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertIsNone(main.engine.store.find(provider, mu.identity))
                self.assertEqual((rig.where(lam)["on"], rig.where(work)["on"]), (["Main"], ["Main"]))
                rig.nothing_lost(mu)

    def removed_from_afar(self, *, alerts_off):
        """The Laptop turns the shared alerts off (a `settings` request, which a Linked Mac may send), or not, then
        removes Work from afar with the plan it was shown (§0A A5): what the Main Mac's alerts say a day later."""
        rig, main, laptop, work = self.two_macs()
        there = protocol.short_ref("mac", main.id)
        if alerts_off:
            self.assertEqual(from_afar(rig, laptop, lambda: laptop.engine.update_settings({"alerts_enabled": False})),
                             ({}, None))
            self.assertFalse(main.engine.prefs.get("alerts_enabled"))
        key = main.engine.store.find("claude_cli", work.identity)["id"]
        planned, error = from_afar(rig, laptop, lambda: laptop.engine.action("remove-plan", {"id": key, "mac": there}))
        self.assertIsNone(error)
        rig.may_lose(work)
        _answer, error = from_afar(rig, laptop, lambda: laptop.engine.action(
            "remove", {"id": key, "mac": there, "plan_id": planned["plan"]["plan_id"]}))
        self.assertIsNone(error)
        settle(rig)
        self.assertIsNone(main.engine.store.find("claude_cli", work.identity))
        rig.live(86400, step=3600)
        rig.nothing_lost(work)
        return [(one["window"], one["title"]) for one in main.engine.store.alerts(include_dismissed=True)
                if one["kind"] == "link"]

    def test_s28_a_removal_from_afar_is_told_at_the_main_mac(self):
        """§0A A18 point 4: "Laptop removed work", the alert `removed_afar` (and the history line, as before)."""
        self.assertEqual(self.removed_from_afar(alerts_off=False), [("removed_afar", "Laptop removed work")])

    def test_s28_a_removal_from_afar_is_told_with_the_alerts_off_p8_20(self):
        """P8-20 (the engine's alerts, of the second kind): the same once the Laptop has turned the shared alerts off.
        §0A A18 point 4 a: the Main Mac shows what another Mac did whatever `alerts_enabled` says, and never drops it.
        It failed until `c02a367`: `AlertEngine.afar` raised it, and `Engine._evaluate_alerts` stored what was raised
        only while `alerts_enabled` was on, so the alert was gone and the latches no longer kept it (in the probe the
        same befell `added` and `mac_quiet`)."""
        self.assertEqual(self.removed_from_afar(alerts_off=True), [("removed_afar", "Laptop removed work")])


class S26Tests(ScenarioTestCase):
    """S26 (N52, §0A A18 point 3 c): a Codex login found dead is replaced by any other, also when its access token ends
    later than the new one's, by a delivery and by T7; "took" only once the vault has the new one, and the dead one is
    not kept as `link-retired`. A session that renews the login just before it dies gives it the later end. Claude
    Code's delivery onto a dead row is N59's; Unlink's part (U4) is not built."""

    def ended_later(self, rig, mac, dead, new):
        """`dead`'s login on `mac` ends at the provider; `new` replaces it within the hour, though `dead`'s access token
        ends later; nothing is left put away, and nothing asks."""
        before = mac.account(dead, "codex")["expires_at"]
        ended(mac, dead)
        settle(rig)
        rig.live(3700, step=300)
        after = mac.account(dead, "codex")["expires_at"]
        self.assertGreater(before, after)
        self.assertEqual((rig.where(new)["on"], rig.where(new)["put away"], mac.asks()), (["Main"], [], set()))
        self.assertEqual(list(mac.paths.data_dir.glob("vault/link-retired-*" + VAULT_SUFFIX)), [])

    def test_s26_t7_brings_back_one_that_ends_sooner(self):
        """The owner signs in to Work again on the Main Mac while it is lent: put away there (the Laptop's works). A
        Codex session on the Laptop renews Work's login, and the Laptop gives it back: the Main Mac's row has it. Then
        it dies, and T7 brings the put-away one back."""
        rig, main, laptop, work = self.two_macs("codex")
        lend_and_take(rig, laptop, work)
        new = main.sign_in(WORK, provider="codex")
        settle(rig)
        rig.live(3600, step=300)
        session = laptop.session("codex")
        session.renew()
        session.end()
        laptop.use(laptop.add("codex", SOLO))
        settle(rig)
        give_back(rig, laptop, work)
        rig.live(SETTLE, step=60)
        self.assertEqual([one.partition(":")[0] for one in rig.where(new)["put away"]], ["Main"])
        self.ended_later(rig, main, work, new)

    def test_s26_a_delivery_that_ends_sooner(self):
        """The merge put the Laptop's own Work away. While the Laptop is cut off, a Codex session on the Main Mac renews
        Work's login, and then it dies there: T6 sends the Laptop's once they are linked again, and it is taken."""
        rig, main, laptop, theirs, mine = N58to60Tests.put_away(self, "codex")
        rig.live(3600, step=300)
        rig.partition(laptop, main)                     # else T5 sees the renewal and lets the put-away one go
        main.use(theirs)
        session = main.session("codex")
        session.renew()
        session.end()
        main.use(next(line for line in rig.authority.sign_ins if line.email == HOME))
        settle(rig)
        before = main.account(theirs, "codex")["expires_at"]
        ended(main, theirs)
        settle(rig)
        self.assertEqual(main.account(theirs, "codex")["credential_state"], "reauth_required")
        rig.partition(laptop, main, on=False)
        settle(rig)
        rig.live(3700, step=300)
        self.assertGreater(before, main.account(theirs, "codex")["expires_at"])
        self.assertEqual([(move["kind"], move["state"]) for move in main.tables().moves], [("deliver", "took")])
        self.assertEqual((rig.where(mine)["on"], main.asks()), (["Main"], set()))
        self.assertEqual(list(main.paths.data_dir.glob("vault/link-retired-*" + VAULT_SUFFIX)), [])


class S31Tests(ScenarioTestCase):
    """S31 (§6.11; §0A A23 point 1, A24 point 7): the Main Mac's database put back from before the Laptop was paired,
    while the Laptop holds Work: the ledger item names the Laptop and the database's `peers` doesn't."""

    def test_s31_the_database_from_before_the_pairing(self):
        """The start brings the peer back from the item, and the link row says the Laptop has Work; nothing asks. The
        owner's Add of Work on the Main Mac right after is a delivery to itself, decided by `there`: the Laptop has a
        working one, so the new sign-in is put away. Nothing is lost or held twice. (Played with the Add after the start;
        an Add whose window is open across the put-back is not.)"""
        for provider, add in itertools.product(APPS, (False, True)):
            with self.subTest(provider=provider, add=add):
                rig = self.rig()
                main, laptop = rig.mac("Main"), rig.mac("Laptop")
                main.add(provider, HOME, live=True)
                work = main.add(provider, WORK)
                saved = main.copy()
                rig.link(main, laptop)
                for mac in (main, laptop):
                    mac.tick()
                rig.run()
                lend_and_take(rig, laptop, work)
                put_back(main, saved, "database")
                self.assertEqual([peer.get("name") for peer in main.link.store.peers()], ["Laptop"])
                new = main.sign_in(WORK, provider=provider) if add else None
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual((rig.where(work)["on"], main.asks(), laptop.asks()), (["Laptop"], set(), set()))
                self.assertEqual([(row.get("holder"), row["status"]) for row in main.tables().linked],
                                 [(laptop.link.store.meta("mac"), "lent")])
                if add:
                    self.assertEqual([one.partition(":")[0] for one in rig.where(new)["put away"]], ["Main"])
                rig.nothing_lost(*([new] if add else []))


class S32Tests(ScenarioTestCase):
    """S32 (§6.3 R5, R7; §0A A18 point 3 c, A24 point 7): on the Main Mac a Codex sign-in that comes by a move while a
    stored one works is put away, the answer is "took", and the account in use is the stored one, never the one put
    away."""

    @staticmethod
    def in_use(rig, mac):
        found = rig.authority.found(mac.live_login("codex") or "")
        return found[0][0] if found else None

    def test_s32_a_delivery_held_while_the_owner_signs_in_again(self):
        """The Main Mac's own Work ends, and T6 sends the Laptop's put-away one; the relay holds it while the owner signs
        in to Work again on the Main Mac. When it comes, the new sign-in works: the delivery is put away and taken, and
        Use gives Codex the new one."""
        rig, main, laptop, theirs, mine = N58to60Tests.put_away(self, "codex")
        hook = laptop.at(do=lambda: rig.partition(laptop, main), when=lambda: laptop.move_state(mine) == "sent")
        ended(main, theirs)
        settle(rig)
        rig.live(3700, step=300)                        # T6 runs every hour at most
        self.assertTrue(hook.fired)
        new = main.sign_in(WORK, provider="codex")
        rig.partition(laptop, main, on=False)
        settle(rig)
        rig.live(SETTLE, step=60)
        self.assertEqual([(move["kind"], move["state"]) for move in main.tables().moves], [("deliver", "took")])
        self.assertEqual([one.partition(":")[0] for one in rig.where(mine)["put away"]], ["Main"])
        main.use(theirs)
        settle(rig)
        self.assertEqual((self.in_use(rig, main), rig.where(new)["on"]), (new, ["Main"]))
        rig.nothing_lost(mine, new)

    def test_s32_a_return_after_the_owner_signed_in_again(self):
        """The Laptop has Work; the owner signs in to Work again on the Main Mac, which puts the new sign-in away (the
        Laptop's works); then the Laptop gives Work back, and that one is taken. Use gives Codex the stored one; the new
        one stays put away for T7."""
        rig, main, laptop, work = self.two_macs("codex")
        lend_and_take(rig, laptop, work)
        laptop.use(laptop.add("codex", SOLO))           # Work stays here, out of use
        settle(rig)
        new = main.sign_in(WORK, provider="codex")
        settle(rig)
        self.assertEqual([one.partition(":")[0] for one in rig.where(new)["put away"]], ["Main"])
        give_back(rig, laptop, work)
        rig.live(SETTLE, step=60)
        main.use(work)
        settle(rig)
        self.assertEqual((self.in_use(rig, main), rig.where(work)["on"]), (work, ["Main"]))
        self.assertEqual([one.partition(":")[0] for one in rig.where(new)["put away"]], ["Main"])
        rig.nothing_lost(work, new)


class S20Tests(ScenarioTestCase):
    """S20 (§6.11; §0A A12, A13) with the real service, beside tests/test_link_copied.py: the parts that file doesn't
    play were probed (reports/P8-scenarios.md, S20); one of them lost a sign-in until `2ebe167`."""

    def test_s20_the_first_folder_back_after_a_join_p8_18_a46(self):
        """P8-18, fixed in `2ebe167` (§0A A46: the restore puts away what came with a copied Mac before its row goes
        out of use). The Air is a copy of the Laptop, which has Work from the Main Mac, and a session on the Air renewed
        Work before AccountDeck started there (N41): the copy has the only login of Work that works. AccountDeck starts
        on the Air and signs both apps out (F1 to F4); the Air joins the link, and what came with it is put away (J1 to
        J3). Then its folder of that first day is put back, and AccountDeck starts on it. The restore finds Work's row
        frozen with the mark, and the item says another Mac has it ("away"). Until `2ebe167` it deleted the row's record
        (`_put_rows_right`, `_out_of_use`, `_drop`) and put nothing away, so that login was lost."""
        rig, main, laptop, work = self.two_macs()
        lend_and_take(rig, laptop, work)
        air = rig.mac("Air", copy_of=laptop.copy(), start=False)
        self.assertEqual(air.session().renew(), "saved")
        air.start()
        air.tick()
        air.stop()
        first = air.copy()
        air.start()
        air.tick()
        rig.link(main, air)
        rig.live(120)
        self.assertEqual(laptop.session().renew(), "refused")    # the Laptop's login was used up by the copy's session
        air.stop()
        air.put_back(first, "data")
        air.start()
        settle(rig)
        rig.live(600, step=60)
        rig.nothing_lost()

    def test_s20_a_copy_of_the_main_mac_joins_borrows_and_gives_back(self):
        """§0A A49: a copy of the Main Mac, keychain and all, joins the Main Mac's link, borrows Work and gives it back.
        Its own rows of the Main Mac's accounts have the deck's ids. At each step its state meets the contract and shows
        those accounts as the Main Mac's, Work goes to it and back, and an hour later nothing is lost and nothing asks.
        Before `ced1dd5` Claude Code's state broke the contract (`autoswitch.next_up`) and Codex's said "here" for the
        Main Mac's accounts; no other test takes a copy of the Main Mac through a borrow and a give back."""
        from accountdeck import contract
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                air = rig.mac("Air", copy_of=main.copy())
                air.tick()
                rig.link(main, air)
                settle(rig)
                rig.live(120)

                def shown():
                    state = air.engine.snapshot()
                    self.assertEqual(contract.validate_state(state), [])
                    return {one["email"]: one["place"] for one in state["accounts"] if one["email"] in (HOME, WORK)}

                self.assertEqual((air.link.store.role(), shown()), ("linked", {HOME: "main", WORK: "main"}))
                lend_and_take(rig, air, work)
                self.assertEqual((rig.where(work)["on"], shown()), (["Air"], {HOME: "main", WORK: "here"}))
                give_back(rig, air, work)
                rig.live(SETTLE, step=60)
                self.assertEqual((rig.where(work)["on"], shown()), (["Main"], {HOME: "main", WORK: "main"}))
                rig.live(3600, step=300)
                self.assertEqual([mac.asks() for mac in rig.macs], [set(), set(), set()])
                rig.nothing_lost()


class S35Tests(ScenarioTestCase):
    """S35 (§6.5; §0A A28 point 1): N77's walk (REVIEW-ATTACK-2.md)."""

    def test_s35_an_add_decided_anew_leaves_no_copy_for_t7(self):
        """The Laptop has Work and is there, and the owner adds Work on the Main Mac: the Add is put away, and
        AccountDeck crashes right before it deletes the Add's `link-out`. At the start that follows, the Main Mac's
        database is put back from before the Add, so the Add goes on (§0A A23 point 1, A26 point 1); the Laptop stays
        silent, and the Add is taken. Right then a deletion fails once (a full disk), and the Air borrows Work before
        another pass comes. The Air is lost and the owner removes it; the owner signs in to Work again on the Main Mac,
        and the provider ends that sign-in: T7. Nothing the Air still uses comes back here, and no used-up login: the
        Add deleted its own put-away copy once its sign-in was saved (§0A A28 point 1), and the deletion that failed
        was that one, so the take came again a pass later. Once the Laptop and the Air are back, nothing asks.

        Why it is here: if the Main Mac's own Add kept that copy (`Moves._saved_add` from `_sign_in_again`), T7 would
        bring it back here, usable on two Macs (Codex) or used up (Claude Code), and no other test notices: there the
        next pass deletes the copy anyway, as the row has it (T7's last sentence), before any lend can come."""
        def full_disk():
            raise OSError(errno.ENOSPC, "No space left on device")
        for provider in APPS:
            with self.subTest(provider=provider):
                rig = self.rig()
                main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
                main.add(provider, HOME, live=True)
                work = main.add(provider, WORK)
                rig.link(main, laptop, air)
                settle(rig)
                lend_and_take(rig, laptop, work)
                main.stop()
                before = main.copy()
                main.start()
                with main.crash(before="vault:link-out-* deleted"):
                    main.sign_in(WORK, provider=provider)
                    settle(rig)
                again = rig.authority.sign_ins[-1]
                self.assertEqual((rig.where(work)["on"], [place.partition(":")[0] for place in rig.where(again)[
                    "put away"]]), (["Laptop"], ["Main"]))
                laptop.stop()
                main.put_back(before, "database")
                main.start()
                settle(rig)
                add = main.tables().moves[-1]["id"]
                self.assertEqual(main.link.store.move(add)["state"], "freezing")
                failing = main.at(before="vault:link-retired-* deleted", do=full_disk)
                for _ in range(int((protocol.OFFLINE_AFTER + 300) // PACE)):
                    rig.live(PACE, step=PACE)
                    if main.link.store.move(add)["state"] != "freezing":
                        break
                self.assertTrue(failing.fired)
                self.assertEqual((main.link.store.move(add)["state"], rig.where(again)["on"],
                                  rig.where(again)["put away"]), ("aborted", ["Main"], []))
                rig.lend(again, air)
                settle(rig)
                self.assertEqual(rig.where(again)["on"], ["Air"])
                air.stop()
                mac = protocol.short_ref("mac", air.id)
                plan = main.engine.action("link-remove-plan", {"mac": mac})["plan"]
                main.engine.action("link-remove", {"mac": mac, "plan_id": plan["plan_id"]})
                settle(rig)
                rig.live(protocol.OFFLINE_AFTER + 60, step=300)
                last = main.sign_in(WORK, provider=provider)
                settle(rig)
                self.assertEqual(rig.where(last)["on"], ["Main"])
                ended(main, last)
                settle(rig)
                rig.live(600, step=60)
                self.assertEqual((rig.where(again)["on"], rig.where(again)["put away"]), (["Air"], []))
                self.assertIn((provider, work.identity), main.asks())
                laptop.start()
                air.start()
                settle(rig)
                rig.live(protocol.OFFLINE_AFTER + 60, step=300)
                self.assertEqual((rig.where(work)["on"], rig.where(again)["on"]), (["Laptop"], ["Air"]))
                self.assertEqual([mac.asks() for mac in rig.macs], [set(), set(), set()])
                rig.nothing_lost()


class S36Tests(ScenarioTestCase):
    """S36 (the code review's F2; §5.3, §6.3, §6.4; §0A A27 point 1, A28 point 5)."""

    @staticmethod
    def remove(mac, who):
        """The owner's Remove of the account on `mac`: the plan, then yes."""
        row = mac.account(who, who.provider)
        plan = mac.engine.action("remove-plan", {"id": row["id"]})["plan"]
        return mac.engine.action("remove", {"id": row["id"], "plan_id": plan["plan_id"]})

    def test_s36_remove_is_refused_on_a_linked_mac(self):
        """A Linked Mac refuses Remove for an account it holds from the Main Mac, and for one whose return is on its way
        there (an open move): such a removal is the Main Mac's to plan and confirm. Work ends on one Mac."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                lend_and_take(rig, laptop, work)
                with self.assertRaises(DeckError):
                    self.remove(laptop, work)
                laptop.use(laptop.add(provider, SOLO))
                settle(rig)
                rig.partition(laptop, main)
                ask(laptop, "link-give-back", {"account": laptop.account(work, provider)["id"]})
                settle(rig)
                self.assertEqual(laptop.move_state(work), "sent")
                with self.assertRaises(DeckError):
                    self.remove(laptop, work)
                rig.partition(laptop, main, on=False)
                settle(rig)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()


class S37Tests(ScenarioTestCase):
    """S37 (§0A A26 point 2, A28 point 6, A29 point 1). Its first half, a Codex sign-in of another account that T6
    offers every hour and that tells `wrong_account` once, is `S27Tests.test_s27_delivered`; U4 is not built."""

    def test_s37_a_refused_look_at_a_linked_mac_s_own_auth_json(self):
        """The Laptop holds Codex's Work and Codex there is on it when the provider ends the sign-in. AccountDeck doesn't
        renew a login Codex may be using, so only a look is asked, and it is refused while the access token has more
        than an hour left: `refused`, never dead. The holdings say `refused`, the Main Mac says `refused` and not `dead`
        and names the Laptop as before, no move starts by itself, nothing asks, for two hours. Once Codex there is on
        another account, AccountDeck renews Work's login, which is refused: now it is dead, and Work asks."""
        rig, main, laptop, work = self.two_macs("codex")
        lend_and_take(rig, laptop, work)
        ref = protocol.account_ref("codex", work.identity)
        work.ended = "the provider ended it"
        rig.live(2 * 3600, step=120)
        said = [one.get("health") for one in main.link.said.get(laptop.link.store.meta("mac"), []) if one["identity"] == work.identity]
        self.assertEqual((main.link.refused(ref), main.link.dead(ref), said), (True, False, ["refused"]))
        self.assertEqual([(move["kind"], move["state"]) for move in laptop.tables().moves], [("lend", "took")])
        self.assertEqual([(row.get("holder"), row["status"]) for row in main.tables().linked
                          if row["identity"] == work.identity], [(laptop.link.store.meta("mac"), "lent")])
        self.assertEqual((main.asks(), laptop.asks()), (set(), set()))
        laptop.use(laptop.add("codex", SOLO))
        settle(rig)
        rig.live(3600, step=300)
        self.assertEqual(laptop.account(work, "codex")["credential_state"], "reauth_required")
        self.assertIn(("codex", work.identity), main.asks())


class S39Tests(ScenarioTestCase):
    """S39 (§0A A53): a Codex account is signed in again on the Mac that has it, while Codex there is on the login that the
    provider ended. Codex reads its login only when it starts, so the new one waits in the account's row, and what Codex
    still has is nobody's any more. Before, the dead login was saved over the new one with the next move."""

    def again(self, on="Laptop", *, short=False):
        """(rig, the Mac, its Codex session, Work's ended sign-in, the new one). `short`: the new one's access token ends
        sooner than the one Codex has."""
        rig, main, laptop, work = self.two_macs("codex")
        mac = rig[on]
        if mac is main:
            main.use(work)
        else:
            borrow(laptop, work)
        settle(rig)
        session = mac.session("codex")
        work.ended = "the provider ended it"
        rig.live(900, step=60)                          # a look is refused
        if short:
            rig.authority.access["codex"] = 86400
        return rig, mac, session, work, mac.sign_in(WORK, provider="codex")

    @staticmethod
    def codex_has(mac):
        return [one for one, _login in mac.rig.authority.found(mac.live_login("codex"))]

    @staticmethod
    def told(mac):
        return [one["message"] for one in mac.engine.notices if one["message"].startswith("Quit Codex")]

    def test_s39_codex_gets_it_once_it_was_closed(self):
        """On either Mac, also after 12 days with Codex open: meanwhile a notice says what to do, and the new one is
        renewed as any saved one. One switch, as soon as no Codex runs."""
        for on, short, days in (("Main", False, 0), ("Main", True, 0), ("Laptop", False, 12), ("Laptop", True, 0)):
            with self.subTest(on=on, short=short, days=days):
                rig, mac, session, work, new = self.again(on, short=short)
                rig.live(60)
                self.assertEqual((self.codex_has(mac), len(self.told(mac))), ([work], 1))
                if days:
                    rig.live(days * 86400, step=7200)
                    self.assertEqual((self.codex_has(mac), len(self.told(mac))), ([work], 1))
                session.end()
                rig.live(30)
                self.assertEqual((self.codex_has(mac), self.told(mac)), ([new], []))
                rig.nothing_lost()

    def test_s39_the_new_one_ends_too(self):
        """Codex is still open on the first login when the new sign-in ends as well (REVIEW-SIGNED-IN-AGAIN F2, F3). The
        account asks for a sign-in, and nothing else happens: no notice promises Codex the new one, no switch is tried
        at each pass once Codex is closed, and the login that was put away is saved nowhere again: T7 doesn't bring it
        back on the Main Mac, where the account has a link row, and T6 doesn't send it from the Laptop. The next
        sign-in is kept on the Main Mac, as any is: Codex there has it at once, as no Codex runs, and the Laptop, whose
        borrowed one had ended, has the account no longer."""
        for on in ("Main", "Laptop"):
            with self.subTest(on=on):
                rig, main, laptop, work = self.two_macs("codex")
                borrow(laptop, work)
                settle(rig)
                mac = rig[on]
                if mac is main:
                    rig.live(IDLE)                      # lent once and back: the Main Mac has a link row of it
                    settle(rig)
                    main.use(work)
                    settle(rig)
                session = mac.session("codex")
                work.ended = "the provider ended it"
                rig.live(900, step=60)
                new = mac.sign_in(WORK, provider="codex")
                rig.live(60)
                new.ended = "the provider ended it too"
                rig.excused.add(work)                   # it stays in Codex, where it works for nobody
                moves = mac.link.moves
                sent = [move["id"] for move in mac.tables().moves if move["kind"] == "deliver"]
                with mock.patch.object(moves, "_go_in", wraps=moves._go_in) as tried:
                    rig.live(1800, step=10)
                    self.assertEqual((self.told(mac), mac.asks()), ([], {work.account}))
                    session.end()
                    rig.live(1800, step=10)
                self.assertEqual((tried.call_count, self.codex_has(mac), mac.asks()), (0, [work], {work.account}))
                self.assertEqual([move["id"] for move in mac.tables().moves if move["kind"] == "deliver"], sent)
                third = mac.sign_in(WORK, provider="codex")
                rig.live(120, step=10)
                settle(rig)
                self.assertEqual((self.codex_has(mac), self.told(mac), rig.where(third)["on"]),
                                 ([third] if mac is main else [], [], ["Main"]))
                rig.nothing_lost()

    def test_s39_no_notice_once_the_account_is_to_go_back(self):
        """Two-Macs re-check R3: Give Back When It Ends, or the Main Mac asks for it back, while Codex is still open.
        The account then goes back when Codex is closed, so "Quit Codex once… gets the new one" no longer stands; the
        new sign-in goes with the account."""
        def given_back(main, laptop, ids):
            ask(laptop, "link-give-back", {"account": ids["Laptop"], "anyway": True})

        def asked_back(main, laptop, ids):
            main.engine.action("link-recall", {"account": ids["Main"], "on": True})
        for way in (given_back, asked_back):
            with self.subTest(way=way.__name__):
                rig, laptop, session, work, new = self.again()
                rig.live(60)
                self.assertEqual(len(self.told(laptop)), 1)
                way(rig["Main"], laptop, {mac.name: mac.account(WORK, "codex")["id"] for mac in rig.macs})
                settle(rig)
                rig.live(60, step=10)
                self.assertEqual((self.told(laptop), self.codex_has(laptop)), ([], [work]))
                session.end()
                settle(rig)
                rig.live(600, step=60)
                self.assertEqual((rig.where(new)["on"], self.told(laptop)), (["Main"], []))
                rig.nothing_lost()

    def test_s39_the_new_one_goes_where_the_account_goes(self):
        """Borrowed by the Laptop, with Codex closed right after: given back, asked back and Unlink each take the new one
        to the Main Mac, at once or once Codex has it."""
        def given_back(rig, main, laptop, ids):
            ask(laptop, "link-give-back", {"account": ids["Laptop"], "anyway": True})

        def asked_back(rig, main, laptop, ids):
            main.engine.action("link-recall", {"account": ids["Main"], "on": True})

        def unlinked(rig, main, laptop, ids):
            laptop.engine.action("link-unlink", {})
        for way in (given_back, asked_back, unlinked):
            for wait in (0, 60):
                with self.subTest(way=way.__name__, wait=wait):
                    rig, laptop, session, work, new = self.again()
                    session.end()
                    rig.live(wait)
                    way(rig, rig["Main"], laptop, {mac.name: mac.account(WORK, "codex")["id"] for mac in rig.macs})
                    settle(rig)
                    rig.live(600, step=60)
                    self.assertEqual(rig.where(new)["on"], ["Main"])
                    rig.nothing_lost()

    def test_s39_delivered_where_codex_had_renewed_its_login(self):
        """The Main Mac's Codex renewed Work's login itself since it was saved, so the row's is an older one, and then the
        provider ends it. The sign-in made on the Laptop takes its place there, and Codex gets it once it was closed."""
        rig, main, laptop, work = self.two_macs("codex")
        main.use(work)
        settle(rig)
        session = main.session("codex")
        rig.live(8.5 * 86400, step=7200)
        self.assertEqual(session.renew(), "saved")
        work.ended = "the provider ended it"
        rig.live(1200, step=60)
        new = laptop.sign_in(WORK, provider="codex")
        settle(rig)
        session.end()
        rig.live(300, step=60)
        self.assertEqual((rig.where(new)["on"], self.codex_has(main)), (["Main"], [new]))
        rig.nothing_lost()

    def test_s39_a_crash_at_each_step(self):
        """AccountDeck ends after any step of the sign-in, and of Codex getting it: the new one is there, or the owner
        hadn't signed in yet."""
        def make():
            rig, main, laptop, work = self.two_macs("codex")
            main.use(work)
            settle(rig)
            work.ended = "the provider ended it"
            rig.live(900, step=60)
            return rig

        def act(rig):
            rig["Main"].sign_in(WORK, provider="codex")
            rig.live(120)

        def then(rig, last):
            main = rig["Main"]
            if main.engine.recovery:                    # a switch that was cut short: Recover, as the page asks
                main.confirm("recover", provider="codex")
            rig.live(600, step=60)
            made = [one for one in rig.authority.sign_ins if one.email == WORK]
            if len(made) == 2:
                self.assertEqual((rig.where(made[-1])["on"], self.codex_has(main)), (["Main"], made[-1:]))
                rig.nothing_lost()
        self.assertGreater(crash_everywhere(make, act, then, on="Main", meanwhile=(False,)), 20)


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
    """Finding P8-7 (the moves', §0A A35 point 3; nothing lost, the app stalled), fixed in `5fc7c98`. A Codex switch
    that waits for Codex's sessions to close (the owner chose Wait) holds the lock of every Codex account all that time
    (`switch_codex.py`). Each pass of the link that would give one of them back (`_returns` → `_give_back` →
    `_account`) waited for that lock `lock_wait` (30 s; 2 s in the rig) before it gave up, on the engine's tick: the
    whole tick, with the readings, the alerts and the notes, stalled that long, at every tick, for each such account,
    as long as the switch waited. Since `5fc7c98` nothing of the moves waits for a lock that a pending switch holds. It
    is also what made a walk with such a switch slow (S19, walk 15)."""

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
END_WALKS = os.environ.get("ACCOUNTDECK_RIG_END_WALKS") or WALKS          # the same for `EndingWalk`
RELINK_WALKS = os.environ.get("ACCOUNTDECK_RIG_RELINK_WALKS") or WALKS    # and for `RelinkingWalk`
FAILING_WALKS = {                                     # each with the shortest run that fails, an expected failure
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


ENDED = "once the link ended: "


class EndingWalk(Walk):
    """A walk of S19 that ends its link once the walk's own end has held: with an even seed each Linked Mac unlinks
    (§6.8 U1 to U6), with an odd one the Main Mac removes each (§6.9 M1 to M4), and then the Main Mac stops linking (X1
    to X4). The rig's check runs on. At the end every Mac is on its own, and each account that still has a login that
    works is usable on some Mac. A Mac on its own may then ask for one whose working sign-in is on another Mac and not
    on it: the Main Mac for what a removed Mac held (§6.9, "Sign in again. … was removed while it had this account"),
    a Mac whose own put-away sign-in U4 brought back dead. It may not ask for one it can use itself. A sign-in that
    works and lies put away on a Mac that no longer has a link passes as the limit of §0A A40 point 3 (`Rig.limits`,
    told with ACCOUNTDECK_RIG_TELL); one on a Mac in a link fails."""

    def end(self):
        super().end()
        try:
            self.end_link()
        except AssertionError as error:
            raise AssertionError(ENDED + str(error)) from error

    def shrink(self, failed):
        """As a walk's, but only runs that fail where `failed` did count: before the end of the link, in it, or (for a
        `RelinkingWalk`) once the Macs are linked again."""
        self.same = self.stage(failed[1])
        try:
            return super().shrink(failed)
        finally:
            self.same = None

    @staticmethod
    def stage(error):
        return next((stage for stage in (ENDED + AGAIN, ENDED) if str(error).startswith(stage)), "")

    def play(self, only=None):
        failed = super().play(only)
        if failed is not None and getattr(self, "same", None) is not None and self.stage(failed[1]) != self.same:
            return None
        return failed

    def told(self, keep, failed):
        return super().told(keep, failed).replace("ACCOUNTDECK_RIG_WALK=", "ACCOUNTDECK_RIG_END_WALK=")

    def end_link(self):
        rig, main = self.rig, self.macs[0]
        for mac in self.macs[1:]:
            if self.seed % 2:
                ref = protocol.short_ref("mac", mac.id)
                plan = main.engine.action("link-remove-plan", {"mac": ref})["plan"]
                main.engine.action("link-remove", {"mac": ref, "plan_id": plan["plan_id"]})
            else:
                mac.engine.action("link-unlink", {})
            settle(rig)
            rig.live(SETTLE, step=60)
        plan = main.engine.action("link-stop-plan", {})["plan"]
        main.engine.action("link-stop", {"plan_id": plan["plan_id"]})
        settle(rig)
        rig.live(SETTLE + IDLE, step=300)
        settle(rig)
        rig.check()
        roles = [(mac.name, mac.link.store.role()) for mac in self.macs]
        if any(role != "standalone" for _name, role in roles):
            raise AssertionError(f"not every Mac is on its own once the link ended: {roles} (seed {self.seed})")
        working = {line.account for line in rig._kept}
        on = {}
        for line in rig.authority.sign_ins:
            on.setdefault(line.account, set()).update(rig.where(line)["on"])
        elsewhere = {account for mac in self.macs for account in mac.asks()
                     if on.get(account) and mac.name not in on[account]}
        rig.nothing_lost(*(line for line in rig.authority.sign_ins
                           if line.account not in working or line.account in elsewhere), left_alone=True)


AGAIN = "linked again: "


class RelinkingWalk(EndingWalk):
    """An ending walk whose Macs are linked again once their link has ended and the check has held there: the same
    Main Mac, with the owner confirming each new Mac's plan as `Rig.link` does. After an hour and a half, as at a walk's
    end, each account that still has a login that works must be usable on some Mac, and no Mac may ask for a new
    sign-in of it. This is the step that shows P8-14 and the rest of §0A A40 point 1: a row that the end of a link gave
    back saying it works, with no sign-in behind it, makes the next link's plan put the only working copy away. And
    what §0A A40 point 3 left alone is judged again (T5, T6)."""

    def end_link(self):
        super().end_link()
        try:
            self.link_again()
        except AssertionError as error:
            raise AssertionError(AGAIN + str(error)) from error

    def link_again(self):
        rig = self.rig
        rig.link(*self.macs)
        settle(rig)
        rig.live(SETTLE + IDLE + 3600, step=300)
        settle(rig)
        rig.check()
        working = {line.account for line in rig._kept}
        rig.nothing_lost(*(line for line in rig.authority.sign_ins if line.account not in working))

    def told(self, keep, failed):
        return super().told(keep, failed).replace("ACCOUNTDECK_RIG_END_WALK=", "ACCOUNTDECK_RIG_RELINK_WALK=")


class S19Tests(ScenarioTestCase):
    """S19: seeded walks of 100 steps. By default the seeds in DEFAULT_WALKS; ACCOUNTDECK_RIG_WALKS=50 plays the seeds 0
    to 49 as well (or "20-29": those), and so do the walks that end their link and those that link again, unless
    ACCOUNTDECK_RIG_END_WALKS or ACCOUNTDECK_RIG_RELINK_WALKS names other seeds for its kind. A seed that fails in the
    full run goes into the default set: its shortest failing run, as an expected failure with its finding's number
    (FAILING_WALKS), which the full run then passes over. A walk that fails is told with its seed and its shortest
    failing run; ACCOUNTDECK_RIG_WALK=seed:i,j,... plays just those steps of that walk again, in place of the default
    walks."""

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

    def test_s19_walk_17_p8_9(self):
        """Walk 17's shortest run that failed (Codex, two Macs): P8-9 (the moves', §0A A35 point 1), fixed in
        `c0eca5d`. The Laptop gives Team back while it can't reach the Main Mac; its database is damaged and comes back
        from its backup; the whole Main Mac is put back from before Team was lent. The Main Mac declines the return
        `unreadable` (its one-time key went with the put-back), and the Laptop takes Team back (`returned`): until
        `c0eca5d` the Main Mac's copy from the put-back was usable as well. Now, before a return is declined, the Main
        Mac's own sign-in that the return met goes out of use."""
        steps = (8, 9, 31, 33, 34, 48, 57, 59, 62, 63, 65, 69, 70, 71, 75, 76, 77, 81, 82, 83, 90, 91, 92)
        walk = Walk(self, 17)
        failed = walk.play(set(steps))
        if failed is not None:
            raise AssertionError(walk.told(list(steps), failed)) from failed[1]

    def test_s19_walk_18_p8_10(self):
        """Walk 18's shortest run that failed (Claude Code): P8-10 (the moves', §0A A35 point 2), fixed in `7d9580f`. The
        Laptop holds Work; the person signs in to Work by hand on the Main Mac (§7.4: left in Claude Code, not saved);
        the provider ends that new sign-in; Work comes back from the Laptop into the row. Until `7d9580f` the Main Mac
        asked for a new sign-in of Work all the same: the row was `reauth_required` from the dead login in Claude Code,
        while the sign-in that came back worked. Now a sign-in that comes from another Mac goes in as one that Claude
        Code here has not held, and replaces only a refused login."""
        steps = (1, 7, 36, 69)
        walk = Walk(self, 18)
        failed = walk.play(set(steps))
        if failed is not None:
            raise AssertionError(walk.told(list(steps), failed)) from failed[1]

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

    def test_s19_walk_7_three_steps_p8_15(self):
        """Three steps of walk 7 that the shrink of its ending walk came on (Codex, three Macs): the Main Mac's Codex is
        on Work, and the provider ends Work's sign-in; then the Air signs in to Work by hand. Finding P8-15
        (`P8FifteenTests` plays it on two Macs): the Air's plan sees the Main Mac's sign-in `refused`, which is no
        working copy (§0A A29 point 1), and gives its own to the Main Mac (rule 2). Until `f3da244` (§0A A39) it was put
        away there, as the stored one counted as one that works (§0A A18 point 3 c), and Work's only working sign-in lay
        put away while Codex was on Work. From then until `7da1e3a` the one that came took the row and the stored one
        was put away, and the walk stopped at the rig's look for ghosts: Codex on the Main Mac kept the stored one's
        login, put away by then (§6.1 rule 3). Since `7da1e3a` (§0A A39 point 4 as changed) Codex there gets the one
        that came."""
        walk = Walk(self, 7)
        failed = walk.play({2, 67, 92})
        if failed is not None:
            raise AssertionError(walk.told([2, 67, 92], failed)) from failed[1]

    def test_s19_walk_11_a42(self):
        """Walk 11's shortest run of §0A A42's kind (Codex, three Macs), the three-Mac test of A42 point 1 (P8-16): a
        copy of the Main Mac is made; the Laptop borrows Work; the provider ends that sign-in; the person signs in to
        Work by hand on the Air; the Main Mac's database is put back from the copy. Its moves have no lend of Work then,
        while its link row still says that Work is lent to the Laptop: no give on record explains that holder. It
        failed from `1707339` until `94b317f`: the Air's deck said that holder was fine (`refused` false, health ok),
        and the merge's later turn there put the Air's own sign-in away, while the Laptop's had ended: "work's Codex
        sign-in 4 works, and no Mac can use it". Now the deck says `refused` for a holder whose word doesn't count
        (`LinkService.speaker`), and the Air gives its sign-in to the Main Mac."""
        walk = Walk(self, 11)
        failed = walk.play({12, 59, 61, 89, 94})
        if failed is not None:
            raise AssertionError(walk.told([12, 59, 61, 89, 94], failed)) from failed[1]

    @unittest.expectedFailure
    def test_s19_walk_47_p8_8(self):
        """Walk 47's shortest failing run (Codex, three Macs): P8-8, which `P8EightTests` plays on two Macs. Accepted as
        a limit of 2.4 (§0A A35 point 4): not open work."""
        self.failing(47)

    @unittest.skipUnless(WALKS, f"the full S19 runs with ACCOUNTDECK_RIG_WALKS=50 (here only seeds {DEFAULT_WALKS}, and "
                                f"the shortest failing runs of {sorted(FAILING_WALKS)})")
    def test_s19_fifty_seeded_runs_of_a_hundred_steps(self):
        self.walks([seed for seed in walk_seeds(WALKS) if seed not in DEFAULT_WALKS and seed not in FAILING_WALKS])

    @unittest.skipUnless(DEFAULT_WALKS, "no default walks")
    def test_s19_the_default_walks_end_their_link(self):
        """The default walks once more, each ending its link at the end (`EndingWalk`); ACCOUNTDECK_RIG_END_WALKS=50,
        or ACCOUNTDECK_RIG_WALKS=50 where that isn't set, plays the seeds 0 to 49 so (or "20-29": those), but for the
        shortest failing runs' seeds, and ACCOUNTDECK_RIG_END_WALK=seed:i,j,... plays just those steps of that walk
        again."""
        only = os.environ.get("ACCOUNTDECK_RIG_END_WALK")
        if only:
            seed, _, steps = only.partition(":")
            keep = sorted({int(i) for i in steps.split(",")}) if steps else None
            walk = EndingWalk(self, int(seed))
            failed = walk.play(None if keep is None else set(keep))
            if failed is not None:
                raise AssertionError(walk.told(keep or [], failed)) from failed[1]
            return
        self.walks([seed for seed in (walk_seeds(END_WALKS) if END_WALKS else DEFAULT_WALKS)
                    if seed not in FAILING_WALKS], kind=EndingWalk)

    @unittest.skipUnless(DEFAULT_WALKS, "no default walks")
    def test_s19_the_default_walks_link_again_after_their_end(self):
        """The default walks once more, each linking its Macs again once its link has ended (`RelinkingWalk`);
        ACCOUNTDECK_RIG_RELINK_WALKS=50, or ACCOUNTDECK_RIG_WALKS=50 where that isn't set, plays the seeds 0 to 49 so
        (or "20-29": those), but for the shortest failing runs' seeds, and ACCOUNTDECK_RIG_RELINK_WALK=seed:i,j,...
        plays just those steps of that walk again."""
        only = os.environ.get("ACCOUNTDECK_RIG_RELINK_WALK")
        if only:
            seed, _, steps = only.partition(":")
            keep = sorted({int(i) for i in steps.split(",")}) if steps else None
            walk = RelinkingWalk(self, int(seed))
            failed = walk.play(None if keep is None else set(keep))
            if failed is not None:
                raise AssertionError(walk.told(keep or [], failed)) from failed[1]
            return
        self.walks([seed for seed in (walk_seeds(RELINK_WALKS) if RELINK_WALKS else DEFAULT_WALKS)
                    if seed not in FAILING_WALKS], kind=RelinkingWalk)

    def walks(self, seeds, kind=None):
        told, tell = [], os.environ.get("ACCOUNTDECK_RIG_TELL")
        for seed in seeds:
            walk, began = (kind or Walk)(self, seed), time.monotonic()
            failed = walk.play()
            if tell:
                print(f"\nS19 walk {seed}: {'fails' if failed else 'passes'} in {time.monotonic() - began:.1f} s",
                      flush=True)
                for limit in getattr(getattr(walk, "rig", None), "limits", ()):
                    print(f"  a limit: {limit}", flush=True)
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


def session_of(mac, provider):
    """A session of that app on `mac`, which keeps it from giving its account back."""
    return mac.session("codex" if provider == "codex" else "terminal")


def unlink(rig, mac):
    """Unlink on `mac`, as its owner clicks it there, and time for U2 to U6 (§6.8) and the Main Mac's five steps."""
    mac.engine.action("link-unlink", {})
    settle(rig)
    rig.live(SETTLE, step=60)


def statuses(mac):
    return [row["status"] for row in mac.tables().linked]


class S5Tests(ScenarioTestCase):
    """S5, Unlink (§6.8 U1 to U6) with the real moves: Work idle on the Laptop and in a session's use, the Main Mac asleep,
    and a lend on its way that the Laptop never hears of (§0A A10). Each ends with the Laptop on its own, Work on one
    Mac, and nothing lost."""

    def test_s5_unlink_with_an_account_idle_and_in_use(self):
        """Idle, Work goes back to the Main Mac (U2). In a session's use, the Laptop keeps it, its last word names it
        `kept`, and the Main Mac's row says so (step 4 of the goodbye); nobody asks for a sign-in."""
        for provider in APPS:
            for busy in (False, True):
                with self.subTest(provider=provider, busy=busy):
                    rig, main, laptop, work = self.two_macs(provider)
                    lend_and_take(rig, laptop, work)
                    session = session_of(laptop, provider) if busy else None
                    unlink(rig, laptop)
                    self.assertEqual(laptop.link.store.role(), "standalone")
                    self.assertEqual(laptop.tables().meta["left"]["why"], "unlinked")
                    self.assertEqual(main.link.store.peers(), [])
                    self.assertEqual(rig.where(work)["on"], ["Laptop" if busy else "Main"])
                    if busy:
                        self.assertEqual(statuses(main), ["kept"])
                        session.end()
                        rig.live(SETTLE, step=60)
                    self.assertFalse(main.asks() or laptop.asks())
                    rig.nothing_lost()

    def test_s5_unlink_while_the_main_mac_is_asleep(self):
        """U2 gives back only while the Main Mac was heard within REACHABLE_WITHIN. Asleep, it wasn't: the Laptop keeps
        Work and leaves at once. The Main Mac hears its last word when it wakes, three hours later: `kept`."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                lend_and_take(rig, laptop, work)
                main.sleep()
                laptop.engine.action("link-unlink", {})
                rig.live(3 * 3600, step=600)
                self.assertEqual(laptop.link.store.role(), "standalone")
                self.assertEqual(statuses(main), ["lent"])
                main.wake()
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                self.assertEqual(statuses(main), ["kept"])
                self.assertEqual(main.link.store.peers(), [])
                self.assertFalse(main.asks() or laptop.asks())
                rig.nothing_lost()

    def test_s5_a_lend_on_its_way_that_this_mac_never_hears_of(self):
        """§0A A10: the two Macs are cut off as soon as the Main Mac's lend is `sent`, and the Laptop unlinks and leaves
        meanwhile. Its last word names nothing; once it comes through, the lend counts as declined, `not_linked`, and
        Work is usable on the Main Mac again."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                main.at(do=lambda: rig.partition(main, laptop), when=lambda: main.move_state(work) == "sent")
                borrow(laptop, work)
                settle(rig)
                laptop.engine.action("link-unlink", {})
                settle(rig)
                self.assertEqual(laptop.link.store.role(), "standalone")
                self.assertEqual(main.move_state(work), "sent")
                rig.partition(main, laptop, on=False)
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual([(move["state"], move["reason"]) for move in main.tables().moves],
                                 [("returned", "not_linked")])
                self.assertEqual(rig.where(work)["on"], ["Main"])
                self.assertEqual(main.link.store.peers(), [])
                rig.nothing_lost()

    def test_s5_unlink_anyway_after_a_delivery_whose_answer_was_lost(self):
        """§0A A16: the Main Mac's own Work dies, T6 sends the Laptop's put-away sign-in, and the Main Mac takes it and
        uses it; its "took" doesn't arrive (the Macs are cut apart, as in N60). Unlink on the Laptop waits for it, and
        after UNLINK_WAIT the owner chooses Unlink Anyway: the delivery is forgotten, and for Codex it takes the
        put-away sign-in along, as the Main Mac may have that very one. Once the cut is lifted the sign-in is on the
        Main Mac alone, the Laptop on its own, and nothing asks. Only Forget This Move had a Codex delivery forgotten
        (test_link_moves' `test_a_delivery_of_a_put_away_codex_sign_in_takes_it_along`): one that Unlink Anyway left
        behind would come back at U4, on a second Mac."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = N58to60Tests.put_away(self, provider)
                hook = main.at(do=lambda: rig.partition(main, laptop),
                               when=lambda: any(move["kind"] == "deliver" and move["state"] == "took"
                                                for move in main.tables().moves))
                ended(main, theirs)
                settle(rig)
                rig.live(3700, step=300)
                self.assertTrue(hook.fired)
                self.assertEqual(rig.where(mine)["on"], ["Main"])
                laptop.engine.action("link-unlink", {})
                settle(rig)
                rig.live(protocol.UNLINK_WAIT + 60, step=600)
                self.assertEqual(laptop.link.store.meta("status"), "unlinking")
                laptop.engine.action("link-unlink", {"anyway": True})
                settle(rig)
                self.assertEqual([(move["kind"], move["state"]) for move in laptop.tables().moves],
                                 [("retire", "retired"), ("deliver", "forgotten")])
                rig.partition(main, laptop, on=False)
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual((laptop.link.store.role(), rig.where(mine)["on"], rig.where(mine)["put away"]),
                                 ("standalone", ["Main"], []))
                self.assertFalse(main.asks() or laptop.asks())
                rig.nothing_lost(theirs)


class S6Tests(ScenarioTestCase):
    """S6, Remove This Mac (§6.9 M1 to M4) of a Mac that holds an account, awake and asleep for a week."""

    def test_s6_remove_this_mac_while_it_holds_an_account(self):
        """The plan names Work in `holds`. Then the Main Mac asks for a new sign-in of it in §6.9's words, and the
        Laptop, when it hears it (at once, or when it wakes a week later), leaves the link and keeps Work: "What it held
        stays here." Work's login works there, so the Main Mac's ask is what the owner chose (`nothing_lost(work)`)."""
        for provider in APPS:
            for asleep in (False, True):
                with self.subTest(provider=provider, asleep=asleep):
                    rig, main, laptop, work = self.two_macs(provider)
                    lend_and_take(rig, laptop, work)
                    if asleep:
                        laptop.sleep()
                    mac = protocol.short_ref("mac", laptop.id)
                    plan = main.engine.action("link-remove-plan", {"mac": mac})["plan"]
                    self.assertEqual([(one["label"], one["provider"]) for one in plan["holds"]], [("work", provider)])
                    main.engine.action("link-remove", {"mac": mac, "plan_id": plan["plan_id"]})
                    settle(rig)
                    self.assertEqual(statuses(main), ["signin"])
                    if asleep:
                        self.assertEqual(laptop.link.store.role(), "linked")
                        rig.live(7 * 86400, step=6 * 3600)
                        laptop.wake()
                    settle(rig)
                    rig.live(SETTLE, step=60)
                    self.assertEqual(rig.where(work)["on"], ["Laptop"])
                    self.assertEqual(laptop.link.store.role(), "standalone")
                    self.assertEqual(laptop.tables().meta["left"]["why"], "removed")
                    self.assertIn("What it held stays here.", json.dumps(laptop.engine.snapshot()))
                    self.assertIn("Sign in again. Laptop was removed while it had this account",
                                  json.dumps(main.engine.snapshot()))
                    self.assertTrue(main.asks())
                    rig.nothing_lost(work)

    def test_s6_remove_this_mac_while_it_takes_a_lend(self):
        """§6.9 M2 forgets the lend still `sent` to the removed Mac and deletes its `link-out`. The Laptop, down right
        after its `link-in` was written, takes the sign-in when it starts and keeps it ("What it held stays here."):
        Work is on the Laptop alone, and the Main Mac asks for it, as §6.9 says. No other test has a take open at the
        removal; a removed Mac that dropped its `link-in` would lose the sign-in. (Down before the `link-in`, the lend
        is lost: §6.13 lets Remove This Mac lose lends still on their way to it, and the plan names the open move.)"""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                with laptop.crash(after="vault:link-in-*"):
                    borrow(laptop, work)
                    settle(rig)
                self.assertEqual(main.move_state(work), "sent")
                ref = protocol.short_ref("mac", laptop.id)
                plan = main.engine.action("link-remove-plan", {"mac": ref})["plan"]
                self.assertEqual((plan["holds"], len(plan["moves"])), ([], 1))
                main.engine.action("link-remove", {"mac": ref, "plan_id": plan["plan_id"]})
                settle(rig)
                laptop.start()
                settle(rig)
                rig.live(SETTLE, step=60)
                rig.live(protocol.HEARTBEAT, step=300)          # a removed Mac hears it at the heartbeat (§0A A41)
                self.assertEqual((rig.where(work)["on"], laptop.link.store.role()), (["Laptop"], "standalone"))
                self.assertTrue(main.asks())
                rig.nothing_lost(work)


class StopLinkingTests(ScenarioTestCase):
    """Stop Linking on the Main Mac (§6.8 X1 to X4): once no Linked Mac is left, and after the relay deleted the link
    with one left (S15's end). Then the same two Macs are linked again, which P8-14 broke until `ce016df`."""

    def kept_then_stopped(self, provider):
        """The Laptop unlinked with Work in use and kept it; then Stop Linking, whose plan lists no Mac, move or waiting
        account. (rig, Main, Laptop, Work)."""
        rig, main, laptop, work = self.two_macs(provider)
        lend_and_take(rig, laptop, work)
        session = session_of(laptop, provider)
        unlink(rig, laptop)
        session.end()
        plan = main.engine.action("link-stop-plan", {})["plan"]
        self.assertEqual((plan["macs"], plan["moves"], plan["waiting"]), ([], [], []))
        main.engine.action("link-stop", {"plan_id": plan["plan_id"]})
        settle(rig)
        rig.live(SETTLE, step=60)
        return rig, main, laptop, work

    def gone_then_stopped(self, provider):
        """S15's end: the relay deletes the link (410 from then on) while the Laptop holds Work. Stop Linking on the Main
        Mac lists the Laptop and Work; the Laptop says `relay_lost` and keeps Work, and its owner unlinks it there."""
        rig = self.rig()
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add(provider, HOME, live=True)
        work = main.add(provider, WORK)
        rig.link(main, laptop, carrier="relay")
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        lend_and_take(rig, laptop, work)
        rig.relay.forget(main.link.store.meta("group"))
        settle(rig)
        rig.live(600, step=60)
        plan = main.engine.action("link-stop-plan", {})["plan"]
        self.assertEqual([[(one["label"], one["provider"]) for one in mac["holds"]] for mac in plan["macs"]],
                         [[("work", provider)]])
        main.engine.action("link-stop", {"plan_id": plan["plan_id"]})
        settle(rig)
        rig.live(SETTLE, step=60)
        self.assertEqual((main.link.store.role(), laptop.link.store.role()), ("standalone", "linked"))
        self.assertIn("relay_lost", json.dumps(laptop.engine.snapshot()))
        unlink(rig, laptop)
        return rig, main, laptop, work

    def test_stop_linking_after_the_last_linked_mac_left(self):
        """Afterwards the Main Mac works on its own and asks for a sign-in of Work, whose row the link froze (X3, §0A A40
        point 1: "Here it will show Sign In Again."); Work stays usable on the Laptop alone, and nothing is lost."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.kept_then_stopped(provider)
                self.assertEqual(main.link.store.role(), "standalone")
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                self.assertEqual(main.asks(), {(provider, work.identity)})
                self.assertFalse(laptop.asks())
                rig.nothing_lost(work)          # the Main Mac's ask: Work works on the Laptop, as asserted

    def test_s15_stop_linking_after_410_with_a_linked_mac_left(self):
        """Both Macs end up on their own, Work on the Laptop alone, the Main Mac asking for a sign-in of it as above, and
        nothing is lost."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.gone_then_stopped(provider)
                self.assertEqual(laptop.link.store.role(), "standalone")
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                self.assertEqual(main.asks(), {(provider, work.identity)})
                self.assertFalse(laptop.asks())
                rig.nothing_lost(work)          # the Main Mac's ask: Work works on the Laptop, as asserted

    def test_p8_14_the_row_the_link_froze_asks_for_a_sign_in(self):
        """X3: once Stop Linking is over, the Main Mac's row of Work, which the link froze, is `v2` without a record and
        asks for a sign-in. It failed (P8-14) until `ce016df` (a usable row whose vault record is missing needs a
        sign-in, in the deck and in holdings): the row kept the health it had before the lend (`ok` and `fresh`; for
        Codex `unknown`), and nothing asked."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.kept_then_stopped(provider)
                self.assertIsNone(main.record(work))
                self.assertEqual(main.asks(), {(provider, work.identity)})

    def test_p8_14_the_same_two_macs_linked_again_after_stop_linking(self):
        """Then the two Macs are linked again: the Laptop's sign-in of Work is the only one that works, so rule 2 sends
        it to the Main Mac. It failed (P8-14) until `ce016df`: the deck showed the Main Mac's row as usable, the
        Laptop's plan said "Main already has work. The sign-in here is put away for now.", and once that was confirmed
        Work worked and no Mac could use it, a day later too. Both apps."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.kept_then_stopped(provider)
                rig.link(main, laptop)
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()

    def test_s15_p8_14_linked_again_after_410(self):
        """S15's end, then a new link of the same two Macs: as above, also failing until `ce016df`."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.gone_then_stopped(provider)
                rig.link(main, laptop, carrier="relay")
                settle(rig)
                rig.live(SETTLE, step=60)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()


class LinkAgainTests(ScenarioTestCase):
    """The same two Macs linked again after an Unlink that left Work `kept` on the Laptop (§7.4; §0A A6 rule 1 as
    amended, A8). The Main Mac's row names the Laptop's old id as the holder, and that id never comes back."""

    def kept_on_the_laptop(self, provider):
        rig, main, laptop, work = self.two_macs(provider)
        lend_and_take(rig, laptop, work)
        session = session_of(laptop, provider)
        unlink(rig, laptop)
        session.end()
        self.assertEqual(statuses(main), ["kept"])
        return rig, main, laptop, work

    def plan(self, laptop):
        from accountdeck.link import merge
        return [(row["outcome"], row["waits"]) for row in merge.rows(laptop.link, laptop.link.deck)]

    def confirm(self, rig, laptop):
        from accountdeck.link import merge
        merge.confirm(laptop.link, merge.rows(laptop.link, laptop.link.deck))
        rig.run()

    def test_linked_again_an_hour_later(self):
        """The old id is silent by then (`sure` false): rule 2, the Laptop's sign-in goes to the Main Mac at a new
        epoch, and the Main Mac holds Work."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.kept_on_the_laptop(provider)
                rig.live(3600, step=600)
                rig.link(main, laptop, review=True)
                self.assertEqual(self.plan(laptop), [("coming", False)])
                self.confirm(rig, laptop)
                rig.live(SETTLE, step=60)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                self.assertEqual([(row["status"], row["holder"]) for row in main.tables().linked], [("held", main.id)])
                rig.nothing_lost()

    def test_linked_again_at_once(self):
        """The old id was heard within OFFLINE_AFTER (`sure` null): the plan puts the Laptop's sign-in away once that
        Mac is heard from, and waits; Work stays usable on the Laptop alone. Once the old id counts as silent the plan
        changes and the owner is asked again; confirmed, the sign-in goes to the Main Mac."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.kept_on_the_laptop(provider)
                rig.link(main, laptop, review=True)
                self.assertEqual(self.plan(laptop), [("retired", True)])
                self.confirm(rig, laptop)
                rig.live(3600, step=600)
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                self.assertEqual(laptop.link.store.meta("merge")["state"], "ready")
                self.assertEqual(self.plan(laptop), [("coming", False)])
                self.confirm(rig, laptop)
                rig.live(3600, step=600)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()


class GoodbyeClaimTests(ScenarioTestCase):
    """A goodbye with a `kept` that no lend explains (§0A A34 point 3, A36): the Laptop holds Work, the two Macs are cut
    off, the whole Main Mac is put back from before the lend (its ledger too, so nothing there knows of it), and the
    Laptop unlinks with Work in a session's use. Its last word names Work `kept` above the Main Mac's epoch."""

    def test_a_claim_made_in_a_goodbye_stands_after_that_mac_has_gone(self):
        """Once the last word comes through, the Main Mac puts its own sign-in of Work away (`retire`; for Codex a
        record it keeps), its row says `kept`, and the claim stands with no time on the removed peer (A36 point 1), so
        its notice is still there. Work is on the Laptop alone, and nothing is lost."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                saved = main.copy()
                lend_and_take(rig, laptop, work)
                session = session_of(laptop, provider)
                rig.partition(main, laptop)
                put_back(main, saved, "whole")
                laptop.engine.action("link-unlink", {})
                settle(rig)
                rig.live(600, step=60)
                self.assertEqual(laptop.link.store.role(), "standalone")
                rig.partition(main, laptop, on=False)
                settle(rig)
                rig.live(SETTLE, step=60)
                session.end()
                rig.live(SETTLE, step=60)
                self.assertEqual([(move["kind"], move["state"]) for move in main.tables().moves], [("retire", "retired")])
                self.assertEqual(statuses(main), ["kept"])
                gone = main.link.store.peers(removed=True)
                self.assertEqual([(peer["name"], list(peer["info"]["claimed"].values())) for peer in gone],
                                 [("Laptop", [None])])
                self.assertIn("Laptop says it has work.", json.dumps(main.engine.snapshot()))
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                self.assertFalse(main.asks() or laptop.asks())
                rig.nothing_lost()


class LeftAloneTests(ScenarioTestCase):
    """§0A A40 point 3: what stays put away on a Mac without a link is left alone in 2.4, so an account may ask for a
    sign-in while one that works lies put away there. The rig's check names that state (`Rig.left_alone`) and, asked
    to (`nothing_lost(left_alone=True)`, as the walks that end their link do), lets it pass as that limit. It still
    fails once the record is gone, and while the Mac it lies on is in a link. Rule 1 puts the Laptop's own sign-in of
    Work away at linking (S7), and the provider then ends the Main Mac's."""

    joined = S7Tests.joined

    def put_away_on_the_laptop(self, provider):
        """(rig, Main, Laptop, the Main Mac's Work, the Laptop's own, put away there)."""
        rig, main, laptop, theirs, mine = self.joined(provider, (WORK,), main_has=(WORK,))
        S7Tests.confirm(laptop)
        rig.live(SETTLE + 60)
        self.assertEqual([place.partition(":")[0] for place in rig.where(mine[WORK])["put away"]], ["Laptop"])
        self.assertEqual(rig.where(theirs[WORK])["on"], ["Main"])
        return rig, main, laptop, theirs[WORK], mine[WORK]

    def test_a40_point_3_left_alone_on_a_mac_without_a_link(self):
        """The owner removes Work on the Laptop (the store's own removal, as REVIEW-END-CODE's walk B1 does), so U4
        leaves the put-away sign-in where it lies, and the Laptop unlinks. Then the provider ends the Main Mac's. The
        plain check says the Laptop's works and no Mac can use it; with `left_alone` it passes, and tells the limit with
        the place. While the Laptop's database is damaged, its tables say nothing, so it fails. Once the record is
        deleted, it fails."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work, mine = self.put_away_on_the_laptop(provider)
                laptop.engine.store.remove(laptop.engine.store.find(provider, work.identity)["id"])
                unlink(rig, laptop)
                self.assertEqual(laptop.link.store.role(), "standalone")
                ended(main, work)
                rig.live(120)
                self.assertIn((provider, work.identity), main.asks())
                self.assertEqual([place.partition(":")[0] for place in rig.left_alone(mine)], ["Laptop"])
                works = f"{re.escape(str(mine))} works, and no Mac can use it"
                with self.assertRaisesRegex(AssertionError, works):
                    rig.nothing_lost()
                rig.nothing_lost(left_alone=True)
                self.assertEqual(len(rig.limits), 1)
                self.assertRegex(rig.limits[0], f"{re.escape(str(mine))} works, left alone: put away on a Mac that "
                                 r"has no link, Laptop: .*\(SPEC §0A A40 point 3\)")
                laptop.stop()
                saved = laptop.copy()
                laptop.damage_database()
                self.assertEqual(rig.left_alone(mine), [])
                with self.assertRaisesRegex(AssertionError, works):
                    rig.nothing_lost(left_alone=True)
                laptop.put_back(saved, "database")
                laptop.start()
                self.assertEqual(len(rig.left_alone(mine)), 1)
                for name in laptop.link.moves._ids(moves_module.RETIRED):
                    laptop.engine.vault.remove(moves_module.RETIRED + name)
                self.assertEqual(rig.left_alone(mine), [])
                with self.assertRaisesRegex(AssertionError, f"no login of {re.escape(str(mine))} works any more"):
                    rig.nothing_lost(left_alone=True)

    def test_a40_point_3_not_while_the_mac_is_in_a_link(self):
        """The same put-away sign-in while the Laptop is still linked, the moment the Main Mac's is ended: the state has
        no name there, and the check fails with `left_alone` too. The link then brings the Laptop's sign-in to the Main
        Mac by itself (T6), and nothing is lost."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work, mine = self.put_away_on_the_laptop(provider)
                ended(main, work)
                self.assertEqual(rig.left_alone(mine), [])
                with self.assertRaisesRegex(AssertionError, f"{re.escape(str(mine))} works, and no Mac can use it"):
                    rig.nothing_lost(left_alone=True)
                self.assertEqual(rig.limits, [])
                rig.live(3600, step=300)
                self.assertEqual(rig.where(mine)["on"], ["Main"])
                rig.nothing_lost()


class W2Tests(ScenarioTestCase):
    """REVIEW-SECURITY-3 W2 (§0A A38 points 1 to 3), on three Macs: the Main Mac lends Work to the Laptop, and the Air, in
    the wrong hands, names Work `held` in a real sealed ctl at one epoch above the Main Mac's. A claim never takes an
    account from a Mac that holds it by a give on record, and every claim is told."""

    def claimed(self, provider):
        rig = self.rig()
        main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
        main.add(provider, HOME, live=True)
        work = main.add(provider, WORK)
        rig.link(main, laptop, air)
        for mac in (main, laptop, air):
            mac.tick()
        rig.run()
        lend_and_take(rig, laptop, work)
        epoch = next(link["epoch"] for link in main.tables().linked if link["identity"] == work.identity)
        forged = {"provider": provider, "identity": work.identity, "main_id": None, "epoch": epoch + 1, "status": "held",
                  "keep": False, "idle_s": 0.0, "login_ends_at": None, "health": "ok"}
        real = air.link.moves.holdings
        with mock.patch.object(air.link.moves, "holdings", lambda: [*real(), forged]):
            settle(rig)
            rig.live(SETTLE, step=60)
        return rig, main, laptop, air, work, epoch

    def test_w2_a_third_mac_s_claim_of_an_account_lent_to_another(self):
        """The Laptop keeps Work, in use, and the Main Mac's link row still names it at the lend's epoch; the claim is
        told: `info.claimed` of the Air, and "Air says it has work". It failed until `0060f22` (§0A A38 points 1 and 2):
        the Main Mac rewrote the row to the Air without a word, and the Laptop took its own copy out of use (for Codex
        it was deleted)."""
        for provider in APPS:
            rig, main, laptop, air, work, epoch = self.claimed(provider)
            self.assertEqual(rig.where(work)["on"], ["Laptop"])
            self.assertEqual([(link["holder"], link["epoch"]) for link in main.tables().linked
                              if link["identity"] == work.identity], [(laptop.id, epoch)])
            self.assertIn(protocol.account_ref(provider, work.identity),
                          main.link.store.peer(air.id)["info"].get("claimed") or {})
            self.assertIn("Air says it has work", json.dumps(main.engine.snapshot()))
            rig.nothing_lost()


class P8FifteenTests(ScenarioTestCase):
    """Finding P8-15 (the moves', §0A A39) on two Macs. The Main Mac's Codex is on Work, and the provider ends Work's
    sign-in. An hour later the Main Mac's looks are refused, and the deck says so. Then the owner signs in to Work by
    hand on the Laptop. The Laptop's plan counts a refused sign-in as no working copy (§0A A29 point 1): it adopts its
    own and gives it to the Main Mac, which takes it (`return`, `took`)."""

    def given(self, *, silent=False):
        rig, main, laptop, work = self.two_macs("codex")
        main.use(work)
        settle(rig)
        work.ended = "ended by the provider"
        rig.live(3600, step=300)
        laptop.type_login("codex", WORK)
        came = [one for one in rig.authority.sign_ins if one.account == work.account][-1]
        if silent:
            rig.authority.silent_looks[main.name, came] = 100
        rig.live(1800, step=60)
        self.assertEqual([move["kind"] for move in main.tables().moves], ["return"])
        return rig, main, laptop, work, came

    def test_p8_15_a_working_sign_in_that_comes_takes_the_row(self):
        """§0A A39: R4b's look answered for the sign-in that came, and the stored one is `refused`, so the one that came
        takes the row (`taken`) and the stored one is put away, never deleted; then Codex on the Main Mac gets the
        row's sign-in by R7's switch as soon as no Codex runs there (A39 point 4 as changed). Until `f3da244` the one
        that came was put away (§0A A18 point 3 c), and while Codex was on Work no Mac could use Work's only working
        sign-in. From then until `7da1e3a` the take was right, and the rig's look for ghosts stopped the walk while
        Codex kept the stored one's login, put away by then. It passes since `7da1e3a` (point 4)."""
        rig, main, laptop, work, came = self.given()
        self.assertEqual(rig.where(came)["on"], ["Main"])
        rig.nothing_lost()

    def test_a39_point_3_the_look_gives_no_answer(self):
        """§0A A39 point 3: the provider gives no answer to the Main Mac's look at the sign-in that came
        (`TokenAuthority.silent_looks`), so A18 point 3 c holds as before: it is put away. The rig's check reads that
        as a loss while Codex is on Work ("works, and no Mac can use it"), and says so here rather than passing it over,
        also where asked to let §0A A40 point 3's limit pass: the Main Mac is in a link (`LeftAloneTests`).
        Once the Main Mac's Codex is on Home, AccountDeck's own look finds the stored one dead, and T7 brings the one
        that came back within the hour: nothing is lost."""
        rig, main, laptop, work, came = self.given(silent=True)
        self.assertEqual(rig.where(came)["on"], [])
        self.assertEqual(len(rig.where(came)["put away"]), 1)
        with self.assertRaisesRegex(AssertionError, "sign-in 3 works, and no Mac can use it"):
            rig.nothing_lost()
        self.assertEqual(rig.left_alone(came), [])          # the Main Mac is in a link: not §0A A40 point 3's limit
        with self.assertRaisesRegex(AssertionError, "sign-in 3 works, and no Mac can use it"):
            rig.nothing_lost(left_alone=True)
        main.use(next(one for one in rig.authority.sign_ins if one.email == HOME))
        rig.live(3600, step=600)
        self.assertEqual(rig.where(came)["on"], ["Main"])
        self.assertFalse(main.asks() or laptop.asks())
        rig.nothing_lost()


if __name__ == "__main__":
    unittest.main()
