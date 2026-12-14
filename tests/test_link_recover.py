"""A data folder put back from a copy, and what only the vault still knows (SPEC §6.11; link/restore.py), on made-up
Macs (tests/link_rig.py) with the real moves. The two promises are the rig's own check, all along: no two Macs can use a
sign-in, never an older one once a newer exists, and nothing AccountDeck does by itself loses the only one that works."""
from tests.link_rig import RigTestCase, crash_everywhere    # first: it turns safe mode on

import os
import unittest

from accountdeck.core import VAULT_SUFFIX, is_frozen
from accountdeck.link import merge, moves as moves_module, protocol, restore
from accountdeck.link.service import LinkService

WORK, HOME, OTHER, SOLO = "work@example.test", "home@example.test", "other@example.test", "solo@example.test"
APPS = ("claude_cli", "codex")
SETTLE = protocol.OWN_SETTLE + 60       # long enough for a step of the merge that waits for no session


class Moves(moves_module.Moves):
    """The real moves. The rig's service calls `recover` at every start that found a link before; LinkService does that
    only while this Mac is linked (`_recover`), and so does this."""

    def recover(self):
        if self.store.role() != "standalone":
            super().recover()


def settle(rig, rounds=3):
    """With the real LinkService: notes travel, each Mac ticks and its move thread ends what it began, a few times."""
    for _ in range(rounds):
        rig.run()
        for mac in rig.macs:
            mac.tick()
            if mac.engine is not None:
                mac.engine.runner.wait(30)
    rig.run()


class RestoreTestCase(RigTestCase):
    def two_macs(self, provider, *, before_the_link=None, moves=Moves):
        """(rig, Main, Laptop, Work): two linked Macs. The Main Mac's app is on Home, and Work is saved beside it.
        `before_the_link`: a list that gets a copy of the Main Mac from before it was linked."""
        rig = self.rig(moves=moves)
        main = rig.mac("Main")
        main.add(provider, HOME, live=True)
        work = main.add(provider, WORK)
        if before_the_link is not None:
            before_the_link.append(main.copy())
        laptop = rig.mac("Laptop")
        rig.link(main, laptop)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        return rig, main, laptop, work

    def scene(self, provider, name):
        """The Main Mac's folder put back, AccountDeck not started on it yet: (rig, Work, where Work has to be after it
        has). "before a lend": Work is on the Laptop since. "before the link": as well, and the folder knows no Laptop.
        "on its way": the folder is from when Work was on its way to the Laptop, which refused it; it came back, and
        the folder that had it is gone (the second review's N9)."""
        before = []
        rig, main, laptop, work = self.two_macs(provider, before_the_link=before)
        if name == "on its way":
            rig.authority.refuse(work.identity, "Laptop")
            move = rig.lend(work, laptop)["move"]
            saved = main.copy()
            with main.crash(after=f"vault:link-out-{move} deleted"):  # declined and put back, then the folder is gone
                rig.run()
            main.put_back(saved)
            return rig, work, "Main"
        saved = before[0] if name == "before the link" else main.copy()
        rig.lend(work, laptop)
        rig.run()
        main.stop()
        main.put_back(saved)
        return rig, work, "Laptop"

    @staticmethod
    def put_back(mac, saved, what="data"):
        mac.stop()
        mac.put_back(saved, what)
        mac.start()

    @staticmethod
    def told(mac):
        return [args for window, _account, args in mac.link.alerts if window == "restored"]

    @staticmethod
    def records(mac, prefix):
        return sorted(path.name for path in mac.engine.vault.root.glob(prefix + "*"))


class PutBackTests(RestoreTestCase):
    """§6.11's restore on a Mac that is still linked."""

    def test_the_giver_from_before_a_lend(self):
        """The Main Mac's folder from before Work was lent: its copy there goes, the Laptop keeps the only usable one,
        and the Main Mac says so. Given back, Work works on the Main Mac again."""
        for provider in APPS:
            for what in ("data", "database"):
                with self.subTest(provider=provider, what=what):
                    rig, main, laptop, work = self.two_macs(provider)
                    saved = main.copy()
                    rig.lend(work, laptop)
                    rig.run()
                    self.put_back(main, saved, what)
                    self.assertTrue(is_frozen(main.account(work)))
                    self.assertIsNone(main.record(work))
                    self.assertEqual(rig.where(work)["on"], ["Laptop"])
                    # Only the folder put back had a usable copy: the database alone was put back beside today's vault.
                    self.assertEqual(self.told(main), [{"mac": "Main", "labels": ["work"], "other": "Laptop"}]
                                     if what == "data" else [])
                    rig.run()
                    rig.nothing_lost()
                    rig.give_back(work)
                    rig.run()
                    self.assertEqual(rig.where(work)["on"], ["Main"])
                    rig.nothing_lost()

    def test_the_giver_in_the_middle_of_a_lend(self):
        """The folder is from when the lend was sent and not answered; the Laptop took it since. The move is offered
        again, the Laptop answers "took" again, and the record on its way goes (§6.11 step 3, the code review's F4)."""
        for provider in APPS:
            for what in ("data", "database"):
                with self.subTest(provider=provider, what=what):
                    rig, main, laptop, work = self.two_macs(provider)
                    rig.lend(work, laptop)
                    self.assertEqual(main.move_state(work), "sent")
                    saved = main.copy()
                    rig.run()
                    self.put_back(main, saved, what)
                    self.assertEqual(main.move_state(work), "sent" if what == "data" else "took")
                    rig.live(protocol.HEARTBEAT + 60, step=60)      # the Laptop's next ctl answers it
                    self.assertEqual((main.move_state(work), self.records(main, "link-out-")), ("took", []))
                    self.assertEqual(rig.where(work)["on"], ["Laptop"])
                    rig.nothing_lost()

    def test_the_giver_from_before_its_link_out(self):
        """The second review's N31 (§0A A11, A14): the folder is from just before the lend wrote its `link-out`, and the
        Laptop has not answered yet. The item has the first 16 hex of what was sent, the row's record is that very
        sign-in: the `link-out` is written again from it (`rebuilt`), the move is offered again, and the Laptop takes
        it."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                copies = []
                main.at(before="vault:link-out-*", do=lambda: copies.append(main.copy()))
                laptop.sleep()
                rig.lend(work, laptop)
                self.put_back(main, copies[0])
                out = main.engine.vault.get(self.records(main, "link-out-")[0].removesuffix(".dpapi"))
                self.assertEqual((out["rebuilt"], main.move_state(work), main.record(work)), (True, "sent", None))
                laptop.wake()
                rig.live(protocol.HEARTBEAT + 60, step=60)
                self.assertEqual((rig.where(work)["on"], main.move_state(work)), (["Laptop"], "took"))
                rig.nothing_lost()

    def test_both_put_back_the_receiver_answers_took_again(self):
        """The code review's F4, the restore's half: the Laptop's database from before the lend, beside today's vault,
        and the Main Mac's folder from before the answer. The Main Mac offers the move again; the Laptop's database has
        it back as `took` from the item, so it says "took" again, and the Main Mac's copy goes: never two."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                before = laptop.copy()
                rig.lend(work, laptop)
                mid = main.copy()
                rig.run()
                self.put_back(laptop, before, "database")
                self.assertEqual(laptop.move_state(work), "took")
                self.put_back(main, mid)
                rig.live(protocol.HEARTBEAT + 60, step=60)
                self.assertEqual((main.move_state(work), self.records(main, "link-out-")), ("took", []))
                self.assertEqual(rig.where(work)["on"], ["Laptop"])

    def test_the_receiver_from_before_its_give_back(self):
        """The Laptop's folder from when it had Work, put back after it gave Work back: the item of a Linked Mac names all
        it holds, so its copy goes (`away`). Lent again, Work works there again."""
        for provider in APPS:
            for what in ("data", "database"):
                with self.subTest(provider=provider, what=what):
                    rig, main, laptop, work = self.two_macs(provider)
                    rig.lend(work, laptop)
                    rig.run()
                    saved = laptop.copy()
                    rig.give_back(work)
                    rig.run()
                    self.put_back(laptop, saved, what)
                    self.assertTrue(is_frozen(laptop.account(work)))
                    self.assertIsNone(laptop.record(work))
                    self.assertEqual(self.told(laptop), [{"mac": "Laptop", "labels": ["work"], "other": "Main"}]
                                     if what == "data" else [])
                    rig.run()
                    self.assertEqual(rig.where(work)["on"], ["Main"])
                    rig.nothing_lost()
                    rig.lend(work, laptop)
                    rig.run()
                    self.assertEqual(rig.where(work)["on"], ["Laptop"])
                    rig.nothing_lost()

    def test_the_giver_from_before_the_give_back(self):
        """The Main Mac's folder from when Work was lent, put back after it came back. With today's vault beside the
        database the sign-in is the one that came back (its epoch says so): nothing asks. The whole folder has no
        sign-in of Work at all, and the newer one went with the folder it replaced: Work asks for a sign-in, and no
        copy of the old one comes back."""
        for provider in APPS:
            for what in ("database", "data"):
                with self.subTest(provider=provider, what=what):
                    rig, main, laptop, work = self.two_macs(provider)
                    rig.lend(work, laptop)
                    rig.run()
                    saved = main.copy()
                    rig.give_back(work)
                    rig.run()
                    if what == "data":
                        rig.may_lose(work)
                    self.put_back(main, saved, what)
                    rig.run()
                    if what == "database":
                        self.assertEqual((rig.where(work)["on"], main.asks()), (["Main"], set()))
                        rig.nothing_lost()
                    else:
                        row = main.account(work)
                        self.assertEqual((is_frozen(row), main.record(work)), (False, None))
                        self.assertIn((provider, work.identity), main.asks())
                        self.assertEqual(rig.where(work)["on"], [])
                        rig.nothing_lost(work)

    def test_a_folder_from_before_the_link(self):
        """§0A A23 point 1, A24 point 7: the Main Mac's folder from before it was linked, whose database knows no Laptop,
        while the item says the Laptop has Work. The Laptop comes back as a peer from the item, Work goes from here,
        and the two go on: given back, Work works here again."""
        for provider in APPS:
            with self.subTest(provider=provider):
                before = []
                rig, main, laptop, work = self.two_macs(provider, before_the_link=before)
                rig.lend(work, laptop)
                rig.run()
                self.put_back(main, before[0])
                self.assertEqual((main.link.store.role(), [peer["mac"] for peer in main.link.store.peers()]),
                                 ("main", [laptop.id]))
                self.assertTrue(is_frozen(main.account(work)))
                self.assertEqual(self.told(main), [{"mac": "Main", "labels": ["work"], "other": "Laptop"}])
                rig.run()
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                rig.give_back(work)
                rig.run()
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()

    def test_twice_and_while_the_other_mac_is_off(self):
        """The same folder put back twice, the first time while the Laptop is off: the restore asks nobody, and the
        second one ends the same."""
        rig, main, laptop, work = self.two_macs("claude_cli")
        saved = main.copy()
        rig.lend(work, laptop)
        rig.run()
        laptop.stop()
        self.put_back(main, saved)
        rig.run()
        self.assertTrue(is_frozen(main.account(work)))
        laptop.start()
        rig.run()
        self.put_back(main, saved)
        rig.run()
        self.assertEqual((is_frozen(main.account(work)), main.record(work)), (True, None))
        self.assertEqual(len(self.told(main)), 1)       # each start has its own service, and tells it once
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        rig.give_back(work)
        rig.run()
        self.assertEqual(rig.where(work)["on"], ["Main"])
        rig.nothing_lost()

    def test_the_only_copy_was_on_its_way(self):
        """The second review's N9 (§0A A10 point 9): the folder is from when Work was on its way out, its sign-in only in
        the `link-out`. The Laptop refused it and it came back; the newer folder is gone. It comes back from there, and
        the move ends `returned`, not given away. (Claude Code: a Codex sign-in isn't refused by R4b's look alone.)"""
        rig, work, _there = self.scene("claude_cli", "on its way")
        main = rig["Main"]
        main.start()
        self.assertEqual((is_frozen(main.account(work)), rig.where(work)["on"]), (False, ["Main"]))
        self.assertEqual((self.records(main, "link-out-"), main.move_state(work)), ([], "returned"))
        rig.run()
        rig.nothing_lost()


class TakeTests(RestoreTestCase):
    """§0A A10: the folder of the Mac that takes, copied between R4b and R5 of a take that the item counts."""

    def mid_take(self, provider):
        rig, main, laptop, work = self.two_macs(provider)
        copies = []
        laptop.at("vault:link-in-" + "?" * 32, lambda: copies.append(laptop.copy()), nth=None)
        rig.lend(work, laptop)
        rig.run()
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        self.put_back(laptop, copies[-1])
        return rig, main, laptop, work

    def test_its_sign_in_is_kept_and_placed(self):
        """Its only copy is in the `link-in`: it is kept, and the first pass places it."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, _main, laptop, work = self.mid_take(provider)
                laptop.tick()
                rig.run()
                self.assertEqual((rig.where(work)["on"], laptop.move_state(work)), (["Laptop"], "took"))
                rig.nothing_lost()

    def test_its_sign_in_is_placed_before_any_pass(self):
        """§6.11: it goes through R5 up to its transaction during the restore (Moves.place_restored), so the account
        works from the first moment."""
        rig, _main, laptop, work = self.mid_take("claude_cli")
        self.assertEqual((rig.where(work)["on"], laptop.move_state(work)), (["Laptop"], "took"))


class CrashTests(RestoreTestCase):
    def test_a_crash_at_every_step_of_a_restore(self):
        """The start that puts the folder right, cut short after any step or before one, also by a power cut: the next
        start does it all again, and nothing is lost."""
        def then(rig, _last):
            rig.run()
            self.assertEqual(rig.where(kept["work"])["on"], [kept["there"]])
            rig.nothing_lost()

        def make(provider, name):
            rig, kept["work"], kept["there"] = self.scene(provider, name)
            return rig

        kept, start = {}, (lambda rig: rig["Main"].start())
        for provider, name in [(app, name) for app in APPS for name in ("before a lend", "before the link")] + [
                ("claude_cli", "on its way")]:
            for power in (False, True):
                with self.subTest(provider=provider, scene=name, power=power):
                    self.assertGreater(crash_everywhere(lambda: make(provider, name), start, then, meanwhile=(False,),
                                                        power=power), 3)


class SourceTests(RestoreTestCase):
    """§6.11 step 1: a `here` row without a record gets one from a `link-out` only when that is this holding's sign-in
    (§0A A31 point 5). The rest is as a start after a put-back finds it."""

    @staticmethod
    def vault(mac):
        return mac.paths.data_dir / "vault"

    def test_a_leftover_of_a_give_that_was_taken_stays_out(self):
        """Work was lent to the Laptop, which renewed it, and came back; a crash had left that lend's `link-out` behind.
        The folder from then, put back, has lost Work's record (made by hand while AccountDeck is stopped). Its link row
        has the item's epoch, so the row is `here`. The leftover isn't from this holding: its own epoch is below the
        item's. It stays out, though it is the newest give, and Work asks. "second": a lend after a give back, whose
        sign-in carries the epoch before it. "first": the account's first lend, whose sign-in has no epoch of its own
        and goes by the link row (A31 point 5, worded anew at 17:28)."""
        for provider, lend in [(app, lend) for app in APPS for lend in ("second", "first")]:
            with self.subTest(provider=provider, lend=lend):
                rig, main, laptop, work = self.two_macs(provider)
                other = main.add(provider, OTHER)
                if lend == "second":
                    rig.lend(work, laptop)
                    rig.run()
                    rig.give_back(work)
                    rig.run()
                taken = rig.lend(work, laptop)["move"]
                name, left = moves_module.OUT + taken + VAULT_SUFFIX, []
                main.at(before=f"vault:{moves_module.OUT}{taken} deleted",
                        do=lambda: left.append((self.vault(main) / name).read_bytes()))
                rig.run()
                session = laptop.session("codex" if provider == "codex" else "terminal")
                session.renew()                 # Claude Code's take renewed it already, Codex's doesn't
                session.end()
                laptop.tick()
                rig.give_back(work)
                rig.run()
                key, saved = main.account(work)["id"], main.copy()
                rig.lend(other, laptop)
                rig.run()
                main.stop()
                main.put_back(saved)
                for gone in (key, moves_module.EPOCH + key):
                    (self.vault(main) / (gone + VAULT_SUFFIX)).unlink(missing_ok=True)
                (self.vault(main) / name).write_bytes(left[0])
                rig.take_stock()
                main.start()
                self.assertEqual((main.record(work) is None, (provider, work.identity) in main.asks()), (True, True))
                rig.nothing_lost(work)

    def test_a_declined_offer_made_again_comes_back(self):
        """A restore offered Work again (M3, `sent` in the folder), the Laptop declined it, and the Main Mac holds Work
        at M3's epoch since (§6.11 step 3). A copy taken in the middle of that decline, before Work's record was back,
        put back: the row is `here` without a record, and M3's `link-out` is this holding's sign-in, though it carries
        the epoch before M3. It comes back (A31 point 5's third case). Claude Code, declined as "unverified": the Laptop
        couldn't reach Claude, which leaves the sign-in as it is. Air takes what puts the item ahead of each copy. Needs
        reports/P3-restore.md's ask 3 (Moves._close: the declined sign-in is this Mac's at M3's epoch)."""
        provider = "claude_cli"
        rig, main, laptop, work = self.two_macs(provider)
        other, spare = main.add(provider, OTHER), main.add("codex", OTHER)
        air = rig.mac("Air")
        rig.link(main, air)
        for mac in (main, air):
            mac.tick()
        rig.run()
        rig.lend(work, laptop)
        rig.run()
        rig.give_back(work)
        rig.run()
        laptop.sleep()
        offered = rig.lend(work, laptop)["move"]
        rig.run()
        saved = main.copy()
        rig.lend(other, air)
        rig.run()
        rig.authority.refuse(work.identity, "Laptop", step="unreachable")
        self.put_back(main, saved)                  # it offers M3 again
        copies, key = [], main.account(work)["id"]
        main.at(before=f"vault:{key}", do=lambda: copies.append(main.copy()))
        laptop.wake()
        rig.run()
        move = next(one for one in main.tables().moves if one["id"] == offered)
        link = main.link.store.account(provider, work.identity)
        self.assertEqual((move["state"], link["holder"], link["epoch"]), ("returned", main.id, move["epoch"]))
        rig.lend(spare, air)
        rig.run()
        self.put_back(main, copies[0])
        self.assertEqual(moves_module._fingerprint(provider, main.record(work)), move["fingerprint"])
        self.assertEqual((rig.where(work)["on"], main.move_state(work)), (["Main"], "returned"))
        rig.nothing_lost()


class LostTests(RestoreTestCase):
    """§0A A33 (P8-3): only the Laptop's database put back by hand, beside today's vault. The take's record has no row
    there, and its sign-in carries the item's epoch: it is this holding's, and gets its row back with its own key. The
    real LinkService, which keeps what the restore answers (`told`)."""
    service = LinkService

    def taken(self, provider, *, in_use):
        """(rig, Main, Laptop, Work, the Laptop from before it took Work): Work lent and taken. With `in_use` the
        Laptop's app is on Work; otherwise on Solo, an account of its own."""
        rig, main, laptop, work = self.two_macs(provider)
        if not in_use:
            laptop.add(provider, SOLO, live=True)
            settle(rig)
        before = laptop.copy()
        rig.lend(work, laptop)
        settle(rig)
        if not in_use:
            laptop.use(SOLO)
            settle(rig)
        return rig, main, laptop, work, before

    def kept(self, rig, main, laptop, work, key):
        """Work is on the Laptop, in the row of the take's record (`key`), its link row says so, and nobody asks; then
        five minutes go by with the rig's check at every turn, and nothing is lost or left over."""
        row, link = laptop.account(work) or {}, laptop.link.store.account(work.provider, work.identity) or {}
        self.assertEqual((row.get("id"), row.get("owner"), link.get("holder"), laptop.link.told),
                         (key, "v2", laptop.id, {"away": [], "signin": [], "other": None}))
        settle(rig)
        rig.live(300, step=60)
        settle(rig)
        self.assertEqual((rig.where(work)["on"], main.asks(), laptop.asks()), (["Laptop"], set(), set()))
        rig.nothing_lost()

    def test_from_before_the_take_the_app_on_another_account(self):
        """P8-3's loss: nothing uses the record, and the Main Mac asked for a sign-in of Work while its only working
        one lay in the Laptop's vault."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work, before = self.taken(provider, in_use=False)
                key = laptop.account(work)["id"]
                self.put_back(laptop, before, "database")
                self.kept(rig, main, laptop, work, key)

    def test_from_before_the_take_the_app_on_it(self):
        """The start saved the app's login of Work as a new account, which went back to the Main Mac, and the record
        stayed behind without a row: used up (Claude Code), or the very login the Main Mac then used (Codex)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work, before = self.taken(provider, in_use=True)
                key = laptop.account(work)["id"]
                self.put_back(laptop, before, "database")
                self.kept(rig, main, laptop, work, key)

    def test_from_between_r4b_and_r5(self):
        """The database from when the Laptop had proved Work and not yet taken it; R7 has deleted the `link-in` since.
        The move, `taking` there, is `took` again (step 4)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                copies = []
                laptop.at("vault:link-in-" + "?" * 32, lambda: copies.append(laptop.copy()) if not copies else None,
                          nth=None)
                rig.lend(work, laptop)
                settle(rig)
                key = laptop.account(work)["id"]
                self.put_back(laptop, copies[0], "database")
                self.assertEqual(laptop.move_state(work), "took")
                self.kept(rig, main, laptop, work, key)

    def test_on_the_main_mac_an_account_that_waits_for_the_owner(self):
        """The Main Mac's database from before the merge plan gave it Solo, the Laptop's own, which waits for the owner
        there (`link_accept_new`, on by default). Solo gets its row back, and waits again: a restore accepts nothing for
        the owner. (Without its row Solo was gone from the Main Mac's list, its record left in the vault.)"""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig = self.rig(moves=Moves)
                main, laptop = rig.mac("Main"), rig.mac("Laptop")
                main.add(provider, HOME, live=True)
                solo = laptop.add(provider, SOLO)
                rig.link(main, laptop, review=True)
                for mac in (main, laptop):
                    mac.tick()
                rig.run()
                rig.live(SETTLE)
                before = main.copy()
                merge.confirm(laptop.link, laptop.engine.snapshot()["link"]["merge"]["rows"])
                rig.live(SETTLE + 90)
                ref = protocol.account_ref(provider, solo.identity)
                key = main.engine.store.find(provider, solo.identity)["id"]
                self.assertTrue(main.link.keyring.load_ledger().held[ref].waits)
                self.put_back(main, before, "database")       # a new engine, with its own store
                row = main.engine.store.find(provider, solo.identity) or {"flags": {}}
                self.assertEqual((row.get("id"), row.get("owner"), (row["flags"].get(moves_module.BROUGHT) or {}).get(
                    "accepted", "no mark")), (key, "v2", None))
                rig.live(120, step=60)
                self.assertTrue(main.link.keyring.load_ledger().held[ref].waits)
                self.assertEqual((rig.where(solo)["on"], main.asks()), (["Main"], set()))
                rig.nothing_lost()


class MergeTests(RestoreTestCase):
    """A Linked Mac's folder put back while its merge plan runs (§7.4; P3-merge.md, "What no test can catch")."""
    service = LinkService                   # the real one: the rig's leaves out the state, which shows the plan

    @staticmethod
    def plan(mac):
        return mac.engine.snapshot()["link"]["merge"]

    def merging(self, provider, *, live=False):
        """(rig, Laptop, the Laptop's own Work, its Solo, its Other or None): the Laptop came with its own Work, which
        the Main Mac has too (rule 1: put away here), and Solo (rule 2: it goes to the Main Mac); with `live` also
        Other, the login its app is on (rule 2 as well). Its plan waits for the owner."""
        rig = self.rig(moves=Moves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add(provider, HOME, live=True)
        main.add(provider, WORK)
        work, solo = laptop.add(provider, WORK), laptop.add(provider, SOLO)
        other = laptop.add(provider, OTHER, live=True) if live else None
        rig.link(main, laptop, review=True)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        rig.live(SETTLE)
        return rig, laptop, work, solo, other

    def test_a_database_put_back_while_the_merge_plan_runs(self):
        """The database from right after the confirm, put back once the plan is done. The plan goes on (`running`) and
        ends; Work, nobody's here (`retired`, not `signin`), asks for nothing, and Solo stays on the Main Mac."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, laptop, work, solo, _other = self.merging(provider)
                merge.confirm(laptop.link, self.plan(laptop)["rows"])
                saved = laptop.copy()
                rig.live(SETTLE + 90)
                self.assertEqual(self.plan(laptop)["state"], "done")
                self.put_back(laptop, saved, "database")
                self.assertEqual(self.plan(laptop)["state"], "running")
                rig.live(SETTLE + 60)
                self.assertEqual((self.plan(laptop)["state"], laptop.asks()), ("done", set()))
                self.assertEqual(([place.partition(":")[0] for place in rig.where(work)["put away"]],
                                  rig.where(solo)["on"]), (["Laptop"], ["Main"]))
                rig.nothing_lost()

    def test_the_whole_folder_put_back_right_after_the_confirm(self):
        """The data folder from before the confirm, put back right after K3 made Solo and Other `adopted` here at new
        epochs, before K4 gave them. The price that §0A A31 point 2 accepts: the copy's sign-ins have no such epoch, so
        they are `old` and go, as the item can't tell them from ones another Mac has. Solo asks for a sign-in, and the
        restore's answer names it; Other, the login the app is on, is saved again at once and isn't named. Work, still
        `unmerged` as in the copy, keeps its own: no other usable row has a sign-in. The plan is asked again and
        ends."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, laptop, work, solo, other = self.merging(provider, live=True)
                saved = laptop.copy()
                merge.confirm(laptop.link, self.plan(laptop)["rows"])
                rig.may_lose(solo)
                self.put_back(laptop, saved)
                self.assertEqual((self.plan(laptop)["state"], laptop.link.told["signin"], laptop.asks()),
                                 ("ready", [laptop.account(solo)["label"]], {(provider, solo.identity)}))
                self.assertEqual({row["email"] for row in laptop.engine.store.accounts()
                                  if not is_frozen(row) and laptop.record(row["email"]) is not None}, {WORK, OTHER})
                self.assertEqual((rig.where(work)["on"], rig.where(other)["on"]), (["Laptop"], ["Laptop"]))
                merge.confirm(laptop.link, self.plan(laptop)["rows"])
                rig.live(SETTLE + 60)
                self.assertEqual((self.plan(laptop)["state"], rig.where(other)["on"]), ("done", ["Main"]))
                rig.nothing_lost(solo)

    def test_a_folder_from_before_the_link_after_a_sign_in_by_hand(self):
        """§0A A31 point 2's walk. The Laptop came with Work; K3 adopted it and K4 gave it to the Main Mac. Then the
        owner signed in to Work by hand on the Laptop, and `adopt` holds that sign-in as `adopted` at a new epoch, the
        mark K3 wrote. The folder from before the link, put back: its sign-in is the one the Main Mac took, and no
        usable Work on the Laptop has it. While the app is on the login typed by hand, that saves Work again at once;
        once the owner has signed in to Other by hand too, Work asks for a sign-in here and the restore's answer names
        it."""
        for provider, then in [(app, then) for app in APPS for then in ("work", "other")]:
            with self.subTest(provider=provider, the_app_is_on=then):
                rig = self.rig(moves=Moves)
                main, laptop = rig.mac("Main"), rig.mac("Laptop")
                main.add(provider, HOME, live=True)
                work = laptop.add(provider, WORK)
                before = laptop.copy()
                rig.link(main, laptop)
                for mac in (main, laptop):
                    mac.tick()
                rig.run()
                rig.live(SETTLE + 90)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                given = {move["fingerprint"] for move in laptop.tables().moves if move["identity"] == work.identity}
                typed = laptop.type_login(provider, WORK)
                laptop.tick()
                if then == "other":
                    laptop.type_login(provider, OTHER)
                    laptop.tick()
                self.put_back(laptop, before)
                record = laptop.record(work)
                self.assertNotIn(record and moves_module._fingerprint(provider, record), given)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                if then == "work":
                    self.assertEqual((rig.where(typed)["on"], laptop.link.told["signin"]), (["Laptop"], []))
                    rig.nothing_lost()
                else:                   # the copy doesn't have what was typed, and the Main Mac has Work
                    self.assertEqual((record is None, laptop.link.told["signin"]),
                                     (True, [laptop.account(work)["label"]]))
                    rig.nothing_lost(typed)


class UseThemHereTests(RestoreTestCase):
    def test_c2_puts_rows_and_numbers_right_and_says_nothing(self):
        """`restore.put_right`, which Use Them Here's C2 calls on a copied Mac (§6.11), here on a folder from before a lend:
        the row goes as the item says and `ledger` is the item's, while nothing is told, no move is written and no
        barrier runs (C3 and C4 follow it there)."""
        class C2(Moves):
            def restore(self, standing):
                self.answer = restore.put_right(self, standing)
                return self.answer

        rig, main, laptop, work = self.two_macs("claude_cli", moves=C2)
        saved = main.copy()
        rig.lend(work, laptop)
        rig.run()
        moves = main.tables().moves
        self.put_back(main, saved)
        self.assertEqual(main.link.moves.answer, {"away": ["work"], "signin": [], "other": "Laptop"})
        self.assertEqual((is_frozen(main.account(work)), main.record(work), self.told(main)), (True, None, []))
        keyring = main.link.keyring
        self.assertEqual((main.link.store.ledger(), keyring.stamped()), (keyring.load_ledger().ledger, False))
        self.assertEqual(len(main.tables().moves), len(moves) - 1)      # the folder's own, from before the lend
        self.assertEqual(rig.where(work)["on"], ["Laptop"])


class EndTests(RestoreTestCase):
    def test_after_the_end_of_a_link(self):
        """§6.11 and §0A A30: a folder from before this Mac's link ended. Work came back before the end and stays here
        with its sign-in; Home was never lent. The Mac ends standalone, without keys, with the stamp of the number the
        item and the database share, so that nothing asks for a sign-in it doesn't need."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                rig.lend(work, laptop)
                rig.run()
                rig.give_back(work)
                rig.run()
                saved = main.copy()
                main.link.keyring.forget(main.link.store)
                laptop.stop()
                self.put_back(main, saved)
                keyring = main.link.keyring
                self.assertEqual((main.link.store.role(), keyring.load(), keyring.stamped()), ("standalone", None, True))
                self.assertEqual(keyring.load_ledger().ledger, main.link.store.ledger())
                self.assertEqual((main.asks(), rig.where(work)["on"]), (set(), ["Main"]))
                self.assertEqual([self.records(main, "link-" + kind) for kind in ("out", "in", "retired", "otk")],
                                 [[]] * 4)
                rig.nothing_lost()

    def test_after_the_end_with_a_sign_in_that_was_lent(self):
        """Lent when the link ended: nobody is known to hold it. The folder's copy goes, and the row asks for a sign-in
        (`v2`, X3), as nothing could ever unfreeze it."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                saved = main.copy()
                rig.lend(work, laptop)
                rig.run()
                main.link.keyring.forget(main.link.store)
                self.put_back(main, saved)
                self.assertEqual((is_frozen(main.account(work)), main.record(work)), (False, None))
                self.assertIn((provider, work.identity), main.asks())
                self.assertEqual(rig.where(work)["on"], ["Laptop"])


class VaultOnlyTests(RestoreTestCase):
    """What only the vault still knows (§6.11; §0A A29 point 4): a `link-out` whose move neither the database nor the
    item knows, as a lend cut short in `freezing` leaves it beside a database put back by AccountDeck itself."""

    @staticmethod
    def plant(mac, who, record, to):
        name = os.urandom(16).hex()
        row = mac.account(who)
        mac.engine.vault.put("link-out-" + name, {
            "v": 1, "move": name, "record": record, "rebuilt": False, "kind": "lend", "provider": who.provider,
            "identity": who.identity, "main_id": row and row["id"], "receiver": to.id, "epoch": 0, "fingerprint": None,
            "spent": [], "swap_for": None})
        return name

    def test_a_leftover_beside_its_sign_in_goes_and_nothing_is_put_away(self):
        """Its account is usable here with a record, or the item has it in `out`: the `link-out` is deleted, and nothing
        is put away (§0A A29 point 4)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                record = main.record(work)
                self.plant(main, work, record, laptop)
                main.restart()
                self.assertEqual((self.records(main, "link-out-"), self.records(main, "link-retired-")), ([], []))
                self.assertEqual(main.record(work), record)
                main.tick()                                 # whom Codex uses here is known once a tick has looked
                rig.run()
                self.assertIn("move", rig.lend(work, laptop))
                rig.run()
                self.plant(main, work, record, laptop)
                main.restart()
                self.assertEqual((self.records(main, "link-out-"), self.records(main, "link-retired-")), ([], []))
                self.assertEqual((is_frozen(main.account(work)), rig.where(work)["on"]), (True, ["Laptop"]))
                rig.run()
                rig.nothing_lost()

    def test_a_leftover_beside_a_usable_row_without_its_sign_in(self):
        """The second review's N34 point 3: the database is from before a lend that had frozen the row, written its
        `link-out` and deleted the record; a move in `freezing` doesn't raise `ledger`, so no restore runs. The sign-in
        goes back into its row, and the `link-out` goes."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                record = main.record(work)
                self.plant(main, work, record, laptop)
                main.engine.vault.remove(main.account(work)["id"])
                main.restart()
                self.assertEqual((main.record(work), self.records(main, "link-out-")), (record, []))
                self.assertEqual((is_frozen(main.account(work)), rig.where(work)["on"]), (False, ["Main"]))
                rig.nothing_lost()

    def test_a_leftover_whose_account_has_no_row(self):
        """The database put back is from before the account was added: it gets its row back, `v2`, with that sign-in,
        and the `link-out` goes."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, _work = self.two_macs(provider)
                saved = main.copy()
                other = main.add(provider, OTHER)
                record = main.record(other)
                self.plant(main, other, record, laptop)
                main.engine.vault.remove(main.account(other)["id"])
                self.put_back(main, saved, "database")
                row = main.account(other)
                self.assertEqual((row["owner"], main.record(other)), ("v2", record))
                self.assertEqual(self.records(main, "link-out-"), [])
                self.assertEqual(rig.where(other)["on"], ["Main"])
                rig.nothing_lost()


if __name__ == "__main__":
    unittest.main()
