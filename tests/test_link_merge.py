"""The merge plan (SPEC §7.4): what becomes of the sign-ins a Linked Mac already had when it was linked, on the made-up
Macs of tests/link_rig.py with the real LinkService and Moves. The rig's check runs all along and fails as soon as two
Macs could use one sign-in, or an older login is used once there is a newer one."""
from tests.link_rig import Rig, RigTestCase, crash_everywhere    # first: it turns safe mode on

import inspect
import unittest
from unittest import mock

from accountdeck.core import DeckError, is_frozen
from accountdeck.link import merge, protocol, words
from accountdeck.link.moves import Moves
from accountdeck.link.service import LinkService

HOME, WORK, SOLO = "home@example.test", "work@example.test", "solo@example.test"
SETTLE = protocol.OWN_SETTLE + 60       # long enough for a step that waits for no session
# rig.link confirms each new Mac's plan unless told not to (`review`); a rig from before that word confirms none. These
# tests confirm the plan of the Mac they are about themselves.
REVIEW = {"review": True} if "review" in inspect.signature(Rig.link).parameters else {}


class MergingLink(LinkService):
    """LinkService with the line asked of it (NOTES/reports/P3-merge.md): the notices `by_hand`."""

    def _notices(self, block, role, now):
        """`link.notice` with a `by_hand` for each sign-in made here that waits to be put away or to go (§8.1)."""
        found, levels = super()._notices(block, role, now), ("bad", "warn", "wait", "info", "good")
        if role == "linked":
            found += [words.notice("by_hand", role=role, me=self.name(), now=now, **one)
                      for one in merge.by_hand(self, self.deck)]
            found.sort(key=lambda notice: levels.index(notice["level"]) if notice["level"] in levels else 9)
        return found


class AdoptingMoves(Moves):
    """The moves with the step asked of them (§7.4, "Later"; §0A A10 point 6): each tick, on a Linked Mac, a usable row
    without a link row becomes `adopted` here at next_epoch(), kept beside its sign-in first, with `ledger` + 1 and the
    ledger item right after."""

    def tick(self, now, machine):
        store = self.store
        if store.role() == "linked":
            links = {(one["provider"], one["identity"]) for one in store.accounts()}
            for row in self.engine.store.accounts():
                if row["provider"] in protocol.LINK_PROVIDERS and not is_frozen(row) and (
                        (row["provider"], row["identity"]) not in links):
                    epoch = store.next_epoch()
                    self.set_epoch(row, epoch)
                    with store.transaction():
                        store.set_account(row["provider"], row["identity"], holder=store.meta("mac"),
                                          status="adopted", epoch=epoch)
                        store.bump_ledger()
                    self._raise()
        super().tick(now, machine)


class RefusedOnAir(Moves):
    """The Air's look at the Codex sign-in in its own auth.json was refused, while its access token had more than an
    hour left: its holdings say `refused` (§0A A29 point 1)."""

    def holdings(self):
        refused = self.service.name() == "Air"
        return [{**one, "health": "refused"} if refused and one["provider"] == "codex" else one
                for one in super().holdings()]


class MergeTestCase(RigTestCase):
    service = MergingLink

    def linked(self, *own, provider="claude_cli", main_has=(WORK,), live=None, moves=Moves, **options):
        """(rig, Main, Laptop, the Main Mac's SignIns, the Laptop's own SignIns), by email. The Main Mac's app is on
        Home, and `main_has` is saved beside it. The Laptop had `own` sign-ins when it was linked; `live` is the one its
        app uses."""
        rig = self.rig(moves=moves, **options)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add(provider, HOME, live=True)
        theirs = {email: main.add(provider, email) for email in main_has}
        mine = {email: laptop.add(provider, email, live=email == live) for email in own}
        rig.link(main, laptop, **REVIEW)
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
        rig.link(main, laptop, **REVIEW)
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
        rig.link(main, laptop, **REVIEW)
        rig.live(protocol.HEARTBEAT + 30)       # the Air has answered since the Laptop was added
        link = self.entry(laptop, work)["link"]
        self.assertEqual((link["holder"], link["sure"], link["refused"]), (air.id, True, True))
        self.assertEqual(self.outcomes(laptop), {"work": ("coming", False, False)})
        self.confirm(laptop)
        rig.live(SETTLE + 30)
        self.assertEqual(self.put_away_on(rig, mine), [])
        self.assertNotIn("retire", [move["kind"] for move in laptop.tables().moves])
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
    """§7.4, "Later": the plan is over, and a sign-in this Mac holds as its own turns up, which the moves adopt
    (AdoptingMoves stands in for that). The two rules decide with nobody asked; the alert `by_hand` says once what
    becomes of it, and the notice says it while it waits."""

    def test_one_typed_by_hand_is_put_away_or_goes_with_nobody_asked(self):
        """Work, which the Main Mac has, and Solo, which it doesn't, are typed here by hand. With no session: Work is
        put away here, and Solo goes to the Main Mac, where it waits for the owner."""
        rig, main, laptop, theirs, mine = self.linked(moves=AdoptingMoves)
        self.over(rig, laptop)
        work = laptop.type_login("claude_cli", WORK)
        laptop.tick()                           # the mirror saves it, and the moves adopt it
        solo = laptop.type_login("claude_cli", SOLO)
        rig.live(30)
        self.assertEqual({(one["status"], one["holder"]) for one in laptop.link.store.accounts()},
                         {("adopted", laptop.id)})
        self.assertEqual(self.notices(laptop), [("by_hand", "retired"), ("by_hand", "coming")])
        told = [("work was signed in by hand on Laptop",
                 "Main already has work, so this sign-in is put away once no session uses it here."),
                ("solo was signed in by hand on Laptop", "It goes to Main once no session uses it here.")]
        self.assertEqual(self.told(laptop), told)
        rig.live(SETTLE + 60)
        self.assertEqual((rig.where(work)["on"], self.put_away_on(rig, work), rig.where(theirs[WORK])["on"]),
                         ([], ["Laptop"], ["Main"]))
        self.assertEqual((rig.where(solo)["on"], main.link.waiting("claude_cli")), (["Main"], {solo.identity}))
        self.assertEqual((self.notices(laptop), self.told(laptop)), ([], told))
        rig.nothing_lost()

    def test_another_mac_counts_while_it_is_known_to_be_there(self):
        """Work is lent to the Air, Solo to the Mini. Work typed here while the Main Mac hears the Air (`macs[].there`
        true) is put away on the Air's word. Solo typed after the Main Mac woke, while it can't tell yet whether the
        Mini is there (null), waits: nothing is told, put away or sent. Once the Main Mac has listened for OFFLINE_AFTER
        without a word from the Mini (false), Solo goes to the Main Mac by rule 2: it may be the only working one."""
        rig = self.rig(moves=AdoptingMoves)
        main, air, mini, laptop = (rig.mac(name) for name in ("Main", "Air", "Mini", "Laptop"))
        main.add("claude_cli", HOME, live=True)
        for mac, email in ((air, WORK), (mini, SOLO)):
            rig.link(main, mac)
            rig.lend(main.add("claude_cli", email), mac)
            rig.run()
            mac.tick()
        rig.link(main, laptop, **REVIEW)
        self.over(rig, laptop)
        work = laptop.type_login("claude_cli", WORK)
        rig.live(SETTLE)
        self.assertEqual((rig.where(work)["on"], self.put_away_on(rig, work)), ([], ["Laptop"]))
        self.assertEqual(self.told(laptop), [("work was signed in by hand on Laptop",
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
        self.assertEqual(self.told(laptop)[1:], [("solo was signed in by hand on Laptop",
                                                  "It goes to Main once no session uses it here.")])
        rig.nothing_lost()

    def test_one_the_plan_asked_a_sign_in_for_goes_once_it_works(self):
        """Solo's sign-in here is dead, and no other Mac has Solo: the plan keeps it here and asks for a sign-in
        (`signin`), and is done. Nothing goes and nothing is told until Sign In Again gives it a working one; then it
        too waits OWN_SETTLE, and goes to the Main Mac by rule 2, with nobody asked."""
        rig, main, laptop, theirs, mine = self.linked(SOLO, moves=AdoptingMoves)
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
        self.assertEqual(self.told(laptop), [("solo was signed in by hand on Laptop",
                                              "It goes to Main once no session uses it here.")])
        rig.nothing_lost()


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


if __name__ == "__main__":
    unittest.main()
