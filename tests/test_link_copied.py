"""A copied Mac (SPEC §6.11), on the made-up Macs of tests/link_rig.py: its check runs all along, and fails as soon as
two Macs could use one sign-in, or an older login is used once there is a newer one."""
from tests.link_rig import Mac, RigLink, RigTestCase, crash_everywhere    # first: it turns safe mode on

import dataclasses
import json
import unittest
from unittest import mock

from accountdeck.core import DeckError
from accountdeck.link import copied, merge
from accountdeck.link.keyring import came_along
from accountdeck.link.moves import Moves
from accountdeck.platform.credstore import SERVICE

WORK, HOME, CODEX = "work@example.test", "home@example.test", "codex@example.test"


class AskedMoves(Moves):
    """Moves with what reports/P3-copied.md asks of moves.py, until it is there: a copied Mac's moves have started once
    F1 and F2 are done, its pass is that of a Mac without a link, and a start that finds Use Them Here `decided` but no
    copy any more finishes C4 and then starts, as a Mac without a link does. `end_rows` stands in for the moves
    engineer's, which a copied Mac's join calls."""

    def freeze_copy(self, standing):
        super().freeze_copy(standing)
        self.started = True

    def _pass(self, machine):
        if self.service.keyring.copied(self.store):
            self._passing = False
            if self.started and not self.engine.stopping.is_set():
                self._try(copied.tick, self, machine)
            return
        super()._pass(machine)

    def finish_leaving(self):
        if (self.store.meta("copied") or {}).get("decided"):
            copied.finish_use(self)
            self.started = self.store.role() == "standalone"        # a Mac without a link: its pass does C5
            return
        super().finish_leaving()

    def end_rows(self, *, copied=False):
        pass


class CopiedLink(RigLink):
    """RigLink, with what link/service.py does around a copied Mac and RigLink leaves out: a start that finds rows with
    the mark and no `link_meta.copied` does J3 first (`_recover`), and nothing of a login in a frozen row is adopted
    while this Mac is a copy (`frozen_live`)."""

    def recover(self):
        standing = self.standing()
        if (standing.keys != "copied" and standing.data != "restored" and self.store.role() != "standalone"
                and self.store.meta("status") != "leaving" and "copied" not in self.store.all_meta()
                and any(came_along(row) for row in self.engine.store.accounts())):
            if standing.data == "ahead":
                self.raise_ledger()
            self.moves.copy_gone()
        return super().recover()

    def frozen_live(self, live):
        if not self.copied:
            super().frozen_live(live)


def judged_as_the_live_login(copies):
    """Mac.copies, with what reports/P3-copied.md asks of the rig, until it is there. F3 and F4 take a login that came
    along out of its app in a switch transaction, as SPEC §6.11 says, and until it is done the record of that switch
    has the login the app had. That is the live login on its way out: the rig passes over the live login of a sign-in
    that rests on a copied Mac and lets `_look_for_ghosts` judge it, which holds its count while a switch is unfinished.
    The record of the switch is judged the same way. Everything else on every Mac is judged as before."""
    def judged(mac):
        found = copies(mac)
        if mac.original is None:
            return found
        resting = mac._resting(found)
        return [dataclasses.replace(one, judged=False) if one.kind == "transaction" and one.sign_in in resting else one
                for one in found]
    return judged


class CopiedTestCase(RigTestCase):
    service = CopiedLink

    def setUp(self):
        patch = mock.patch.object(Mac, "copies", judged_as_the_live_login(Mac.copies))
        patch.start()
        self.addCleanup(patch.stop)

    def linked(self, **options):
        rig = self.rig(moves=AskedMoves, **options)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        return rig, main, laptop

    def lent(self, **options):
        """The Laptop uses Work and Codex, which the Main Mac lent it."""
        rig, main, laptop = self.linked(**options)
        work, codex = main.add("claude_cli", WORK), main.add("codex", CODEX)
        for who in (work, codex):
            self.assertIn("move", rig.lend(who, laptop))
            rig.run()
            laptop.tick()
            self.assertTrue(laptop.engine.runner.wait(30))
        self.assertEqual((laptop.live("claude_cli"), laptop.live("codex")), (work.identity, codex.identity))
        return rig, main, laptop, work, codex

    def main_lent(self, **options):
        """The Main Mac's terminals are on Home, which it never lent, and Work is lent to the Laptop."""
        rig, main, laptop = self.linked(**options)
        home, work = main.add("claude_cli", HOME, live=True), main.add("claude_cli", WORK)
        self.assertIn("move", rig.lend(work, laptop))
        rig.run()
        laptop.tick()
        self.assertTrue(laptop.engine.runner.wait(30))
        self.assertEqual((rig.where(work)["on"], main.live("claude_cli")), (["Laptop"], home.identity))
        return rig, main, laptop, home, work

    @staticmethod
    def use(mac):
        """Use Them Here, as LinkService._link_copy_use runs it once the owner confirmed the plan."""
        with mac.link.pairing.no_join():
            mac.link.moves.copy_use()

    @staticmethod
    def said(rig, mac):
        """The notes `mac` sent."""
        return [note.slot for note in rig.notes if note.mac == mac.name]

    @staticmethod
    def state(mac):
        return mac.link.store.meta("copied")

    def assertSignedOut(self, mac, *accounts, of="Laptop"):
        """F1 to F4 are done: both apps have an entry, nothing is in them, and each account's row is frozen with the
        mark of the Mac it came from."""
        state = self.state(mac)
        self.assertEqual((state["hw"], state["cleaned"], state["decided"], set(state["live"])),
                         (mac.hardware, True, False, {"claude_cli", "codex"}))
        self.assertEqual((mac.live("claude_cli"), mac.live("codex")), (None, None))
        for who in accounts:
            row = mac.account(who)
            self.assertEqual((row["owner"], row["flags"].get("copied")), ("moved", of), who.email)


class FreezeTests(CopiedTestCase):
    """F1 to F4, while the Mac the copy came from runs on."""

    def test_a_copy_of_a_linked_mac(self):
        rig, main, laptop, work, codex = self.lent()
        before = laptop.tables().moves, main.tables().moves
        air = rig.mac("Air", copy_of=laptop.copy())
        air.tick()
        self.assertSignedOut(air, work, codex)
        self.assertEqual({app: entry["state"] for app, entry in self.state(air)["live"].items()},
                         {"claude_cli": "out", "codex": "out"})
        rig.live(120)
        for kind in ("terminal", "codex"):                      # the Laptop goes on as before
            self.assertEqual(laptop.session(kind).renew(), "saved")
        laptop.tick()
        self.assertEqual([rig.where(who)["on"] for who in (work, codex)], [["Laptop"], ["Laptop"]])
        self.assertEqual((self.said(rig, air), (laptop.tables().moves, main.tables().moves)), ([], before))
        self.assertEqual((laptop.live("claude_cli"), laptop.live("codex")), (work.identity, codex.identity))

    def test_a_copy_of_a_main_mac_with_an_account_lent_out(self):
        rig, main, laptop, home, work = self.main_lent()
        mini = rig.mac("Mini", copy_of=main.copy())
        mini.tick()
        self.assertSignedOut(mini, home, of="Main")
        row = mini.account(work)                                # it was the Laptop's before the copy
        self.assertEqual((row["owner"], row["flags"].get("copied")), ("moved", None))
        rig.live(120)
        self.assertEqual(main.session().renew(), "saved")
        main.tick()
        self.assertEqual((rig.where(home)["on"], rig.where(work)["on"], main.live("claude_cli")),
                         (["Main"], ["Laptop"], home.identity))
        self.assertEqual(self.said(rig, mini), [])

    def test_a_login_without_a_row(self):
        """N42: Claude Code on the Laptop has a login that AccountDeck there hasn't seen yet when the copy is made. The
        copy gives it a row first, frozen and with the mark, saves it there and signs Claude Code out."""
        rig, main, laptop = self.linked()
        new = laptop.type_login("claude_cli", "new@example.test")
        rig.excused.add(new)            # until the first pass: Claude Code has it here as every copied login, but no
        air = rig.mac("Air", copy_of=laptop.copy())     # record here has it, so the rig can't tell that it rests
        air.tick()
        rig.excused.discard(new)
        rig.check()
        row = air.account(new)
        self.assertEqual((row["owner"], row["flags"].get("copied"), air.live("claude_cli")), ("moved", "Laptop", None))
        self.assertEqual([one.kind for one in air.copies() if one.sign_in is new], ["waiting"])
        laptop.tick()
        rig.live(60)
        self.assertEqual(rig.where(new)["on"], ["Laptop"])
        self.assertEqual(self.said(rig, air), [])


class UseTests(CopiedTestCase):
    """Use Them Here, C1 to C5: the other Mac is gone."""

    def test_a_copy_of_a_linked_mac(self):
        rig, main, laptop, work, codex = self.lent()
        air = rig.mac("Air", copy_of=laptop.copy())
        air.tick()
        laptop.gone()
        plan = copied.copy_plan(air.link.moves)
        self.assertEqual((plan["mac"], plan["was_main"], plan["signin"]), ("Laptop", False, []))
        self.assertEqual({one["account"] for one in plan["keeps"]}, {air.account(who)["id"] for who in (work, codex)})
        self.use(air)
        self.assertFalse(air.keyring().copied(air.link.store))
        self.assertEqual(set(air.link.store.all_meta()) - {"ledger", "epoch_floor"}, {"resume"})
        for _ in range(2):
            air.tick()
        self.assertEqual((air.live("claude_cli"), air.live("codex")), (work.identity, codex.identity))
        self.assertEqual([air.account(who)["owner"] for who in (work, codex)], ["v2", "v2"])
        self.assertEqual(set(air.link.store.all_meta()) - {"ledger", "epoch_floor"}, set())
        self.assertEqual(air.session().renew(), "saved")
        rig.live(60)
        self.assertEqual([rig.where(who)["on"] for who in (work, codex)], [["Air"], ["Air"]])
        self.assertEqual(self.said(rig, air), [])
        rig.nothing_lost()

    def test_a_copy_of_a_main_mac(self):
        rig, main, laptop, home, work = self.main_lent()
        mini = rig.mac("Mini", copy_of=main.copy())
        mini.tick()
        main.gone()
        plan = copied.copy_plan(mini.link.moves)
        self.assertEqual((plan["mac"], plan["was_main"]), ("Main", True))
        self.assertEqual(([one["account"] for one in plan["keeps"]], [one["account"] for one in plan["signin"]]),
                         ([mini.account(home)["id"]], [mini.account(work)["id"]]))
        self.use(mini)
        mini.tick()
        row = mini.account(work)
        self.assertEqual((row["owner"], row["credential_state"], mini.record(work)), ("v2", "reauth_required", None))
        self.assertEqual((mini.live("claude_cli"), mini.account(home)["owner"]), (home.identity, "v2"))
        rig.live(60)
        self.assertEqual((rig.where(home)["on"], rig.where(work)["on"]), (["Mini"], ["Laptop"]))
        self.assertEqual(self.said(rig, mini), [])

    def test_what_was_put_away_stays_away(self):
        """§0A A13 point 5: Use Them Here brings back nothing that was put away. The Laptop had put its own sign-in of
        each app away (§6.14), as the Main Mac has a working one of each account."""
        rig, main, laptop = self.linked()
        work, codex = main.add("claude_cli", WORK), main.add("codex", CODEX)
        mine = laptop.add("claude_cli", WORK), laptop.add("codex", CODEX)
        rig.live(60)                                            # the Laptop's deck says they work on the Main Mac
        for one in mine:
            self.assertIn("move", laptop.link.moves.retire(one.provider, one.identity))
        air = rig.mac("Air", copy_of=laptop.copy())
        air.tick()
        self.assertEqual(len(air.link.moves._ids("link-retired-")), 2)
        laptop.gone()
        self.use(air)
        for _ in range(2):
            air.tick()
        self.assertEqual(air.link.moves._ids("link-retired-"), [])
        for one in mine:
            row = air.account(one)
            self.assertEqual((row["owner"], row["credential_state"], air.record(one)), ("v2", "reauth_required", None))
        self.assertEqual((air.live("claude_cli"), air.live("codex")), (None, None))
        self.assertEqual([rig.where(one)["on"] for one in (work, codex)], [["Main"], ["Main"]])
        self.assertEqual(self.said(rig, air), [])

    def test_a_copy_of_an_older_folder(self):
        """C2: the copy's AccountDeck folder is older than the keychain that came with it, from a backup made while the
        Laptop still had Work, which it has given back since (§6.11, the restore's `put_right`)."""
        rig, main, laptop, work, codex = self.lent()
        backup = laptop.copy()
        rig.give_back(work)
        rig.run()
        air = rig.mac("Air", copy_of=laptop.copy(), start=False)
        air.put_back(backup, "data")
        air.start()
        air.tick()
        self.assertTrue(air.keyring().copied(air.link.store))
        self.assertEqual([(air.account(who)["owner"], air.account(who)["flags"].get("copied")) for who in (work, codex)],
                         [("moved", None), ("moved", "Laptop")])    # F1: Work was already away when the folder was saved
        laptop.gone()
        plan = copied.copy_plan(air.link.moves)
        self.assertEqual(([one["account"] for one in plan["keeps"]], [one["account"] for one in plan["signin"]]),
                         ([air.account(codex)["id"]], [air.account(work)["id"]]))
        self.use(air)
        for _ in range(2):
            air.tick()
        row = air.account(work)
        self.assertEqual((row["owner"], row["credential_state"], air.record(work)), ("v2", "reauth_required", None))
        self.assertEqual((air.live("codex"), air.account(codex)["owner"]), (codex.identity, "v2"))
        self.assertEqual(air.link.store.ledger(), air.keyring().load_ledger().ledger)
        rig.live(60)
        self.assertEqual((rig.where(work)["on"], rig.where(codex)["on"]), (["Main"], ["Air"]))
        self.assertEqual(self.said(rig, air), [])



class UnderWayTests(CopiedTestCase):
    """F2: what was under way on the other Mac when the copy was made is that Mac's business, and not finished here."""

    def test_a_lend_in_freezing(self):
        rig, main, laptop = self.linked()
        work = main.add("claude_cli", WORK)
        saved = []
        main.at(after="vault:link-out-*", do=lambda: saved.append(main.copy()))
        self.assertIn("move", rig.lend(work, laptop))
        rig.run()
        laptop.tick()
        mini = rig.mac("Mini", copy_of=saved[0])
        mini.tick()
        rig.live(60)
        row = mini.account(work)
        self.assertEqual((mini.move_state(work), row["owner"], row["flags"].get("copied")), ("freezing", "moved", "Main"))
        self.assertEqual((rig.where(work)["on"], [one.mac for one in mini.copies() if one.kind == "waiting"]),
                         (["Laptop"], ["Mini"]))
        self.assertEqual(self.said(rig, mini), [])

    def test_a_sign_in_window(self):
        rig, main, laptop = self.linked()
        home = laptop.sign_in(HOME)                                 # the window is closed, its login not taken yet
        air = rig.mac("Air", copy_of=laptop.copy())
        self.assertEqual((list(air.paths.cli_enroll.glob("*")), air.engine.vault.path("cli-enrollment").exists()),
                         ([], False))
        laptop.tick()
        rig.live(60)
        self.assertNotIn("Air", rig.where(home)["on"])
        self.assertEqual(self.said(rig, air), [])

    def test_a_switch(self):
        rig, main, laptop = self.linked()
        laptop.add("codex", CODEX, live=True)
        two = laptop.add("codex", "two@example.test")
        with laptop.crash(after="file:home/.codex/auth.json"):
            laptop.use(two)
        air = rig.mac("Air", copy_of=laptop.copy())
        self.assertEqual(sorted(path.name for path in air.engine.vault.root.glob("transaction-*")), [])
        air.tick()
        self.assertEqual(air.live("codex"), None)
        laptop.start()
        laptop.confirm("recover", provider="codex")
        rig.live(60)
        self.assertEqual(self.said(rig, air), [])


class JoinTests(CopiedTestCase):
    """2. Link to a Main Mac: the copy joins as one more Mac, and what came with it is put away (J1 to J3)."""

    def test_a_copy_joins(self):
        """A session on the Air renewed Work's login before AccountDeck started there (N41): the Laptop's is used up,
        and the copy has the only one that works. It is put away with the mark, it is in no merge plan, and it goes
        only once the Laptop says that its own is dead (T6)."""
        rig, main, laptop, work, codex = self.lent()
        air = rig.mac("Air", copy_of=laptop.copy(), start=False)
        self.assertEqual(air.session().renew(), "saved")
        program = air.session("codex")
        air.start()
        air.tick()
        with self.assertRaisesRegex(DeckError, "Quit Codex first. It still uses a sign-in that came from Laptop."):
            air.link.pairing.join(main.link.pairing.invite()["text"])
        program.end()
        air.tick()
        home = air.add("claude_cli", HOME)                      # made on the copy: its own
        rig.link(main, air, review=True)                        # its owner looks at the merge plan first
        self.assertNotEqual(air.id, laptop.id)
        self.assertNotIn("copied", air.link.store.all_meta())
        for who in (work, codex):
            row = air.account(who)
            self.assertEqual((row["owner"], row["flags"].get("copied"), air.record(who)), ("moved", None, None))
            self.assertEqual(air.link.store.account(who.provider, who.identity)["status"], "retired")
        kept = [air.link.moves._record("link-retired-" + name) for name in air.link.moves._ids("link-retired-")]
        self.assertEqual(sorted((one["provider"], one["copied"]) for one in kept),
                         [("claude_cli", "Laptop"), ("codex", "Laptop")])
        self.assertEqual(air.link.store.meta("merge")["state"], "waiting")
        rows = merge.rows(air.link, air.link.deck)              # the plan the owner sees: the Air's own alone
        self.assertEqual([one["account"] for one in rows], [air.account(home)["id"]])
        merge.confirm(air.link, rows)
        rig.live(120)
        self.assertEqual([one.mac for one in air.copies() if one.sign_in is work and one.kind == "put away"], ["Air"])
        self.assertFalse([move for move in air.tables().moves if move["kind"] == "deliver"])
        self.assertEqual(laptop.session().renew(), "refused")    # its own is dead, and the Laptop says so
        rig.live(1800, step=60)
        self.assertEqual([move["state"] for move in air.tables().moves if move["kind"] == "deliver"], ["took"])
        self.assertEqual(rig.where(work)["on"], ["Main"])
        rig.nothing_lost()

    def test_j3_never_while_the_copy_is_undecided(self):
        """J2 takes `link_meta.copied` away: while it is there the folder is from before the decision, and J3 would
        delete every sign-in in it."""
        rig, main, laptop, work, codex = self.lent()
        air = rig.mac("Air", copy_of=laptop.copy())
        air.tick()
        before = sorted(path.name for path in air.engine.vault.root.iterdir())
        air.link.moves.copy_gone()
        self.assertEqual(sorted(path.name for path in air.engine.vault.root.iterdir()), before)
        self.assertEqual([air.account(who)["flags"].get("copied") for who in (work, codex)], ["Laptop", "Laptop"])


class CrashTests(CopiedTestCase):
    """A crash after each step of F1 to F4, of C1 to C5 and of J1 to J3, and a start: until its owner has decided the
    Mac is still a copy, and J3 never runs while `link_meta.copied` is there."""

    def setUp(self):
        super().setUp()
        real, self.early = copied.copy_gone, []

        def watched(moves):
            if "copied" in moves.store.all_meta():
                self.early.append(moves.store.meta("name"))
            return real(moves)
        patch = mock.patch.object(copied, "copy_gone", watched)
        patch.start()
        self.addCleanup(patch.stop)

    def make(self, *, started=True, gone=False):
        rig, main, laptop, self.work, self.codex = self.lent()
        air = rig.mac("Air", copy_of=laptop.copy(), start=started)
        if started:
            air.tick()
        if gone:
            laptop.gone()
        return rig

    def test_the_freeze(self):
        def act(rig):
            air = rig["Air"]
            air.start()
            air.tick()

        def then(rig, last):
            air = rig["Air"]
            air.tick()
            self.assertTrue(air.keyring().copied(air.link.store))
            self.assertSignedOut(air, self.work, self.codex)
            self.assertEqual(self.said(rig, air), [])
        self.assertGreater(crash_everywhere(lambda: self.make(started=False), act, then, on="Air"), 10)
        self.assertEqual(self.early, [])

    def test_use_them_here(self):
        def act(rig):
            air = rig["Air"]
            self.use(air)
            air.tick()

        def then(rig, last):
            air = rig["Air"]
            if air.keyring().copied(air.link.store):            # nothing has happened: the owner chooses again
                self.assertFalse(self.state(air)["decided"])
                self.assertSignedOut(air, self.work, self.codex)
                self.use(air)
            air.tick()
            for app in ("claude_cli", "codex"):
                if air.engine.recovery and air.engine.recovering(app):
                    air.confirm("recover", provider=app)    # C5's switch was cut short: its owner settles it, C5 waits
            for _ in range(2):
                air.tick()
            # The engine's read renews Work's saved login once it is this Mac's. Cut short between its stash and the
            # answer, the login may be used up, and Work asks for a sign-in (CLIAccounts._adopt): then C5 leaves it.
            asks = air.account(self.work)["flags"].get("health") == "needs_signin"
            if asks:
                self.assertTrue(last.startswith(("vault:cli-stash-", "provider:")), last)
            self.assertEqual((air.live("claude_cli"), air.live("codex")),
                             (None if asks else self.work.identity, self.codex.identity))
            self.assertEqual(set(air.link.store.all_meta()) - {"ledger", "epoch_floor"}, set())
            self.assertEqual(self.said(rig, air), [])
        self.assertGreater(crash_everywhere(lambda: self.make(gone=True), act, then, on="Air"), 10)

    def test_the_join(self):
        def then(rig, last):
            main, air = rig["Main"], rig["Air"]
            if air.keyring().copied(air.link.store):            # the join came to nothing: both ways are open
                self.assertSignedOut(air, self.work, self.codex)
                rig.link(main, air)
            self.assertNotIn("copied", air.link.store.all_meta())
            kept = [air.link.moves._record("link-retired-" + name) for name in air.link.moves._ids("link-retired-")]
            self.assertEqual(sorted((one["provider"], one["copied"]) for one in kept),
                             [("claude_cli", "Laptop"), ("codex", "Laptop")])
            for who in (self.work, self.codex):
                row = air.account(who)
                self.assertEqual((row["owner"], row["flags"].get("copied"), air.record(who)), ("moved", None, None))
            self.assertEqual([rig.where(who)["on"] for who in (self.work, self.codex)], [["Laptop"], ["Laptop"]])
        self.assertGreater(crash_everywhere(self.make, lambda rig: rig.link(rig["Main"], rig["Air"]), then, on="Air"),
                           10)
        self.assertEqual(self.early, [])


class ByHandTests(CopiedTestCase):
    """A login that turns up on the copy later: one that came along goes out again, any other is this Mac's own."""

    def copy(self):
        rig, main, laptop, work, codex = self.lent()
        air = rig.mac("Air", copy_of=laptop.copy())
        air.tick()
        return rig, laptop, air, work, codex

    def test_one_made_here_is_its_own(self):
        rig, laptop, air, work, codex = self.copy()
        mine = air.type_login("claude_cli", WORK)               # /login in a terminal of the Air
        self.assertTrue(copied.turned_up(air.link.moves, "claude_cli", air.engine.cli.adapter.current()))
        ours = air.type_login("codex", CODEX)
        self.assertTrue(copied.turned_up(air.link.moves, "codex", air.engine.providers["codex"].current()))
        for who, app in ((work, "claude_cli"), (codex, "codex")):
            row = air.account(who)
            self.assertEqual((row["owner"], row["flags"].get("copied"), air.live(app)), ("v2", None, who.identity))
        rig.live(120)
        self.assertEqual([rig.where(one)["on"] for one in (mine, ours, work, codex)],
                         [["Air"], ["Air"], ["Laptop"], ["Laptop"]])
        self.assertEqual(air.session().renew(), "saved")        # and it works

    def test_one_that_came_along_goes_out_again(self):
        """A session that ran on the Air before the copy remembers Work's login and writes it back, without its name."""
        rig, laptop, air, work, codex = self.copy()
        session = air.session()
        session.login = laptop.live_login()
        session.write_back(name=False)
        self.assertTrue(copied.turned_up(air.link.moves, "claude_cli", {"credentials": air.item()}))
        self.assertNotIn("claude_cli", self.state(air)["live"])
        air.tick()
        self.assertSignedOut(air, work, codex)

    @unittest.expectedFailure
    def test_one_made_here_is_saved_by_itself(self):
        """What the test above does by hand, once the places that find a login call `turned_up` (reports/P3-copied.md,
        "Asks"): mirror() here, through LinkService.frozen_live."""
        rig, laptop, air, work, codex = self.copy()
        air.type_login("claude_cli", WORK)
        rig.live(120)
        self.assertEqual(air.account(work)["owner"], "v2")

    def test_what_cant_be_saved_stays(self):
        """An API key in Codex's auth.json and a login of Claude Code that can't be read stay where they are, and hold
        no join up."""
        rig, main, laptop = self.linked()
        laptop.add("claude_cli", WORK, live=True)
        (laptop.paths.codex_home / "auth.json").write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "x"}))
        air = rig.mac("Air", copy_of=laptop.copy(), start=False)
        rig.keychains.put_item(air.keychain, SERVICE, "casey", b"[]")      # not an object: AccountDeck can't read it
        air.start()
        air.tick()
        self.assertEqual({app: one["state"] for app, one in self.state(air)["live"].items()},
                         {"claude_cli": "stays", "codex": "stays"})
        rig.link(main, air)
        self.assertNotIn("copied", air.link.store.all_meta())

if __name__ == "__main__":
    unittest.main()
