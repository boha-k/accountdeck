"""A data folder put back from a copy, and what only the vault still knows (SPEC §6.11; link/restore.py), on made-up
Macs (tests/link_rig.py) with the real moves. The two promises are the rig's own check, all along: no two Macs can use a
sign-in, never an older one once a newer exists, and nothing AccountDeck does by itself loses the only one that works."""
from tests.link_rig import RigTestCase, crash_everywhere    # first: it turns safe mode on

from dataclasses import replace
import os
from types import SimpleNamespace as Fake
import unittest
from unittest import mock

from accountdeck.config import SafetyViolation
from accountdeck.core import VAULT_SUFFIX, DeckError, Store, is_frozen
from accountdeck.engine import Engine
from accountdeck.link import copied, merge, moves as moves_module, protocol, restore
from accountdeck.link.service import LinkService
from accountdeck.platform.keychain import KeychainError
from accountdeck.providers import codex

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

    def declined(self, provider, when):
        """(rig, Main, Work, M3): a restore offered Work again (M3, `sent` in the folder), the Laptop declined it, and
        the Main Mac holds Work at M3's epoch since (§6.11 step 3). A copy made inside that decline (Moves._close),
        `when` "before" or "after" Work's record was back, is put back after another step. Declined so that the sign-in
        stays as it is: Claude Code's "unverified" (the Laptop couldn't reach Claude), a refused Codex look
        (`unusable`). Air takes what puts the item ahead of each copy (the second code review's R2-1)."""
        rig, main, laptop, work = self.two_macs(provider)
        other, spare = main.add(provider, OTHER), main.add("codex" if provider == "claude_cli" else "claude_cli", OTHER)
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
        rig.authority.refuse(work.identity, "Laptop", step="unreachable" if provider == "claude_cli" else "refused")
        self.put_back(main, saved)                  # it offers M3 again
        copies, key = [], main.account(work)["id"]
        main.at(**{when: f"vault:{key}"}, do=lambda: copies.append(main.copy()))
        laptop.wake()
        rig.run()
        move = next(one for one in main.tables().moves if one["id"] == offered)
        link = main.link.store.account(provider, work.identity)
        self.assertEqual((move["state"], link["holder"], link["epoch"]), ("returned", main.id, move["epoch"]))
        rig.lend(spare, air)
        rig.run()
        self.put_back(main, copies[0])
        return rig, main, work, move

    def held_at_the_moves_epoch(self, rig, main, work, move):
        """Work on the Main Mac with M3's sign-in, its link row and the ledger item saying this Mac holds it at M3's
        epoch, and nothing asking; so also ten minutes on, with the rig's check at every turn."""
        provider, ref = work.provider, protocol.account_ref(work.provider, work.identity)
        for _ in range(2):
            link, item = main.link.store.account(provider, work.identity), main.link.keyring.load_ledger()
            epoch = move["epoch"]
            self.assertEqual((moves_module._fingerprint(provider, main.record(work)), link["holder"], link["status"],
                              link["epoch"], getattr(item.held.get(ref), "epoch", None), ref in item.out,
                              rig.where(work)["on"], main.asks()),
                             (move["fingerprint"], main.id, "held", epoch, epoch, False, ["Main"], set()))
            rig.live(600)
        rig.nothing_lost()

    def test_a_declined_offer_made_again_comes_back(self):
        """The copy from before Work's record was back: the row is `here` without a record, and M3's `link-out` is this
        holding's sign-in, though it carries the epoch before M3. It comes back (A31 point 5's third case). The folder's
        link row says "the Laptop has it" at M3's epoch, which the decline left as it was: step 4 writes it from the
        item, or within minutes Work went `signin`, the item said it was nobody's, and the Main Mac asked for a sign-in
        of Work while the working one was in its row (R2-1, the restore's half). Claude Code."""
        rig, main, work, move = self.declined("claude_cli", "before")
        self.assertEqual(main.move_state(work), "returned")
        self.held_at_the_moves_epoch(rig, main, work, move)

    def test_a_copy_from_inside_the_decline_the_other_windows(self):
        """R2-1's other three windows: Claude Code after the record was back, and Codex before and after. They need the
        moves engineer's half of R2-1 too (`b4acd9f`): Moves._close writes M3's epoch beside the sign-in before the
        record, as _fill does. Before it, the copy had the record with the epoch before M3, the row read `old`, and step
        1 dropped the only copy."""
        for provider, when in (("claude_cli", "after"), ("codex", "before"), ("codex", "after")):
            with self.subTest(provider=provider, when=when):
                self.held_at_the_moves_epoch(*self.declined(provider, when))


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

    def test_after_the_end_of_the_link(self):
        """§0A A33 point 2: the same after the Laptop's link ended, the app on Work or on Solo. No `link-out` gives a
        sign-in then (§0A A30), and no link row is written: Work is the Laptop's own, `v2`, in the row of the take's
        record, on a Mac on its own, and nothing asks. With the app on Work the start saves no second row of it."""
        for provider in APPS:
            for in_use in (False, True):
                with self.subTest(provider=provider, in_use=in_use):
                    rig, main, laptop, work, before = self.taken(provider, in_use=in_use)
                    key = laptop.account(work)["id"]
                    laptop.link.keyring.forget(laptop.link.store)       # as EndTests ends a link
                    self.put_back(laptop, before, "database")
                    store = laptop.engine.store
                    row = store.find(provider, work.identity) or {}
                    link = laptop.link.store
                    self.assertEqual((row.get("id"), row.get("owner"), link.role(), link.account(
                        provider, work.identity), laptop.asks()), (key, "v2", "standalone", None, set()))
                    self.assertEqual(laptop.engine.vault.account_keys() - {one["id"] for one in store.accounts()},
                                     set())                 # no record of Work is left without a row
                    settle(rig)
                    rig.live(300, step=60)
                    settle(rig)
                    self.assertEqual((rig.where(work)["on"], laptop.asks()), (["Laptop"], set()))
                    rig.nothing_lost()

    def test_on_the_main_mac_an_account_that_waits_for_the_owner(self):
        """The Main Mac's database from before the merge plan gave it Solo, the Laptop's own, which waits for the owner
        there (`link_accept_new`, on by default). Solo gets its row back, and waits again: a restore accepts nothing for
        the owner. (Without its row Solo was gone from the Main Mac's list, its record left in the vault.) With `crash`
        AccountDeck ends right after the row is made (§0A A33 point 4): the next start's step 1 writes the mark."""
        for provider, crash in ((provider, crash) for provider in APPS for crash in (False, True)):
            with self.subTest(provider=provider, crash=crash):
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
                if crash:
                    main.stop()
                    main.put_back(before, "database")
                    made, real = [], Store.adopt_account

                    def adopt(store, *args, **fields):
                        made.append(args[0])
                        return real(store, *args, **fields)
                    with mock.patch.object(Store, "adopt_account", adopt), main.crash(
                            after="db:accounts", when=lambda: bool(made)):
                        main.start()
                    self.assertEqual(made, [key])
                    main.start()
                else:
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

    def test_a_folder_from_before_k4_puts_nothing_away(self):
        """§0A A33 point 5 stays for a row without the mark (A46 point 3). The data folder from right after the confirm,
        put back once K4 has put the Laptop's own Work away, as the Main Mac has one that works: K4's `link-retired`
        went with the folder. Step 1 takes Work's row out of use, and its sign-in goes with it, as before: nothing puts
        it away again, and the plan ends."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, laptop, work, _solo, _other = self.merging(provider)
                merge.confirm(laptop.link, self.plan(laptop)["rows"])
                saved = laptop.copy()
                rig.live(SETTLE + 90)
                self.assertEqual((self.plan(laptop)["state"], len(laptop.link.moves._ids("link-retired-"))),
                                 ("done", 1))
                self.put_back(laptop, saved)
                self.assertEqual((laptop.link.moves._ids("link-retired-"), laptop.record(work)), ([], None))
                rig.live(SETTLE + 60)
                self.assertEqual((self.plan(laptop)["state"], laptop.link.moves._ids("link-retired-"), laptop.asks()),
                                 ("done", [], set()))
                self.assertTrue(rig.where(work)["lost"])
                rig.nothing_lost()          # the Main Mac's sign-in of Work works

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

    def test_a_row_that_r5_had_only_begun_gets_its_email(self):
        """The Main Mac's database from R5's first moments, when the plan's give of Solo had made its frozen row there,
        without an e-mail yet. Put back, step 1 makes the row `v2` with its record, and takes the e-mail from the
        record: Claude Code's names it, and Codex's sign-in carries it (Codex.identity)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig = self.rig(moves=Moves)
                main, laptop = rig.mac("Main"), rig.mac("Laptop")
                main.add(provider, HOME, live=True)
                solo = laptop.add(provider, SOLO)
                rig.link(main, laptop)
                for mac in (main, laptop):
                    mac.tick()
                rig.run()
                row = main.engine.store.find(provider, solo.identity)
                self.assertEqual((row["owner"], row["email"]), ("moved", ""))
                before = main.copy()
                rig.live(SETTLE + 90)
                self.put_back(main, before, "database")
                row = main.engine.store.find(provider, solo.identity)
                self.assertEqual((row["owner"], row["email"], main.asks()), ("v2", SOLO, set()))
                rig.nothing_lost()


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


class UnlinkPutBackTests(RestoreTestCase):
    """§0A A40 point 8 (REVIEW-END-CODE F5): the Laptop's own sign-in of Work (S1) was put away at linking and its
    folder copied; at Unlink U4 brought S1 back, and then the copy was put back. The start finds the link ended. Only
    the put-away sign-in that the item's `held` names goes back into its row. That the item Unlink leaves doesn't name
    the one U4 brought back is a limit of 2.4 (§0A A40 point 8, A48 point 7). One that a delivery of T6 took to the
    Main Mac since the copy never comes back: it went when the Main Mac took it, so U4 can't have brought it back. The
    real LinkService."""
    service = LinkService

    def own(self, provider):
        """(rig, Main, Laptop, the Main Mac's Work, S1, a copy of the Laptop's folder while S1 is put away)."""
        rig, main, laptop, work = self.two_macs(provider)
        mine = laptop.add(provider, WORK)
        settle(rig)
        self.assertIn("move", laptop.link.moves.retire(provider, mine.identity))
        return rig, main, laptop, work, mine, laptop.copy()

    def unlink_and_put_back(self, rig, laptop, saved, work, *, named=True):
        """Unlink until the Laptop's link has ended, then its copy put back and AccountDeck started; answers the item as
        Unlink left it. With `named` the item's `held` of Work names the put-away one that U4 brought back, the newest,
        as an item that named it would; Unlink's doesn't (a limit of 2.4, §0A A40 point 8)."""
        provider, moves = work.provider, laptop.link.moves
        newest = (moves._put_aways().get((provider, work.identity)) or [(None, None)])[0][0]
        moves.unlink()
        settle(rig, 4)
        keyring, ref = laptop.link.keyring, protocol.account_ref(provider, work.identity)
        item = keyring.load_ledger()
        self.assertEqual((laptop.link.store.role(), item.main), ("standalone", None))
        if named and newest and ref in item.held:
            keyring._store_ledger(replace(item, held={**item.held, ref: replace(item.held[ref], move=newest)}))
        self.put_back(laptop, saved)
        settle(rig)
        return item

    def walks(self, *, named):
        """The reviewer's two walks: the Main Mac's own Work works (a30c), or is dead (a30d). S1 is back in the Laptop's
        row, which works and asks for nothing, and nothing is put away any more."""
        for provider, dead in ((provider, dead) for provider in APPS for dead in (False, True)):
            with self.subTest(provider=provider, dead=dead):
                rig, main, laptop, work, mine, saved = self.own(provider)
                if dead:
                    work.ended = "the provider ended it"
                    rig.may_lose(work)
                self.unlink_and_put_back(rig, laptop, saved, work, named=named)
                self.assertEqual((rig.where(mine)["on"], laptop.asks(), laptop.link.moves._ids("link-retired-")),
                                 (["Laptop"], set(), []))
                rig.live(300, step=60)
                settle(rig)
                self.assertEqual((rig.where(mine)["on"], laptop.asks()), (["Laptop"], set()))

    def test_what_u4_brought_back_comes_back(self):
        """Before, the Laptop asked for a sign-in of Work, and in a30d S1 had been the only one that worked."""
        self.walks(named=True)

    @unittest.expectedFailure       # a limit of 2.4 (§0A A40 point 8, A48 point 7): it waits for nothing
    def test_what_u4_brought_back_comes_back_with_the_item_unlink_leaves(self):
        self.walks(named=False)

    def test_one_a_delivery_took_since_never_comes_back(self):
        """After the copy the Main Mac's own Work dies, and T6 takes S1 there. Then Unlink, alone or after the owner
        signed in to Work by hand on the Laptop (S2), which rule 1 put away and U4 brought back: the item says `held`,
        `adopted`, as in the walks, and names S2's. S1 never comes back to the Laptop. It would be on two Macs (Codex),
        or the Laptop would go on with a used-up login while the Main Mac has the one that works (Claude Code)."""
        for provider, by_hand in ((provider, by_hand) for provider in APPS for by_hand in (False, True)):
            with self.subTest(provider=provider, by_hand=by_hand):
                rig, main, laptop, work, mine, saved = self.own(provider)
                work.ended = "the provider ended it"
                rig.may_lose(work)
                try:
                    main.renew(work, provider)          # the Main Mac finds out
                except DeckError:
                    pass
                for _ in range(6):
                    settle(rig)
                    if rig.where(mine)["on"] == ["Main"]:
                        break
                    rig.live(120, step=60)
                self.assertEqual((rig.where(mine)["on"], laptop.link.moves._ids("link-retired-")), (["Main"], []))
                if by_hand:
                    rig.live(60)
                    s2 = laptop.type_login(provider, WORK)
                    settle(rig)
                    rig.live(SETTLE)
                    settle(rig)
                    self.assertEqual(len(rig.where(s2)["put away"]), 1)
                item = self.unlink_and_put_back(rig, laptop, saved, work)
                ref = protocol.account_ref(provider, work.identity)
                self.assertEqual(getattr(item.held.get(ref), "status", None), "adopted" if by_hand else None)
                self.assertEqual((rig.where(mine)["on"], laptop.link.moves._ids("link-retired-")), (["Main"], []))
                self.assertIn((provider, work.identity), laptop.asks())

    def test_never_one_that_u4_doesn_t_bring_back(self):
        """Of the folder's put-away records only the one the item's `held` names, and only one of the row's account;
        never one with the mark of a copied Mac or `sent_to`, nor a Codex one that names another account."""
        rig = self.rig()
        for provider in APPS:
            work, login = rig.authority.sign_in(provider, WORK)
            _home, foreign = rig.authority.sign_in(provider, HOME)
            if provider == "claude_cli":
                login, foreign = login[0], foreign[0]
            identity = codex.identity_key(login) if provider == "codex" else work.identity
            row, name = {"provider": provider, "identity": identity}, os.urandom(16).hex()
            plain = {"v": 1, "move": name, "provider": provider, "identity": identity, "record": login}
            cases = {"named": (plain, name, login), "not named": (plain, None, None),
                     "another move": (plain, os.urandom(16).hex(), None),
                     "copied": ({**plain, "copied": True}, name, None),
                     "sent_to": ({**plain, "sent_to": "0" * 32}, name, None),
                     "another account": ({**plain, "identity": "someone-else"}, name, None)}
            if provider == "codex":
                cases["a login of another account"] = ({**plain, "record": foreign}, name, None)
            for case, (one, move, expected) in cases.items():
                with self.subTest(provider=provider, case=case):
                    found = restore._Restore.__new__(restore._Restore)
                    found.moves = Fake(_record={"link-retired-" + name: one}.get)
                    found.item = Fake(held={protocol.account_ref(provider, identity): Fake(move=move)})
                    self.assertEqual(found._named_put_away(row), expected)


class CameAlongTests(RestoreTestCase):
    """§0A A46 (P8-18): a restore puts away what came with a copied Mac; it doesn't delete it. The Air was set up from a
    copy of the Laptop, which had borrowed Work, and a session on the Air renewed Work's login before AccountDeck first
    started there (N41): the Laptop's is used up, and the Air has the only one that works. The Air joins, and J1 puts
    that login away; then its folder from before the join is put back. Step 1 puts it away again, as J1 did and under
    J1's name, before its row goes out of use. The real LinkService."""
    service = LinkService

    def air(self, provider):
        """(rig, Main, Laptop, Work, the Air, a copy of the Air from before its join, J1's name for Work's row there,
        which J2's move has too)."""
        rig, main, laptop, work = self.two_macs(provider)
        rig.lend(work, laptop)
        settle(rig)
        air = rig.mac("Air", copy_of=laptop.copy(), start=False)
        session = air.session("terminal" if provider == "claude_cli" else "codex")
        self.assertEqual(session.renew(), "saved")
        session.end()                           # a copied Mac joins once no session uses what came along
        air.start()
        settle(rig)                             # F1 to F4
        name = copied._away_id(copied._state(air.link.moves), air.account(work)["id"])
        saved = air.copy()
        rig.link(main, air)
        settle(rig)
        self.assertEqual([move["id"] for move in air.tables().moves if move["kind"] == "retire"], [name])
        return rig, main, laptop, work, air, saved, name

    def put_away(self, rig, air, work, name):
        """Work's sign-in that works lies on the Air in J1's `link-retired`, with the mark, and nowhere else; its row is
        out of use, without the mark and without a record."""
        kept, row, where = air.link.moves._record("link-retired-" + name) or {}, air.account(work), rig.where(work)
        self.assertEqual((kept.get("copied"), kept.get("identity"), row["owner"], row["flags"].get("copied"),
                          air.record(work)), ("Laptop", work.identity, "moved", None, None))
        self.assertEqual((where["on"], len(where["put away"]), air.link.moves._ids("link-retired-")), ([], 1, [name]))

    def test_the_only_sign_in_that_came_along_is_put_away(self):
        """Both apps, and then the rules for a marked one hold: once the Laptop says that its own is dead, T6 sends it
        and the Main Mac takes it. (Codex's own is found dead by AccountDeck's renewal, once Codex there is on another
        account: §0A A35 point 5.) Before, step 1 deleted it, and J1's had gone with the folder."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, _main, laptop, work, air, saved, name = self.air(provider)
                self.put_back(air, saved)
                settle(rig)
                self.put_away(rig, air, work, name)
                self.assertNotIn((provider, work.identity), air.asks())
                if provider == "claude_cli":
                    self.assertEqual(laptop.session().renew(), "refused")
                else:
                    laptop.add(provider, SOLO, live=True)
                    settle(rig)
                    laptop.renew(work, provider)
                rig.live(1800, step=60)
                self.assertEqual([move["state"] for move in air.tables().moves if move["kind"] == "deliver"], ["took"])
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()

    def test_a_crash_at_every_step(self):
        """The Air's start that puts its folder right, cut short after any step or before one, also by a power cut: the
        next start puts the same sign-in away under the same name, and nothing is lost."""
        kept = {}

        def make(provider):
            rig, _main, _laptop, kept["work"], air, saved, kept["name"] = self.air(provider)
            air.stop()
            air.put_back(saved)
            return rig

        def then(rig, _last):
            settle(rig)
            self.put_away(rig, rig["Air"], kept["work"], kept["name"])

        for provider, power in ((provider, power) for provider in APPS for power in (False, True)):
            with self.subTest(provider=provider, power=power):
                self.assertGreater(crash_everywhere(lambda: make(provider), lambda rig: rig["Air"].start(), then,
                                                    on="Air", meanwhile=(False,), power=power), 3)

    def test_a_marked_row_without_a_record(self):
        """Only the Air's database put back, beside today's vault: J3 deleted the row's record, and J1's put-away is
        there. Nothing is put away again, and the row goes out of use as before."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, _main, _laptop, work, air, saved, name = self.air(provider)
                self.assertIsNone(air.record(work))
                at = air.link.moves._record("link-retired-" + name)["at"]
                self.put_back(air, saved, "database")
                settle(rig)
                self.put_away(rig, air, work, name)
                self.assertEqual(air.link.moves._record("link-retired-" + name)["at"], at)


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


class OwnRestoreTests(RestoreTestCase):
    """§0A A33 point 3: AccountDeck's own restore of its database (its newest backup, once the database is damaged)
    gives no row to a record of an account that the ledger item has in `out`, in a link or after one, and the record
    stays where it is: Engine._readopt asks `restore.given_away`."""
    service = LinkService

    @staticmethod
    def saved(mac, key):
        """The bytes of the vault's record `key`, or None when there is none."""
        path = mac.engine.vault.path(key)
        return path.read_bytes() if path.exists() else None

    def test_what_given_away_answers(self):
        account, held, unknown = (("codex", name, "", "", "", "") for name in ("out", "held", "unknown"))
        ref = protocol.account_ref
        item = Fake(out={ref("codex", "out"): None}, held={ref("codex", "held"): None})

        def link(load, arriving=False):
            return Fake(keyring=Fake(load_ledger=load), moves=Fake(arriving=lambda provider, record: arriving))

        def refused():
            raise SafetyViolation()

        def locked():
            raise KeychainError("The keychain is locked.", "locked")
        for one, who, answer in ((link(lambda: item), account, True),
                                 (link(lambda: item, arriving=True), account, False),    # a move brings this sign-in
                                 (link(lambda: item), held, False), (link(lambda: item), unknown, False),
                                 (link(lambda: None), account, False),                    # no ledger item
                                 (link(refused), account, False),     # safe mode without a keychain of a test
                                 (Fake(moves=Fake(arriving=lambda provider, record: False)), account, False)):
            self.assertIs(restore.given_away(one, "key", who, {}), answer)
        with self.assertRaises(KeychainError):
            restore.given_away(link(locked), "key", account, {})

    def test_a_record_left_behind_by_a_give(self):
        """Question 9's walk (reports/P3-restore.md): the Laptop's database from before Solo, its own, put back by hand
        while its app was on Solo and its merge plan waited. The start saved that login under a new key, and Solo's
        first record stayed without a row. The owner confirmed, and the plan gave Solo to the Main Mac: the record left
        behind was the login the Main Mac uses (Codex) or a used-up one (Claude Code), and it goes once the give was
        taken (§0A A34 point 7, which ends the leftover that A33 point 3 accepted). The rig counts a record without a
        row as usable, so its check is off from the put-back on. Then AccountDeck restores its own backup, and finds no
        such record any more (`test_what_given_away_answers` keeps the line's answers):
        - "before the give": the backup's row of Solo has no record now; the row stays, frozen.
        - "after the end": the link ended, and the owner removed the frozen row of Solo, then the backup; no row of
          Solo comes back: no restore runs, the database isn't behind the item."""
        for provider, case in ((provider, case) for provider in APPS for case in ("before the give", "after the end")):
            with self.subTest(provider=provider, case=case):
                rig = self.rig(moves=Moves)
                main, laptop = rig.mac("Main"), rig.mac("Laptop")
                main.add(provider, HOME, live=True)
                work = main.add("claude_cli", WORK)
                laptop.add(provider, OTHER)
                rig.link(main, laptop, review=True)
                for mac in (main, laptop):
                    mac.tick()
                rig.run()
                rig.live(SETTLE)
                before = laptop.copy()
                solo = laptop.add(provider, SOLO, live=True)
                settle(rig)
                rig.lend(work, laptop)                  # a step of the link: the copy is behind the item since
                settle(rig)
                first = laptop.engine.store.find(provider, solo.identity)["id"]
                rig.check = lambda: None
                self.put_back(laptop, before, "database")
                settle(rig)
                if case == "before the give":
                    laptop.engine.store.backup()
                merge.confirm(laptop.link, laptop.engine.snapshot()["link"]["merge"]["rows"])
                rig.live(SETTLE + 90)
                settle(rig)
                left = self.saved(laptop, first)
                self.assertEqual((laptop.engine.store.account(first), left is None), (None, True))
                if case == "after the end":
                    laptop.link.keyring.forget(laptop.link.store)
                    laptop.stop()
                    laptop.start()
                    gone = laptop.engine.store.find(provider, solo.identity)
                    self.assertEqual(gone["owner"], "moved")
                    laptop.engine.action("remove", {"id": gone["id"]})
                    laptop._let_jobs_end()
                    laptop.engine.store.backup()
                laptop.stop()
                laptop.damage_database()
                laptop.start()
                for _ in range(2):
                    store = laptop.engine.store
                    rows = [(row["owner"], laptop.engine.vault.path(row["id"]).exists()) for row in store.accounts()
                            if (row["provider"], row["identity"]) == (provider, solo.identity)]
                    self.assertEqual((rows, store.account(first), self.saved(laptop, first)),
                                     ([("moved", False)] if case == "before the give" else [], None, left))
                    there = main.engine.store.find(provider, solo.identity)
                    self.assertEqual((there["owner"], main.engine.vault.path(there["id"]).exists(), main.asks(),
                                      laptop.asks()), ("v2", True, set(), set()))
                    settle(rig)
                    rig.live(300, step=60)
                    settle(rig)



class TookFromTheItemTests(RestoreTestCase):
    """§0A A43: a Mac that took a sign-in has its whole data folder put back from before the take, while its app is
    still signed in to that account, and the giver's answer was lost. The folder names nothing of the take; the ledger
    item names it `held` here by that move. The item wins: the row is not this Mac's own (`adopted`), and the giver's
    offer, made again, is answered "took" again. Before, the giver heard `stale_epoch` and put its copy back: two Macs
    had the Codex sign-in, and the Main Mac's Claude Code login was used up (reports/P3.md 61)."""

    def taken(self, provider):
        """The walk up to the put-backs: (rig, Main, Laptop, Work, the lend, its epoch on the Laptop)."""
        rig, main, laptop, work = self.two_macs(provider)
        before = laptop.copy()
        move = rig.lend(work, laptop)["move"]
        mid = main.copy()
        rig.run()
        laptop.tick()
        self.assertEqual(laptop.live(provider), work.identity)
        epoch = laptop.link.store.account(provider, work.identity)["epoch"]
        self.put_back(laptop, before)
        self.put_back(main, mid)
        return rig, main, laptop, work, move, epoch

    def holds(self, laptop, work, move, epoch):
        link = laptop.link.store.account(work.provider, work.identity)
        self.assertEqual(((link or {}).get("status"), (link or {}).get("holder") == laptop.id,
                          (link or {}).get("epoch"), laptop.link.store.move(move)["state"]),
                         ("held", True, epoch, "took"))

    def test_a_lend_whose_answer_was_lost(self):
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work, move, epoch = self.taken(provider)
                rig.live(protocol.HEARTBEAT + 60, step=60)
                self.holds(laptop, work, move, epoch)
                self.assertEqual((main.link.store.move(move)["state"], rig.where(work)["on"]), ("took", ["Laptop"]))
                rig.check()
                rig.nothing_lost()

    def test_the_pass_writes_what_the_item_says(self):
        """Point 1, before the Main Mac offers it again, and while a merge plan waits (point 4): the plan doesn't list
        the row that the app's login was saved into, also before the pass has seen it, and the pass writes the link row
        and the move as the item has them; the mark stays."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work, move, epoch = self.taken(provider)
                main.stop()
                laptop.link.store.set_meta(merge={"state": "waiting"})
                with mock.patch.object(Moves, "_adopt_rows", lambda moves: None):
                    laptop.tick()
                    self.assertEqual((laptop.account(work, provider)["owner"], laptop.link.store.account(
                        provider, work.identity), merge._plan(laptop.link, laptop.link.store.meta("merge"))),
                                     ("v2", None, []))
                laptop.tick()
                self.assertNotIn(work.identity, [one["identity"] for one in laptop.link.store.accounts()
                                                 if one["status"] == "adopted"])
                self.holds(laptop, work, move, epoch)
                mark = laptop.link.keyring.load_ledger().held[protocol.account_ref(provider, work.identity)]
                self.assertEqual((mark.move, mark.origin, mark.epoch), (move, main.id, epoch))
                laptop.link.store.set_meta(merge=None)
                main.start()
                rig.live(protocol.HEARTBEAT + 60, step=60)
                self.assertEqual(main.link.store.move(move)["state"], "took")
                rig.nothing_lost()

    def test_answered_from_the_item_before_the_pass(self):
        """Point 2: the offer comes again before this Mac's pass has seen the row: R1 answers "took" from the item, and
        writes the move; the pass then writes the link row."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work, move, epoch = self.taken(provider)
                with mock.patch.object(Moves, "_adopt_rows", lambda moves: None):
                    rig.live(protocol.HEARTBEAT + 60, step=60)
                    self.assertEqual((laptop.link.store.move(move)["state"], main.link.store.move(move)["state"]),
                                     ("took", "took"))
                laptop.tick()
                self.holds(laptop, work, move, epoch)
                rig.check()
                rig.nothing_lost()

    def test_a_return_whose_answer_was_lost(self):
        """Point 3, the Main Mac as the one that took: it takes a return, and its terminals switch to the account; its
        whole data folder is put back from before the take, and the Laptop from before it heard the answer, so it offers
        the return again. The Main Mac answers "took": by the restore's step 4, which brings the move back from the item
        where the folder has the account's row, else by R1 (point 2). Its login comes back into the row: Claude Code's
        from the terminals (`mirror`), Codex's by the repair after the restore, as it has come back (point 6,
        CameBackTests)."""
        for provider in APPS:
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                move = rig.give_back(work)["move"]
                mid, before = laptop.copy(), main.copy()
                rig.run()
                main.use(work, provider)
                self.put_back(main, before)
                self.put_back(laptop, mid, "whole")
                rig.live(protocol.HEARTBEAT + 60, step=60)
                self.assertEqual((laptop.link.store.move(move)["state"], main.link.store.move(move)["state"],
                                  rig.where(work)["on"]), ("took", "took", ["Main"]))
                self.assertIsNotNone(main.record(work))
                rig.check()
                rig.nothing_lost()

    def test_not_where_the_sign_in_is_gone_here_too(self):
        """Where the app here is on another account by then, the folder put back lost the sign-in here: the offer is
        not answered "took", which would delete the Main Mac's copy in its `link-out`, the only one left. It comes back
        there instead. Codex: a Claude Code `link-out` is in the keychain, so the Main Mac's folder put back from before
        the answer doesn't bring it back, and nothing is left to keep."""
        rig, main, laptop, work = self.two_macs("codex")
        before = laptop.copy()
        move = rig.lend(work, laptop)["move"]
        mid = main.copy()
        rig.run()
        laptop.type_login("codex", OTHER)
        self.put_back(laptop, before)
        self.put_back(main, mid)
        rig.live(protocol.HEARTBEAT + 60, step=60)
        self.assertEqual(main.link.store.move(move)["state"], "returned")
        rig.nothing_lost()


class CameBackTests(RestoreTestCase):
    """§0A A43 point 6 (reports/P3.md 68): a Codex login that this Mac once gave away comes back to it unchanged, as a
    Codex login mostly does: by a return to the Main Mac, or by a second lend to a Linked Mac. Then that Mac's data
    folder is put back from before the take, while Codex there is still on the login: the account's row is usable and
    has no record. The login has come back, and isn't `left` (`AccountService.left`, `Moves._back_to_row`): the repair
    after a restore saves it, and a claim, a goodbye that keeps the account, or a switch saves it before it leaves
    Codex. Before, the account asked for a sign-in that Codex had, and each of those took the only copy out of Codex,
    which was lost."""

    def returned(self, *, renewed=False):
        """The Main Mac's walk: (rig, Main, Laptop, Work, the return). The Laptop gives Work back (`renewed`: after its
        Codex renewed the login), the Main Mac takes it, and Codex there switches to it; then the Main Mac's folder is
        put back from before the take, and the Laptop's from before it heard the answer."""
        rig, main, laptop, work = self.two_macs("codex")
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        if renewed:
            session = laptop.session("codex")
            self.assertEqual(session.renew(), "saved")
            session.end()
            laptop.tick()
        move = rig.give_back(work)["move"]
        mid, before = laptop.copy(), main.copy()
        rig.run()
        main.use(work, "codex")
        self.put_back(main, before)
        self.put_back(laptop, mid, "whole")
        return rig, main, laptop, work, move

    def lent_twice(self):
        """The Linked Mac's walk: (rig, Main, Laptop, Work). The Laptop borrows Work, gives it back and borrows the same
        login again; then its folder is put back from between the return and the second take."""
        rig, main, laptop, work = self.two_macs("codex")
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        rig.give_back(work)
        rig.run()
        laptop.tick()
        rig.run()
        between = laptop.copy()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        self.assertEqual(laptop.live("codex"), work.identity)
        self.put_back(laptop, between)
        return rig, main, laptop, work

    @staticmethod
    def holding(identity, epoch, status):
        return {"provider": "codex", "identity": identity, "main_id": None, "epoch": epoch, "status": status,
                "keep": False, "idle_s": 0.0, "login_ends_at": None, "health": "ok"}

    def put_away_on_main(self, rig, work):
        self.assertEqual(([place.partition(":")[0] for place in rig.where(work)["put away"]], rig.where(work)["lost"]),
                         (["Main"], False))

    def test_a_login_renewed_while_it_was_away(self):
        """The Main Mac's walk with a login that the Laptop's Codex renewed while it had Work: not one the Main Mac gave
        away, so the repair saved it before this rule too, and still does."""
        rig, main, laptop, work, move = self.returned(renewed=True)
        rig.live(protocol.HEARTBEAT + 60, step=60)
        self.assertEqual((main.link.store.move(move)["state"], rig.where(work)["on"], main.record(work) is not None),
                         ("took", ["Main"], True))
        rig.check()
        rig.nothing_lost()

    def test_a_linked_mac_that_borrows_the_same_login_twice(self):
        """The Laptop's folder put back from between the return and the second take, Codex on the login: the repair
        after the restore saves it, the account asks for nothing, and a switch away keeps it."""
        rig, main, laptop, work = self.lent_twice()
        rig.live(protocol.HEARTBEAT + 60, step=60)
        self.assertEqual((rig.where(work)["on"], laptop.record(work) is not None), (["Laptop"], True))
        rig.nothing_lost()
        laptop.add("codex", OTHER)
        laptop.use(OTHER, "codex")
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        rig.check()
        rig.nothing_lost()

    def test_before_the_repair(self):
        """With the record missing and the restore's repair not run, Work leaves Codex on the Main Mac by a claim, by a
        goodbye that names it `kept`, or by a switch to Home, and on the Laptop that borrowed it twice by a switch: each
        saves the login first. A claim and a goodbye put it away, a switch keeps it in the row; it is never lost
        (before, the rig found it lost or asking in each)."""
        for way in ("claim", "goodbye", "switch", "the Laptop's switch"):
            with self.subTest(way=way), mock.patch.object(Engine, "_repair_codex", lambda engine: None):
                if way == "the Laptop's switch":
                    rig, main, laptop, work = self.lent_twice()
                    self.assertIsNone(laptop.record(work))
                    laptop.add("codex", OTHER)
                    laptop.use(OTHER, "codex")
                    self.assertEqual((rig.where(work)["on"], laptop.record(work) is not None), (["Laptop"], True))
                    rig.nothing_lost()
                    continue
                rig, main, laptop, work, _move = self.returned()
                self.assertIsNone(main.record(work))
                if way == "switch":
                    main.use(HOME, "codex")
                    self.assertEqual((rig.where(work)["on"], main.record(work) is not None), (["Main"], True))
                    rig.nothing_lost()
                    continue
                if way == "claim":
                    epoch = main.link.store.account("codex", work.identity)["epoch"] + 1
                    main.link.moves.on_holdings(laptop.id, [self.holding(work.identity, epoch, "held")])
                    main.tick()
                    rig.run()
                else:
                    rig.live(protocol.HEARTBEAT + 60, step=60)          # the Laptop hears "took" first
                    self.assertIsNone(main.record(work))
                    epoch = main.link.store.account("codex", work.identity)["epoch"] + 1
                    kept = [self.holding(work.identity, epoch, "kept")]
                    with mock.patch.object(laptop.link.moves, "holdings", return_value=kept):
                        laptop.link.store.set_meta(status="unlinking")      # its goodbye (U1, U5)
                        laptop.link.unlinked = True
                        laptop.link.send_soon()
                        rig.run()
                        main.tick()
                        rig.run()
                self.assertNotEqual(main.live("codex"), work.identity)
                self.put_away_on_main(rig, work)
                rig.check()

    def test_what_it_leaves_alone(self):
        """On the Main Mac's walk before the repair: the login has come back. Each of these alone makes it `left` again:
        another give of it at the link row's epoch or above, or as another account's; a give that used it up (`spent`);
        a `link-retired` record that has it; no link row, or one that names another Mac; a Mac without a link, or a
        copy whose owner hasn't decided; and a record that is there but can't be read. Then the repair saves it."""
        with mock.patch.object(Engine, "_repair_codex", lambda engine: None):
            rig, main, laptop, work, _move = self.returned()
        accounts, moves, store = main.engine.accounts, main.link.moves, main.link.store
        row, login = main.account(work), main.live_login("codex")
        fp, link = codex.fingerprint(login), store.account("codex", work.identity)
        self.assertFalse(accounts.left(login, row))

        def give(**fields):
            return {"id": "g" * 32, "kind": "lend", "provider": "codex", "identity": work.identity, "giver": main.id,
                    "receiver": laptop.id, "epoch": link["epoch"] - 1, "side": "giver", "state": "took",
                    "fingerprint": "f" * 16, "spent": [], **fields}

        cases = {
            "a give at the link row's epoch": mock.patch.object(store, "moves", return_value=[
                *store.moves(), give(epoch=link["epoch"], fingerprint=fp)]),
            "a give as another account's": mock.patch.object(store, "moves", return_value=[
                *store.moves(), give(identity="someone-else", fingerprint=fp)]),
            "a give that used it up": mock.patch.object(store, "moves", return_value=[
                *store.moves(), give(spent=[fp])]),
            "a put-away copy": mock.patch.object(moves, "_put_aways", return_value={
                ("codex", work.identity): [("p" * 32, {"record": login})]}),
            "no link row": mock.patch.object(store, "account", return_value=None),
            "a link row of another Mac": mock.patch.object(store, "account", return_value={
                **link, "holder": laptop.id}),
            "no link": mock.patch.object(store, "role", return_value="standalone"),
            "a copy": mock.patch.object(main.link.keyring, "copied", return_value=True),
        }
        for name, case in cases.items():
            with self.subTest(case=name), case:
                self.assertTrue(accounts.left(login, row))
        with mock.patch.object(store, "moves", return_value=[*store.moves(), give(fingerprint=fp)]):
            self.assertFalse(accounts.left(login, row))         # a give below the link row's epoch: as before it
        path = main.engine.vault.path(row["id"])
        path.write_bytes(b"not a record")
        self.assertTrue(accounts.left(login, row))
        path.unlink()
        main.engine._repair_codex()
        self.assertEqual(codex.fingerprint(main.record(work)), fp)
        rig.check()
        rig.nothing_lost()


if __name__ == "__main__":
    unittest.main()
