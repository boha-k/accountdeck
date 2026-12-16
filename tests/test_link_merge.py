"""The merge plan (SPEC §7.4): what becomes of the sign-ins a Linked Mac already had when it was linked, on the made-up
Macs of tests/link_rig.py with the real LinkService and Moves. The rig's check runs all along and fails as soon as two
Macs could use one sign-in, or an older login is used once there is a newer one."""
from tests.link_rig import RigTestCase, crash_everywhere    # first: it turns safe mode on

import unittest
from unittest import mock

from accountdeck.core import DeckError
from accountdeck.link import merge, protocol
from accountdeck.link.moves import Moves
from accountdeck.link.service import LinkService

HOME, WORK, SOLO, OTHER = "home@example.test", "work@example.test", "solo@example.test", "other@example.test"
SETTLE = protocol.OWN_SETTLE + 60       # long enough for a step that waits for no session


class RefusedOnAir(Moves):
    """The Air's look at the Codex sign-in in its own auth.json was refused, while its access token had more than an
    hour left: its holdings say `refused` (§0A A29 point 1)."""

    def holdings(self):
        refused = self.service.name() == "Air"
        return [{**one, "health": "refused"} if refused and one["provider"] == "codex" else one
                for one in super().holdings()]


class MergeTestCase(RigTestCase):
    service = LinkService

    def linked(self, *own, provider="claude_cli", main_has=(WORK,), live=None, moves=Moves, **options):
        """(rig, Main, Laptop, the Main Mac's SignIns, the Laptop's own SignIns), by email. The Main Mac's app is on
        Home, and `main_has` is saved beside it. The Laptop had `own` sign-ins when it was linked; `live` is the one its
        app uses."""
        rig = self.rig(moves=moves, **options)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add(provider, HOME, live=True)
        theirs = {email: main.add(provider, email) for email in main_has}
        mine = {email: laptop.add(provider, email, live=email == live) for email in own}
        rig.link(main, laptop, review=True)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        return rig, main, laptop, theirs, mine

    @staticmethod
    def plan(mac):
        """`link.merge` of the Mac's state, which the contract has checked."""
        return mac.engine.snapshot()["link"]["merge"]

    def outcomes(self, mac):
        return {row["label"]: (row["outcome"], row["waits"], row["changed"]) for row in self.plan(mac)["rows"]}

    @staticmethod
    def entry(mac, who):
        """The deck's entry for an account, on a Linked Mac."""
        ref = protocol.account_ref(who.provider, who.identity)
        found, = [one for one in mac.link.deck["accounts"] if one["link"]["ref"] == ref]
        return found

    def confirm(self, mac):
        """The owner confirms the plan the Mac shows."""
        merge.confirm(mac.link, self.plan(mac)["rows"])

    @staticmethod
    def link_row(mac, who):
        return mac.link.store.account(who.provider, who.identity)

    @staticmethod
    def put_away_on(rig, who):
        return [place.partition(":")[0] for place in rig.where(who)["put away"]]

    def over(self, rig, laptop):
        """The owner confirms the Laptop's plan, and it is done."""
        if laptop.link.store.meta("merge") is None:     # a pairing that doesn't write it yet (asked of P1)
            laptop.link.store.set_meta(merge={"state": "waiting", "outcomes": {}})
        laptop.tick()
        self.confirm(laptop)
        rig.live(SETTLE + 30)
        self.assertEqual(self.plan(laptop)["state"], "done")

    @staticmethod
    def told(mac):
        """The alerts `by_hand` of the Mac, oldest first: (title, message)."""
        return [(one["title"], one["message"]) for one in reversed(mac.engine.store.alerts(include_dismissed=True))
                if one["window"] == "by_hand"]

    @staticmethod
    def notices(mac):
        return [(one["kind"], one["args"].get("outcome")) for one in mac.engine.snapshot()["link"]["notice"]]

    @staticmethod
    def said_linked(mac):
        """K5's event, "Linked.", is in the Mac's events."""
        return "Linked." in [event["message"] for event in mac.engine.store.events()]


class BeforeTests(MergeTestCase):
    def test_nothing_moves_before_the_owner_confirms(self):
        """K1, §6.3: until the owner confirms, the plan only says what will happen, also with no session in the way for
        half an hour. Nothing is put away or sent, and the Main Mac lends this Mac nothing (`ctl.review`)."""
        rig, main, laptop, theirs, mine = self.linked(WORK, SOLO)
        rig.live(1800, step=300)
        self.assertEqual(self.plan(laptop)["state"], "ready")
        self.assertEqual(self.outcomes(laptop), {"work": ("retired", False, False), "solo": ("coming", False, False)})
        self.assertEqual([one["status"] for one in laptop.link.store.accounts()], ["unmerged", "unmerged"])
        self.assertEqual(laptop.tables().moves, [])
        self.assertEqual((rig.where(mine[WORK])["on"], rig.where(mine[SOLO])["on"]), (["Laptop"], ["Laptop"]))
        self.assertEqual(rig.lend(theirs[WORK], laptop), {"refused": "Review this Mac’s accounts first."})
        rig.run()
        self.assertEqual(rig.where(theirs[WORK])["on"], ["Main"])
        rig.nothing_lost()

    def test_a_plan_that_changed_or_runs_is_not_confirmed(self):
        """K2: what the owner confirms is the plan they saw. A sign-in made here by hand since then joins the plan, so
        the old rows are `stale_plan`; so is a second confirm once the plan runs."""
        rig, main, laptop, theirs, mine = self.linked(WORK)
        seen = self.plan(laptop)["rows"]
        laptop.add("claude_cli", SOLO)
        self.assertEqual(set(self.outcomes(laptop)), {"work", "solo"})
        for rows in (seen, self.plan(laptop)["rows"][:1], self.plan(laptop)["rows"] * 2):
            with self.assertRaises(DeckError) as refused:
                merge.confirm(laptop.link, rows)
            self.assertEqual(refused.exception.code, "stale_plan")
        self.confirm(laptop)
        self.assertEqual(self.plan(laptop)["state"], "running")
        with self.assertRaises(DeckError) as refused:
            self.confirm(laptop)
        self.assertEqual(refused.exception.code, "stale_plan")


class RuleOneTests(MergeTestCase):
    def test_an_account_both_macs_have_is_put_away_here_and_kept(self):
        """Rule 1: the Main Mac has a healthy sign-in of Work. After the confirm the Laptop's own is put away (§6.14):
        never sent, never deleted. Then the plan is over: "Linked.", and ten minutes later the key goes (K5)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.linked(WORK, provider=provider)
                self.confirm(laptop)
                rig.live(SETTLE)
                self.assertEqual((rig.where(mine[WORK])["on"], self.put_away_on(rig, mine[WORK])), ([], ["Laptop"]))
                self.assertEqual(rig.where(theirs[WORK])["on"], ["Main"])
                link = self.link_row(laptop, mine[WORK])
                self.assertEqual((link["status"], link["holder"]), ("retired", None))
                self.assertEqual([move["kind"] for move in laptop.tables().moves], ["retire"])
                self.assertEqual(self.plan(laptop), {"state": "done", "rows": [], "deck": self.plan(laptop)["deck"]})
                self.assertIn("Linked.", [event["message"] for event in laptop.engine.store.events()])
                rig.live(merge.DONE_KEEP)
                self.assertIsNone(self.plan(laptop))
                rig.nothing_lost()

    def test_the_last_automatic_reset_goes_from_the_state_with_its_account(self):
        """Found in the first live run: the Laptop had used a limit reset by itself before it was linked. Its state went on
        naming that account once its own copy was put away, against the contract (which safe mode holds it to)."""
        rig, _main, laptop, _theirs, mine = self.linked(WORK)
        laptop.engine.resets.set_auto(last={"account": laptop.account(mine[WORK])["id"], "at": rig.clock()})
        laptop.engine.bump()

        def last():
            return laptop.engine.snapshot()["providers"]["claude_cli"]["auto_reset"]["last"]
        self.assertEqual(last()["label"], "work")
        self.over(rig, laptop)
        self.assertIsNone(last())

    def test_the_main_macs_view_has_its_own_ids_while_codex_here_stays_open(self):
        """Found in the first live run: the Laptop's own sign-in of Work waits for an open Codex, and Work is what the Main
        Mac would lend it. The view of the Main Mac named it by the Laptop's id, against the contract (which safe mode
        holds it to)."""
        rig, main, laptop, theirs, mine = self.linked(HOME, WORK, provider="codex", live=HOME)
        laptop.session("codex")
        self.confirm(laptop)
        rig.live(SETTLE)
        self.assertEqual((self.plan(laptop)["state"], len(self.plan(laptop)["rows"])), ("running", 2))
        self.assertEqual([laptop.engine.snapshot(main=view)["link"]["lend"]["codex"]["pick"] for view in (False, True)],
                         [laptop.account(mine[WORK])["id"], main.account(theirs[WORK])["id"]])

    def test_what_waits_here_or_was_put_away_takes_one_round_trip_a_minute(self):
        """Found in the first live run (§6.11): a sign-in that waits for an open Codex, and T5 and T6 at every pass, ask
        whether the deck is the current one, and a minute after each yes it's no again. Each no made both Macs talk for
        WATCH_HOLD as if somebody looked, so they always did; and while the Main Mac slept a note went at every pass. The
        Main Mac is still heard once a minute: Give Back and the automatic returns go by it."""
        rig, main, laptop, _theirs, _mine = self.linked(HOME, WORK, provider="codex", live=HOME)
        codex = laptop.session("codex")
        self.confirm(laptop)

        def notes(seconds):
            before = len(rig.notes)
            rig.live(seconds, step=2)           # the service's own pace
            return sum(note.mac == "Laptop" for note in rig.notes[before:])
        for state in ("running", "done"):
            rig.live(SETTLE + 60)
            self.assertEqual(self.plan(laptop)["state"], state)
            self.assertLessEqual(notes(600), 600 / protocol.RECENT + 1, state)
            self.assertTrue(laptop.link.reachable())
            if state == "running":
                codex.end()
        main.sleep()
        self.assertLessEqual(notes(600), 600 / protocol.PRESENCE_EVERY + 1)

    def test_a_silent_holder_doesn_t_count(self):
        """§0A A8: the Main Mac names the Air as the holder of Work, and the Air is silent since before the Laptop was
        added. Until the Main Mac has listened for OFFLINE_AFTER the row waits (`sure` null): nothing is put away. Then
        rule 2: the Laptop's sign-in may be the only working one, so it goes to the Main Mac, once the owner has
        confirmed the new outcome (K4)."""
        rig = self.rig(moves=Moves)
        main, air, laptop = rig.mac("Main"), rig.mac("Air"), rig.mac("Laptop")
        main.add("claude_cli", HOME, live=True)
        work = main.add("claude_cli", WORK)
        mine = laptop.add("claude_cli", WORK)
        rig.link(main, air)
        rig.lend(work, air)
        rig.run()
        air.tick()
        self.assertEqual(rig.where(work)["on"], ["Air"])
        air.sleep()
        rig.link(main, laptop, review=True)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        self.assertEqual(self.outcomes(laptop), {"work": ("retired", True, False)})
        self.assertIsNone(self.entry(laptop, work)["link"]["sure"])
        self.confirm(laptop)
        rig.live(SETTLE)
        self.assertEqual(rig.where(mine)["on"], ["Laptop"])
        rig.live(protocol.OFFLINE_AFTER)
        self.assertIs(self.entry(laptop, work)["link"]["sure"], False)
        self.assertEqual(self.plan(laptop)["state"], "ready")
        self.assertEqual(self.outcomes(laptop), {"work": ("coming", False, True)})
        self.assertEqual((rig.where(mine)["on"], laptop.tables().moves), (["Laptop"], []))
        self.confirm(laptop)
        rig.live(SETTLE + 30)
        self.assertEqual(rig.where(mine)["on"], ["Main"])
        self.assertEqual(self.plan(laptop)["state"], "done")
        rig.nothing_lost()

    def test_a_refused_sign_in_elsewhere_is_not_a_healthy_one(self):
        """§0A A29 point 1: the Air has Work, and is there, but a look at its Codex sign-in was refused. That is not
        dead, but no working copy either: nothing is put away on its strength, and the Laptop's own goes to the Main Mac
        (rule 2)."""
        rig = self.rig(moves=RefusedOnAir)
        main, air, laptop = rig.mac("Main"), rig.mac("Air"), rig.mac("Laptop")
        work = main.add("codex", WORK)
        mine = laptop.add("codex", WORK)
        rig.link(main, air)
        main.tick()                             # its Codex is looked at: nothing runs that may have Work
        rig.lend(work, air)
        rig.run()
        air.tick()
        rig.link(main, laptop, review=True)
        rig.live(protocol.HEARTBEAT + 30)       # the Air has answered since the Laptop was added
        link = self.entry(laptop, work)["link"]
        self.assertEqual((link["holder"], link["sure"], link["refused"]), (air.id, True, True))
        self.assertEqual(self.outcomes(laptop), {"work": ("coming", False, False)})
        self.confirm(laptop)
        rig.live(SETTLE + 30)
        self.assertEqual(self.put_away_on(rig, mine), [])
        self.assertNotIn("retire", [move["kind"] for move in laptop.tables().moves])
        rig.nothing_lost()

    def test_a_put_away_one_comes_back_when_nobody_has_one_that_works(self):
        """The row's words, "put away for now" (§6.14 T6): rule 1 put the Laptop's Work away, as the Main Mac has its
        own. Then the Main Mac's ends. Nobody has a Work that works, so the Laptop's put-away one goes to the Main Mac,
        is no longer put away here, and works there."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.linked(WORK, provider=provider)
                self.confirm(laptop)
                rig.live(SETTLE)
                self.assertEqual((rig.where(mine[WORK])["on"], self.put_away_on(rig, mine[WORK])), ([], ["Laptop"]))
                theirs[WORK].ended = "by its owner"
                try:
                    main.renew(theirs[WORK])    # refused: Claude Code's renewal raises, Codex's says so in the row
                except DeckError:
                    pass
                rig.live(120)
                self.assertEqual((rig.where(mine[WORK])["on"], self.put_away_on(rig, mine[WORK])), (["Main"], []))
                main.renew(mine[WORK])
                self.assertEqual(rig.where(mine[WORK])["on"], ["Main"])
                rig.nothing_lost()

    def test_a_put_away_one_goes_once_a_working_one_was_renewed_since(self):
        """§6.14 T5, with the week cut short: the Laptop's Work, put away by rule 1, stays while the Main Mac's has not
        been renewed since, however long ago it was put away. Once it has, a pass deletes it, and Work is on the Main
        Mac."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.linked(WORK, provider=provider)
                with mock.patch.object(protocol, "RETIRED_DAYS", 0):
                    self.confirm(laptop)
                    rig.live(SETTLE)
                    rig.live(3600, step=300)
                    self.assertEqual(self.put_away_on(rig, mine[WORK]), ["Laptop"])
                    main.renew(theirs[WORK])
                    rig.live(600, step=60)
                self.assertEqual((self.put_away_on(rig, mine[WORK]), rig.where(theirs[WORK])["on"]), ([], ["Main"]))
                rig.nothing_lost()


class RuleTwoTests(MergeTestCase):
    def test_an_account_only_this_mac_has_goes_to_the_main_mac_at_a_new_epoch(self):
        """Rule 2: Solo is only on the Laptop. The confirm makes it `adopted` here at a new epoch, kept beside its
        sign-in first (§6.1). Then it goes back (`own`) at a newer one, and as the Main Mac never had it, it waits there
        for the owner (the deck's `accept_new`)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.linked(SOLO, provider=provider)
                row, floor = laptop.account(mine[SOLO]), laptop.link.store.epoch_floor()
                text, = [one["text"] for one in self.plan(laptop)["rows"]]
                self.assertTrue(text.endswith(" Main uses it once you accept it there."), text)
                self.confirm(laptop)
                link = self.link_row(laptop, mine[SOLO])
                self.assertEqual((link["status"], link["holder"]), ("adopted", laptop.id))
                self.assertGreater(link["epoch"], floor)
                self.assertEqual(laptop.link.moves.epoch_of(row), link["epoch"])
                rig.live(SETTLE + 30)
                self.assertEqual(rig.where(mine[SOLO])["on"], ["Main"])
                back, = laptop.tables().moves
                self.assertEqual((back["kind"], back["state"]), ("return", "took"))
                self.assertGreater(back["epoch"], link["epoch"])
                self.assertEqual(main.link.waiting(provider), {mine[SOLO].identity})
                self.assertEqual(self.plan(laptop)["state"], "done")
                rig.nothing_lost()

    def test_a_sign_in_that_comes_for_the_account_codex_is_on_is_there_once(self):
        """Codex on the Main Mac is signed in to Solo by hand, which isn't saved there, when the Laptop's sign-in of Solo
        comes. Until the Main Mac's next look its state had Solo twice, saved and not, and both in use."""
        rig, main, laptop, _theirs, mine = self.linked(SOLO, provider="codex")
        main.type_login("codex", SOLO)
        main.tick()

        def in_use():
            return [one["saved"] for one in main.engine.snapshot()["accounts"]
                    if one["provider"] == "codex" and one["active"]]
        self.assertEqual(in_use(), [False])
        self.confirm(laptop)
        until = rig.clock() + SETTLE + 30
        while main.account(mine[SOLO]) is None and rig.clock() < until:
            rig.pass_time(1)
            laptop.tick()           # only the Laptop's: the Main Mac hasn't looked again when the sign-in comes
            rig.run()
        self.assertEqual(in_use(), [True])

    def test_a_declined_one_is_back_here_and_waits_before_it_goes_again(self):
        """§6.2, §0A A24 point 2: the Main Mac declines Solo `capacity` (BROUGHT_MAX of this Mac's wait there). It is
        back in this Mac's vault, `adopted`, and is not sent again at the next tick, nor for 10 minutes; then it
        goes."""
        rig, main, laptop, theirs, mine = self.linked(SOLO)
        self.confirm(laptop)
        with mock.patch.object(protocol, "BROUGHT_MAX", 0):
            rig.live(SETTLE)
            declined, = laptop.tables().moves
            self.assertEqual((declined["state"], declined["reason"]), ("returned", "capacity"))
            self.assertEqual(rig.where(mine[SOLO])["on"], ["Laptop"])
            self.assertEqual((laptop.account(mine[SOLO])["owner"], self.link_row(laptop, mine[SOLO])["status"]),
                             ("v2", "adopted"))
            rig.live(declined["closed"] + protocol.RETURN_RETRY - 20 - rig.clock())
            self.assertEqual(len(laptop.tables().moves), 1)
            self.assertEqual(self.plan(laptop)["state"], "running")
        rig.live(90)
        self.assertEqual(rig.where(mine[SOLO])["on"], ["Main"])
        self.assertEqual(self.plan(laptop)["state"], "done")
        rig.nothing_lost()

    def test_a_session_holds_it_here_until_own_settle_after_the_last(self):
        """Both rules wait while a session uses the sign-in here, and for OWN_SETTLE after the last one ended: a login
        typed by hand isn't gone before `claude` starts with it."""
        rig, main, laptop, theirs, mine = self.linked(SOLO, live=SOLO)
        session = laptop.session()
        self.confirm(laptop)
        rig.live(900, step=60)
        self.assertEqual(rig.where(mine[SOLO])["on"], ["Laptop"])
        row, = self.plan(laptop)["rows"]
        self.assertEqual((row["outcome"], row["waits"]), ("coming", True))
        self.assertIn("when that session ends", row["text"])
        session.end()
        rig.live(protocol.OWN_SETTLE - 30)
        self.assertEqual((rig.where(mine[SOLO])["on"], laptop.tables().moves), (["Laptop"], []))
        rig.live(60)
        rig.run()
        self.assertEqual(rig.where(mine[SOLO])["on"], ["Main"])
        rig.nothing_lost()

    def test_an_outcome_that_changed_waits_for_the_owner_again(self):
        """K4: Solo was to go to the Main Mac, then the Main Mac got a sign-in of its own before Solo's turn came. Solo
        isn't sent: the row shows its new outcome with `changed`, the plan is `ready` again, and nothing goes until the
        owner confirms; then Solo is put away here."""
        rig, main, laptop, theirs, mine = self.linked(SOLO)
        self.confirm(laptop)
        theirs[SOLO] = main.add("claude_cli", SOLO)
        main.engine.bump()
        rig.live(SETTLE + 30)
        self.assertEqual(self.plan(laptop)["state"], "ready")
        self.assertEqual(self.outcomes(laptop), {"solo": ("retired", False, True)})
        self.assertEqual((rig.where(mine[SOLO])["on"], laptop.tables().moves), (["Laptop"], []))
        self.confirm(laptop)
        rig.live(SETTLE + 30)
        self.assertEqual(self.plan(laptop)["state"], "done")
        self.assertEqual((self.put_away_on(rig, mine[SOLO]), rig.where(theirs[SOLO])["on"]), (["Laptop"], ["Main"]))
        rig.nothing_lost()

    def test_one_whose_copy_on_the_main_mac_is_dead_goes_there(self):
        """Rule 2: the Main Mac has Work, but the provider refused its sign-in, so the Laptop's goes there. Its return
        is newer than that row (§6.4, §0A A11): the Main Mac puts its own away, keeping nothing of a dead one (T3), and
        takes it. Then the plan is done."""
        rig, main, laptop, theirs, mine = self.linked(WORK)
        rig.authority.next("refused", mac="Main", identity=theirs[WORK].identity)
        with self.assertRaises(DeckError):
            main.renew(theirs[WORK])
        main.engine.bump()
        rig.live(protocol.DECK_GAP + 10)
        self.assertEqual(self.outcomes(laptop), {"work": ("coming", False, False)})
        self.confirm(laptop)
        rig.live(SETTLE + 60)
        self.assertEqual((rig.where(mine[WORK])["on"], rig.where(theirs[WORK])["on"]), (["Main"], []))
        self.assertEqual(([move["state"] for move in laptop.tables().moves], self.plan(laptop)["state"]),
                         (["took"], "done"))
        rig.nothing_lost()

    def test_a_mac_without_an_account_of_its_own_confirms_too(self):
        """D1: the plan shows and is confirmed also when the new Mac has no account of its own: then it only says what
        linking means. One made here by hand before the confirm joins it, and goes too."""
        rig, main, laptop, theirs, mine = self.linked()
        if laptop.link.store.meta("merge") is None:     # a pairing that doesn't write it yet (asked of P1)
            laptop.link.store.set_meta(merge={"state": "waiting", "outcomes": {}})
        laptop.tick()
        self.assertEqual((self.plan(laptop)["state"], self.plan(laptop)["rows"]), ("ready", []))
        solo = laptop.add("claude_cli", SOLO)
        self.assertEqual(self.outcomes(laptop), {"solo": ("coming", False, False)})
        self.confirm(laptop)
        self.assertEqual(self.link_row(laptop, solo)["status"], "adopted")
        rig.live(SETTLE + 30)
        self.assertEqual((rig.where(solo)["on"], self.plan(laptop)["state"]), (["Main"], "done"))
        rig.nothing_lost()


class LaterTests(MergeTestCase):
    """§7.4, "Later": the plan is over, and a sign-in this Mac holds as its own turns up, which the moves adopt. The two
    rules decide with nobody asked; the alert `by_hand` says once what becomes of it, and the notice says it while it
    waits."""

    def test_one_typed_by_hand_is_put_away_or_goes_with_nobody_asked(self):
        """Work, which the Main Mac has, and Solo, which it doesn't, are typed here by hand (`/login`, `codex login`).
        Claude Code's mirror or the moves' pass saves each one, and the moves adopt it. With no session: Work is put
        away here, and Solo goes to the Main Mac, where it waits for the owner."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.linked(provider=provider)
                self.over(rig, laptop)
                work = laptop.type_login(provider, WORK)
                laptop.tick()                   # saved, and adopted
                solo = laptop.type_login(provider, SOLO)
                rig.live(30)
                self.assertEqual({(one["status"], one["holder"]) for one in laptop.link.store.accounts()},
                                 {("adopted", laptop.id)})
                self.assertEqual(self.notices(laptop), [("by_hand", "retired"), ("by_hand", "coming")])
                told = [("work was signed in on Laptop",
                         "Main already has work, so this sign-in is put away once no session uses it here."),
                        ("solo was signed in on Laptop", "It goes to Main once no session uses it here.")]
                self.assertEqual(self.told(laptop), told)
                rig.live(SETTLE + 60)
                self.assertEqual((rig.where(work)["on"], self.put_away_on(rig, work), rig.where(theirs[WORK])["on"]),
                                 ([], ["Laptop"], ["Main"]))
                self.assertEqual((rig.where(solo)["on"], main.link.waiting(provider)), (["Main"], {solo.identity}))
                self.assertEqual((self.notices(laptop), self.told(laptop)), ([], told))
                rig.nothing_lost()

    def test_another_mac_counts_while_it_is_known_to_be_there(self):
        """Work is lent to the Air, Solo to the Mini. Work typed here while the Main Mac hears the Air (`macs[].there`
        true) is put away on the Air's word. Solo typed after the Main Mac woke, while it can't tell yet whether the
        Mini is there (null), waits: nothing is told, put away or sent. Once the Main Mac has listened for OFFLINE_AFTER
        without a word from the Mini (false), Solo goes to the Main Mac by rule 2: it may be the only working one."""
        rig = self.rig(moves=Moves)
        main, air, mini, laptop = (rig.mac(name) for name in ("Main", "Air", "Mini", "Laptop"))
        main.add("claude_cli", HOME, live=True)
        for mac, email in ((air, WORK), (mini, SOLO)):
            rig.link(main, mac)
            rig.lend(main.add("claude_cli", email), mac)
            rig.run()
            mac.tick()
        rig.link(main, laptop, review=True)
        self.over(rig, laptop)
        work = laptop.type_login("claude_cli", WORK)
        rig.live(SETTLE)
        self.assertEqual((rig.where(work)["on"], self.put_away_on(rig, work)), ([], ["Laptop"]))
        self.assertEqual(self.told(laptop), [("work was signed in on Laptop",
                                              "Air already has work, so this sign-in is put away once no session uses "
                                              "it here.")])
        for mac in rig.macs:
            mac.sleep()
        rig.pass_time(protocol.OFFLINE_AFTER + 120)
        for mac in (main, air, laptop):
            mac.wake()
        rig.live(60)
        solo = laptop.type_login("claude_cli", SOLO)
        rig.live(SETTLE)
        there, = [one["there"] for one in laptop.link.deck["macs"] if one["mac"] == mini.id]
        self.assertIsNone(there)
        self.assertEqual((rig.where(solo)["on"], [move["kind"] for move in laptop.tables().moves]),
                         (["Laptop"], ["retire"]))
        self.assertEqual((self.notices(laptop), len(self.told(laptop))), ([], 1))
        rig.live(protocol.OFFLINE_AFTER)
        self.assertEqual(rig.where(solo)["on"], ["Main"])
        self.assertEqual(self.told(laptop)[1:], [("solo was signed in on Laptop",
                                                  "It goes to Main once no session uses it here.")])
        rig.nothing_lost()

    def test_one_the_plan_asked_a_sign_in_for_goes_once_it_works(self):
        """Solo's sign-in here is dead, and no other Mac has Solo: the plan keeps it here and asks for a sign-in
        (`signin`), and is done. Nothing goes and nothing is told until Sign In Again gives it a working one; then it
        too waits OWN_SETTLE, and goes to the Main Mac by rule 2, with nobody asked."""
        rig, main, laptop, theirs, mine = self.linked(SOLO)
        rig.authority.next("refused", mac="Laptop", identity=mine[SOLO].identity)
        with self.assertRaises(DeckError):
            laptop.renew(mine[SOLO])
        laptop.engine.bump()
        self.assertEqual(self.outcomes(laptop), {"solo": ("signin", False, False)})
        self.over(rig, laptop)
        rig.live(600, step=60)
        self.assertEqual((self.link_row(laptop, mine[SOLO])["status"], laptop.tables().moves, self.told(laptop)),
                         ("adopted", [], []))
        again = laptop.sign_in(SOLO)
        rig.live(60)
        self.assertEqual((rig.where(again)["on"], self.notices(laptop)), (["Laptop"], [("by_hand", "coming")]))
        rig.live(SETTLE)
        self.assertEqual(rig.where(again)["on"], ["Main"])
        self.assertEqual(self.told(laptop), [("solo was signed in on Laptop",
                                              "It goes to Main once no session uses it here.")])
        rig.nothing_lost()

    def test_one_without_a_sign_in_here_ends_once_the_main_mac_has_it(self):
        """The plan kept Solo here (`signin`: its sign-in here ended, and no other Mac had Solo), and the Laptop asks
        for it. Then the owner signs in to Solo on the Main Mac instead. Rule 1 holds and nothing here works: within a
        deck and a turn, well before OWN_SETTLE, the Laptop ends Solo (the link row `retired`, the row `moved`), keeps
        nothing of it, tells nothing, as nobody signed in there, and no longer asks for it."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.linked(SOLO, provider=provider)
                mine[SOLO].ended = "by its owner"
                try:
                    laptop.renew(mine[SOLO])    # refused: Claude Code's renewal raises, Codex's says so in the row
                except DeckError:
                    pass
                laptop.engine.bump()
                self.assertEqual(self.outcomes(laptop), {"solo": ("signin", False, False)})
                self.over(rig, laptop)
                rig.live(600, step=60)
                self.assertEqual((self.link_row(laptop, mine[SOLO])["status"], laptop.asks(), laptop.tables().moves),
                                 ("adopted", {(provider, mine[SOLO].identity)}, []))
                theirs[SOLO] = main.add(provider, SOLO)
                main.engine.bump()
                rig.live(protocol.DECK_GAP + 30)
                link = self.link_row(laptop, mine[SOLO])
                self.assertEqual((link["status"], link["holder"], laptop.account(mine[SOLO])["owner"], laptop.asks()),
                                 ("retired", None, "moved", set()))
                self.assertEqual(([move["kind"] for move in laptop.tables().moves], self.put_away_on(rig, mine[SOLO]),
                                  rig.where(theirs[SOLO])["on"], self.told(laptop), self.notices(laptop)),
                                 (["retire"], [], ["Main"], [], []))
                rig.nothing_lost()

    def test_one_that_works_here_is_not_ended_at_once(self):
        """The other side of the test above. Work, typed here by hand after the plan, works here, and the Main Mac has
        Work: rule 1 as before. It is told at once, stays usable here until no session has used it for OWN_SETTLE, and
        is then put away and kept (§6.14)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.linked(provider=provider)
                self.over(rig, laptop)
                work = laptop.type_login(provider, WORK)
                rig.live(protocol.OWN_SETTLE - 30)
                self.assertEqual((rig.where(work)["on"], self.notices(laptop), self.told(laptop)), (
                    ["Laptop"], [("by_hand", "retired")], [("work was signed in on Laptop", "Main already has work, so "
                                                            "this sign-in is put away once no session uses it here.")]))
                rig.live(SETTLE)
                self.assertEqual((rig.where(work)["on"], self.put_away_on(rig, work), self.notices(laptop)),
                                 ([], ["Laptop"], []))
                rig.nothing_lost()


class PutBackTests(MergeTestCase):
    """The Laptop's database alone, or its whole data folder, put back from a copy while its plan runs (§6.12, §0A
    A31). The Laptop came with Work, which the Main Mac has too (rule 1: put away here), and Solo, which it doesn't
    (rule 2: it goes to the Main Mac)."""

    MOMENTS = ("before the confirm", "after the confirm", "between two steps", "done")

    def to(self, rig, laptop, mine, moment):
        """The plan goes on from the moment before this one to this one."""
        if moment == "after the confirm":
            self.confirm(laptop)
        elif moment == "between two steps":     # K4 has put Work away and not given Solo yet
            for _tick in range(20):
                laptop.tick()
                rig.run()
                if self.put_away_on(rig, mine[WORK]):
                    break
            self.assertEqual((self.put_away_on(rig, mine[WORK]), rig.where(mine[SOLO])["on"]), (["Laptop"], ["Laptop"]))
        else:
            rig.live(SETTLE + 60)
            self.assertEqual(self.plan(laptop)["state"], "done")

    @staticmethod
    def put_back(laptop, saved, what):
        laptop.stop()
        laptop.put_back(saved, what)
        laptop.start()

    def test_the_plan_goes_on_or_is_asked_again(self):
        """Each of the two, copied before the confirm, after it or between two steps of K4, and put back at each moment
        after that. A copy from before the confirm has the plan as the owner left it: they are asked again (`ready`),
        also when nothing is left to do. One from after it goes on (`running`). Each time the plan ends, no Mac but the
        Main Mac can use Work, and Solo is on the Main Mac; only the price that §0A A31 point 2 accepts is paid: after
        the whole folder from before the confirm, put back while Solo was `adopted` here and not given yet, Solo asks
        for a sign-in and is lost. The rig's check holds all along."""
        first = self.MOMENTS[0]
        for provider, what in [(app, what) for app in ("claude_cli", "codex") for what in ("database", "data")]:
            for i, copied in enumerate(self.MOMENTS[:-1]):
                for back in self.MOMENTS[i + 1:]:
                    with self.subTest(provider=provider, what=what, copied=copied, back=back):
                        rig, main, laptop, theirs, mine = self.linked(WORK, SOLO, provider=provider)
                        rig.live(SETTLE)        # nothing holds a step back once the owner has confirmed
                        saved = laptop.copy() if copied == first else None
                        for moment in self.MOMENTS[1:self.MOMENTS.index(back) + 1]:
                            self.to(rig, laptop, mine, moment)
                            if moment == copied:
                                saved = laptop.copy()
                        lost = (mine[SOLO],) if what == "data" and copied == first and back != "done" else ()
                        rig.may_lose(*lost)
                        self.put_back(laptop, saved, what)
                        self.assertEqual((self.plan(laptop)["state"], laptop.asks()),
                                         ("ready" if copied == first else "running",
                                          {(provider, one.identity) for one in lost}))
                        if copied == first:
                            self.confirm(laptop)
                        rig.live(SETTLE + 60)
                        self.assertEqual((self.plan(laptop)["state"], rig.where(mine[WORK])["on"],
                                          rig.where(theirs[WORK])["on"], rig.where(mine[SOLO])["on"]),
                                         ("done", [], ["Main"], [] if lost else ["Main"]))
                        rig.nothing_lost(*lost)

    def test_one_adopted_here_without_a_sign_in(self):
        """§0A A31 point 2: the whole data folder from before the confirm, put back right after it. Solo, which K3 made
        `adopted` here, has no sign-in any more and asks for one; Other, the login the app is on, is saved again. The
        plan is the owner's again, and Solo's row says what is true. K4 sends nothing of Solo and keeps it here, Work is
        put away, Other goes to the Main Mac, and the plan is done. In the hour after that the merge queues nothing, and
        nothing moves, alerts or shows a notice. Once the owner signs in to Solo again here, the two rules take it as a
        later sign-in, told once: it goes to the Main Mac (rule 2). Signed in on the Main Mac instead, rule 1 ends Solo
        here at once and tells nothing: nothing here works, and nobody signed in here."""
        for provider, first in [(app, first) for app in ("claude_cli", "codex") for first in ("Laptop", "Main")]:
            with self.subTest(provider=provider, signed_in_first_on=first):
                rig, main, laptop, theirs, mine = self.linked(WORK, SOLO, OTHER, provider=provider, live=OTHER)
                rig.live(SETTLE)
                saved = laptop.copy()
                self.confirm(laptop)
                rig.may_lose(mine[SOLO])
                self.put_back(laptop, saved, "data")
                self.assertEqual(self.notices(laptop), [("restored", None)])      # Solo asks: the restore says why
                self.assertEqual(laptop.engine.action("link-dismiss", {"kind": "restored"}), {})
                self.assertEqual((self.plan(laptop)["state"], self.outcomes(laptop)), ("ready", {
                    "work": ("retired", False, False), "solo": ("signin", False, False),
                    "other": ("coming", False, False)}))
                self.assertEqual([row["text"] for row in self.plan(laptop)["rows"] if row["label"] == "solo"],
                                 ["No Mac has a working sign-in for solo. Sign in again."])
                self.assertEqual((laptop.asks(), self.link_row(laptop, mine[SOLO])["status"]),
                                 ({(provider, mine[SOLO].identity)}, "adopted"))
                self.confirm(laptop)
                rig.live(SETTLE + 60)
                self.assertEqual((self.plan(laptop)["state"], self.put_away_on(rig, mine[WORK]),
                                  rig.where(mine[OTHER])["on"]), ("done", ["Laptop"], ["Main"]))
                moves = [(move["kind"], move["identity"], move["state"]) for move in laptop.tables().moves]
                self.assertNotIn(mine[SOLO].identity, [identity for _kind, identity, _state in moves])
                queued, add = [], laptop.link.moves.queue.add

                def counted(work, **named):
                    if getattr(work, "__module__", None) == merge.__name__:
                        queued.append(rig.clock())
                    return add(work, **named)
                with mock.patch.object(laptop.link.moves.queue, "add", counted):
                    rig.live(3600, step=300)
                self.assertEqual((queued, [(move["kind"], move["identity"], move["state"])
                                           for move in laptop.tables().moves], self.told(laptop), self.notices(laptop)),
                                 ([], moves, [], []))
                self.assertEqual((self.link_row(laptop, mine[SOLO])["status"], laptop.asks()),
                                 ("adopted", {(provider, mine[SOLO].identity)}))
                if first == "Main":
                    theirs[SOLO] = main.add(provider, SOLO)
                    main.engine.bump()
                    rig.live(protocol.DECK_GAP + 30)
                    link = self.link_row(laptop, mine[SOLO])
                    self.assertEqual((link["status"], link["holder"], laptop.asks(), self.told(laptop),
                                      self.notices(laptop), rig.where(theirs[SOLO])["on"]),
                                     ("retired", None, set(), [], [], ["Main"]))
                    rig.nothing_lost()
                    continue
                again = laptop.sign_in(SOLO, provider=provider)
                rig.live(60)
                self.assertEqual((rig.where(again)["on"], self.notices(laptop)), (["Laptop"], [("by_hand", "coming")]))
                rig.live(SETTLE)
                self.assertEqual(rig.where(again)["on"], ["Main"])
                self.assertIn(again.identity, main.link.waiting(provider))
                self.assertEqual((self.told(laptop), laptop.asks()),
                                 ([("solo was signed in on Laptop", "It goes to Main once no session uses it here.")],
                                  set()))
                rig.nothing_lost()

    def test_one_adopted_here_without_a_sign_in_that_the_main_mac_has_now(self):
        """As above, but before the owner confirms again they sign in to Solo on the Main Mac. Rule 1 holds, and nothing
        here can be put away: K4's retire goes as a dead one's (`adae37f`), keeping nothing, the plan ends all the same,
        and the Laptop no longer asks for Solo."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, theirs, mine = self.linked(WORK, SOLO, provider=provider)
                rig.live(SETTLE)
                saved = laptop.copy()
                self.confirm(laptop)
                rig.may_lose(mine[SOLO])
                self.put_back(laptop, saved, "data")
                theirs[SOLO] = main.add(provider, SOLO)
                main.engine.bump()
                rig.live(protocol.DECK_GAP + 60)
                self.assertEqual(self.outcomes(laptop)["solo"], ("retired", False, False))
                self.confirm(laptop)
                rig.live(SETTLE + 60)
                link = self.link_row(laptop, mine[SOLO])
                self.assertEqual((self.plan(laptop)["state"], laptop.asks(), link["status"], link["holder"],
                                  laptop.account(mine[SOLO])["owner"], self.put_away_on(rig, mine[SOLO])),
                                 ("done", set(), "retired", None, "moved", []))
                rig.nothing_lost()

    def offered_again(self, provider):
        """REVIEW-CODE-2 R2-3's walk up to the restore: (rig, Main, Laptop, the Laptop's Solo, K4's give, Other). K4
        gives Solo to the Main Mac, and the give is sent but never arrives: from its `link-out` on, the two Macs can't
        reach each other. The Laptop's data folder from then is put back after a later sign-in, Other, raised the item;
        the restore offers the give again, and writes Solo's link row from the item, naming the Main Mac (§6.11)."""
        rig, main, laptop, theirs, mine = self.linked(SOLO, provider=provider, main_has=())
        rig.live(SETTLE)
        laptop.at(after="vault:link-out-" + "?" * 32, do=lambda: rig.partition(main, laptop))
        self.confirm(laptop)
        rig.live(SETTLE + 90)
        give, = [move for move in laptop.tables().moves if move["side"] == "giver"]
        self.assertEqual((give["state"], rig.where(mine[SOLO])["on"]), ("sent", []))
        saved = laptop.copy()
        other = laptop.add(provider, OTHER)
        rig.may_lose(other)                     # the folder put back over it doesn't have it
        rig.live(120)
        self.put_back(laptop, saved, "data")
        return rig, main, laptop, mine[SOLO], give, other

    def test_the_plan_waits_for_a_give_that_a_restore_offers_again(self):
        """While the give that the restore offered again has no answer, the plan doesn't take the link row naming the
        Main Mac for its end: it stays `running`, and nothing says "Linked.". Once the two Macs reach each other and
        the Main Mac takes Solo, the plan is done."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, solo, give, other = self.offered_again(provider)
                rig.live(120)
                self.assertEqual((self.plan(laptop)["state"], self.said_linked(laptop), rig.where(solo)["on"]),
                                 ("running", False, []))
                self.assertIsNotNone(laptop.link.store.open_move(provider, solo.identity))
                rig.partition(main, laptop, on=False)
                rig.live(SETTLE)
                self.assertEqual((rig.where(solo)["on"], self.plan(laptop)["state"], self.said_linked(laptop)),
                                 (["Main"], "done", True))
                rig.nothing_lost(other)

    def test_a_give_that_the_main_mac_declines_after_a_restore_is_given_again(self):
        """REVIEW-CODE-2 R2-3: as above, but the Main Mac declines the give that the restore offered again (Claude
        Code's unreachable, Codex's look refused). Solo is the Laptop's own again, `adopted` at the give's epoch, and
        the plan is not done. Once the Main Mac can take it, the plan gives it again, and is done, "Linked.", only when
        Solo has arrived. Today `_close` makes Solo `held` here, as if the Main Mac had lent it, and the plan ends at
        the decline."""
        for provider in ("claude_cli", "codex"):
            rig, main, laptop, solo, give, other = self.offered_again(provider)
            rig.authority.refuse(solo.identity, "Main", step="unreachable" if provider == "claude_cli" else "refused")
            rig.partition(main, laptop, on=False)
            rig.live(600)
            link = self.link_row(laptop, solo)
            self.assertEqual((link["status"], link["holder"], link["epoch"], self.plan(laptop)["state"],
                              self.said_linked(laptop), rig.where(solo)["on"]),
                             ("adopted", laptop.id, give["epoch"], "running", False, ["Laptop"]))
            rig.authority.accept(solo.identity, "Main")
            for _minute in range(int(protocol.RETURN_RETRY_MAX + SETTLE) // 60):
                rig.live(60)
                if self.said_linked(laptop):
                    break
            self.assertEqual((rig.where(solo)["on"], self.plan(laptop)["state"], self.said_linked(laptop)),
                             (["Main"], "done", True))
            rig.nothing_lost(other)


class CrashTests(MergeTestCase):
    def test_a_merge_cut_short_anywhere(self):
        """K3 and K4 cut short after each step, and AccountDeck starts again on the Laptop, at once or after the Main
        Mac went on: one confirmed before the crash goes on, one that wasn't is asked again. In the end Work is put away
        here, Solo is on the Main Mac, and the rig's check held all along."""
        def make():
            rig, _main, laptop, self.theirs, self.mine = self.linked(WORK, SOLO)
            rig.live(SETTLE)                    # nothing holds a step back: each one runs right after the confirm
            return rig

        def act(rig):
            self.confirm(rig["Laptop"])
            rig.live(60)

        def then(rig, _last):
            laptop = rig["Laptop"]
            if self.plan(laptop)["state"] == "ready":
                self.confirm(laptop)
            rig.live(SETTLE + 60)
            self.assertEqual(self.plan(laptop)["state"], "done")
            self.assertEqual((rig.where(self.mine[WORK])["on"], self.put_away_on(rig, self.mine[WORK])),
                             ([], ["Laptop"]))
            self.assertEqual(rig.where(self.mine[SOLO])["on"], ["Main"])
            self.assertEqual([(mac.name, move["kind"]) for mac in rig.macs for move in mac.tables().moves
                              if move["closed"] is None], [])
            rig.nothing_lost()
        crashes = crash_everywhere(make, act, then, on="Laptop")
        self.assertGreater(crashes, 10)

    def test_a_turn_that_could_not_be_queued_is_queued_again(self):
        """The moves' queue can't take the merge's job once (no thread could start for it). The plan isn't stuck until
        a restart: the next tick queues it again, and Solo goes."""
        rig, main, laptop, theirs, mine = self.linked(SOLO)
        self.confirm(laptop)
        queue, failed = laptop.link.moves.queue, []
        add = queue.add

        def once(work, **named):
            if getattr(work, "__module__", None) == merge.__name__ and not failed:
                failed.append(work)
                raise RuntimeError("can't start new thread")
            return add(work, **named)
        with mock.patch.object(queue, "add", once):
            rig.live(SETTLE + 30)
        self.assertEqual((len(failed), rig.where(mine[SOLO])["on"], self.plan(laptop)["state"]), (1, ["Main"], "done"))
        rig.nothing_lost()


if __name__ == "__main__":
    unittest.main()
