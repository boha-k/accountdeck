"""What moves a sign-in from one Mac to another (SPEC §6), on the made-up Macs of tests/link_rig.py: their check runs
all along, and fails as soon as two Macs could use one sign-in or an older login is used once there is a newer one."""
from tests.link_rig import RigTestCase, crash_everywhere    # first: it turns safe mode on

import base64
import contextlib
import copy
import os
import threading
import time
import types
import unittest
from unittest import mock

from accountdeck import cli_accounts, diagnostics
from accountdeck.cli_locks import credential_locks
from accountdeck.core import DeckError, is_frozen, json_bytes, read_json, recover_transactions
from accountdeck.link import protocol
from accountdeck.link.moves import CLAIM_UNLENT, CLOSED_A_DAY, GO_IN_WITHIN, Moves, _Queue
from accountdeck.link.service import AFAR_LINES, LinkService
from accountdeck.link.store import TYPED
from accountdeck.platform.credstore import SERVICE
from accountdeck.providers import codex
from accountdeck.providers.base import OAUTH_PROFILE_URL
from accountdeck.providers.claude_cli import profile
from accountdeck.providers.errors import ProviderError, classify_http
from accountdeck.providers.fake import unsigned_jwt
from accountdeck.switch_cli import CLITransaction
from tests.test_link_recover import RestoreTestCase

HOME, WORK = "home@example.test", "work@example.test"
# Where Claude Code keeps its login on a Mac whose keychain never had it: a Linked Mac that borrowed one.
CREDENTIALS = "file:home/.claude/.credentials.json"


def login_of(mac, who):
    """The number of the login in an account's saved record: each renewal makes it one more."""
    (_sign_in, number), = mac.rig.authority.found(mac.record(who)["credentials"])
    return number


class OneMacTestCase(RigTestCase):
    def one_mac(self, *, used=False, **options):
        """(rig, Mac, Work's SignIn): its terminals are on Home, and Work is saved beside it. With `used` they were on
        Work for a while, so a session may still remember Work's login."""
        rig = self.rig(**options)
        mac = rig.mac("Main")
        mac.add("claude_cli", HOME, live=True)
        work = mac.add("claude_cli", WORK)
        mac.tick()
        if used:
            mac.use(WORK)
            mac.use(HOME)
        return rig, mac, work


class RenewingTests(OneMacTestCase):
    """SPEC §6.1, rules 1 and 2: a sign-in that terminals had is renewed right before it leaves a Mac, and a Mac says
    that it has one only after renewing it there."""
    # What Claude answers to each try, then: the outcome, the tries it took, and how many seconds.
    ANSWERS = (
        ([], "renewed", 1, 0),
        ([("slow", 29)], "renewed", 1, 29),
        ([("slow", 31)], "no_answer", 1, 30),
        (["kept"], "unchanged", 1, 0),
        (["refused"], "refused", 1, 0),
        (["on_hold"], "on_hold", 1, 0),
        (["rejected"], "rejected", 1, 0),
        (["unreachable"], "unsent", 1, 0),
        (["lost"], "no_answer", 1, 0),                      # silence is never asked again
        (["timeout"], "no_answer", 1, 0),
        (["503"], "renewed", 2, 5),
        (["503", "529", "503"], "renewed", 4, 60),
        (["503"] * 4, "no_answer", 4, 60),
        (["503", "unreachable"], "unsent", 2, 5),
        (["503 used up"], "no_answer", 2, 5),               # the second try is refused: not the sign-in's fault
    )

    def asked(self, rig, answers, ask):
        """(outcome, tries, seconds) of `ask()` when Claude answers so, and what it gave back."""
        for answer in answers:
            step, seconds = answer if isinstance(answer, tuple) else (answer, 0)
            rig.authority.next(step, seconds=seconds)
        tries, began = len(rig.authority.uses), rig.clock()
        try:
            given, outcome = ask(), "renewed"
        except DeckError as error:
            given, outcome = None, error.outcome
        return (outcome, len(rig.authority.uses) - tries, rig.clock() - began), given

    def test_before_it_leaves_a_sign_in_is_renewed_or_the_reason_is_told(self):
        for answers, outcome, tries, seconds in self.ANSWERS:
            with self.subTest(answers=answers):
                rig, mac, work = self.one_mac(used=True)
                cli, key, login = mac.engine.cli, mac.account(work)["id"], login_of(mac, work)
                if answers == [("slow", 31)]:
                    rig.may_lose(work)                          # the answer came after all, when nobody waited any more
                told, given = self.asked(rig, answers, lambda: cli.renew_now(key))
                self.assertEqual(told, (outcome, tries, seconds))
                renewed = outcome == "renewed"
                self.assertEqual(login_of(mac, work), login + renewed)
                self.assertEqual(given is not None and given == mac.record(work), renewed)
                # Only a login that Claude Code never had leaves without another renewal.
                self.assertEqual(cli.touched(mac.record(work)), not renewed)
                self.assertEqual(work.account in mac.asks(), outcome == "refused")
                # Whatever may be used up waits under its stash, and is never sent again.
                self.assertEqual(mac.engine.vault.path("cli-stash-" + key).exists(), outcome == "no_answer")
                if outcome == "no_answer":
                    asked = len(rig.authority.uses)
                    with self.assertRaises(DeckError):
                        cli.refresh(key, for_switch=True)
                    self.assertIn(work.account, mac.asks())
                    self.assertEqual(len(rig.authority.uses), asked)
                rig.check()

    def test_a_sign_in_from_another_mac_is_proved_and_nothing_is_written(self):
        for answers, outcome, tries, seconds in self.ANSWERS:
            outcome = "renewed" if outcome == "unchanged" else outcome       # nothing on this Mac ever had that login
            with self.subTest(answers=answers):
                rig, mac, _work = self.one_mac()
                _sign_in, login = rig.authority.sign_in("claude_cli", "new@example.test")
                record = {**profile(*login, rig.clock()), "touched": True, "link_move": "a" * 32}
                record["verified"] = record["fingerprint"]
                before, disk = copy.deepcopy(record), self.saved(mac)
                told, given = self.asked(rig, answers, lambda: mac.engine.cli.prove(record))
                self.assertEqual(told, (outcome, tries, seconds))
                self.assertEqual((record, self.saved(mac)), (before, disk))
                if given is not None:
                    self.assertEqual(given["fingerprint"] == record["fingerprint"], answers == ["kept"])
                    self.assertNotEqual(given["credentials"], record["credentials"])
                    self.assertFalse(given["touched"])
                    self.assertNotIn("verified", given)          # whose login it is, is asked with the new access token
                    self.assertEqual(given["link_move"], record["link_move"])

    @staticmethod
    def saved(mac):
        """Every saved record and every account, as the disk has them."""
        return ({path.name: path.read_bytes() for path in mac.engine.vault.root.iterdir()}, mac.tables().accounts)

    def test_a_move_never_goes_on_with_a_login_it_could_not_renew(self):
        rig, mac, work = self.one_mac()
        cli, key = mac.engine.cli, mac.account(work)["id"]
        mac.renew(work)
        login = login_of(mac, work)
        cli.renew_now(key)                      # renewed a moment ago, and once more all the same
        self.assertEqual(login_of(mac, work), login + 1)

        def refused(who, quiet=False):
            """Nothing is asked, and the login stays as it is."""
            asked, record = len(rig.authority.uses), mac.record(who)
            with self.assertRaises(DeckError) as caught:
                mac.engine.cli.renew_now(mac.account(who)["id"])
            self.assertEqual((caught.exception.outcome, len(rig.authority.uses)), ("not_asked", asked))
            self.assertEqual(mac.record(who), record)
        refused(HOME)                           # Claude Code has that one
        # A renewal got no answer a minute ago: a switch goes on with the login as it is, a move doesn't. It may also
        # turn out only once Claude Code's locks are free.
        real = cli_accounts.credential_locks

        def silent_meanwhile(*args, **named):
            cli.quiet = {"until": rig.clock() + 60, "count": 1}
            return real(*args, **named)
        with mock.patch.object(cli_accounts, "credential_locks", silent_meanwhile):
            refused(WORK)
        self.assertEqual(cli.refresh(key, for_switch=True)["fingerprint"], mac.record(work)["fingerprint"])
        refused(WORK)
        # An interrupted switch may have given it to Claude Code, or be about to put it back.
        cli.quiet = {"until": 0.0, "count": 0}
        with mac.crash(after=f"keychain:{SERVICE}"):
            mac.use(WORK)
        mac.start()
        refused(WORK)
        mac.tick()
        mac.engine.cli.renew_now(key)

    def test_a_session_renews_its_own_login_while_claude_takes_its_time(self):
        rig, mac, work = self.one_mac()
        session, told, key = mac.session(), [], mac.account(work)["id"]
        mac.at("provider:ask", lambda: told.append(session.renew()), nth=None)
        mac.engine.cli.refresh(key, for_switch=True)        # seconds at most, with Claude Code's locks held
        mac.engine.cli.renew_now(key)                       # minutes, perhaps
        self.assertEqual(told, ["busy", "saved"])
        mac.tick()
        self.assertEqual(login_of(mac, HOME), 2)

    def test_a_crash_while_renewing_never_leaves_an_older_login_in_use(self):
        def make():
            return self.one_mac(used=True)[0]

        def act(rig):
            mac = rig["Main"]
            mac.engine.cli.renew_now(mac.account(WORK)["id"])

        def then(rig, last):
            # Only between the note that it asks and the answer on the disk nobody can tell what became of the login.
            mac = rig["Main"]
            stash = f"vault:cli-stash-{mac.account(WORK)['id']}"
            unsure = last.startswith("provider:") or last == stash and rig.steps.count(f"Main: {stash}") % 2
            self.assertEqual(mac.asks(), {("claude_cli", mac.account(WORK)["identity"])} if unsure else set())
            unsure_steps.add(last) if unsure else mac.use(WORK)
        unsure_steps = set()
        self.assertGreater(crash_everywhere(make, act, then, meanwhile=(False,)), 6)
        self.assertEqual(len(unsure_steps), 3)


class TouchedTests(OneMacTestCase):
    """SPEC §6.1, rule 1: a record says whether Claude Code on this Mac may have had its login."""

    def marks(self, mac):
        return mac.engine.cli.touched(mac.record(HOME)), mac.engine.cli.touched(mac.record(WORK))

    def test_the_mark_is_there_before_claude_code_has_the_login(self):
        rig, mac, work = self.one_mac()
        self.assertEqual(self.marks(mac), (True, False))            # Work came by Add, and was never in use
        seen = []
        mac.at(before=f"keychain:{SERVICE}", do=lambda: seen.append(self.marks(mac)), nth=None)
        mac.use(WORK)
        mac.use(HOME)
        self.assertEqual((seen, self.marks(mac)), ([(True, True)] * 2, (True, True)))
        mac.renew(work)                                             # by AccountDeck, so that no session has the new one
        self.assertEqual(self.marks(mac), (True, False))
        # A new sign-in for the account in use goes in once Claude Code has lost its own.
        mac.sign_in(HOME)
        session = mac.session()
        mac.engine.cli.poll_enrollment()
        self.assertEqual(self.marks(mac), (False, False))
        seen.clear()
        session.clear()
        mac.tick()
        self.assertTrue(mac.engine.runner.wait(30))
        self.assertEqual((seen, self.marks(mac)), ([(True, False)], (True, False)))
        self.assertEqual(mac.live_login()["claudeAiOauth"], mac.record(HOME)["credentials"]["claudeAiOauth"])

    def test_a_login_that_came_in_by_another_way_counts_as_touched(self):
        rig, mac, work = self.one_mac()
        mac.renew(work)
        record = mac.record(work)
        self.assertEqual(self.marks(mac), (True, False))
        mac.store_login("claude_cli", record["credentials"], record["oauthAccount"])     # by a person, say
        mac.tick()
        self.assertEqual(self.marks(mac), (True, True))
        mac.type_login("claude_cli", "new@example.test")
        mac.tick()
        self.assertTrue(mac.engine.cli.touched(mac.record("new@example.test")))
        rig.check()

    def test_no_mark_is_believed_after_an_older_accountdeck_ran(self):
        # It gave logins to Claude Code without a word about it, and leaves a `cli-live` as it always wrote it.
        _rig, mac, work = self.one_mac()
        mac.restart()
        self.assertEqual(self.marks(mac), (True, False))
        live = mac.engine.vault.get("cli-live")
        mac.plant("cli-live", {"id": live["id"], "fingerprint": live["fingerprint"]})
        mac.restart()
        self.assertEqual(self.marks(mac), (True, True))
        mac.renew(work)
        mac.restart()
        self.assertEqual(self.marks(mac), (True, False))


class EmptiedTests(OneMacTestCase):
    """SPEC §6.4, B3: Claude Code on a Mac without a login, because the account went to another Mac."""
    MCP = {"mcpOAuth": {"server": "a sign-in to an MCP server"}}

    def in_use(self, *, beside=False):
        """A Mac whose Claude Code has a sign-in to an MCP server too; with `beside`, a login in the file as well."""
        rig, mac, _work = self.one_mac()
        mac.store_login("claude_cli", {**mac.item(), **self.MCP})
        if beside:
            mac.paths.claude_cli_credentials.write_bytes(json_bytes(mac.item()))
        mac.tick()
        return rig, mac

    @staticmethod
    def empty(mac):
        """As a return takes the login out: the name first, then the login."""
        cli = mac.engine.cli
        tx = CLITransaction(cli)
        with cli.mutex, credential_locks(cli.paths, storage_write=True):
            tx.clear_account()
            cli.adapter.store.clear(tx)
        return tx

    @staticmethod
    def stored(mac):
        file = mac.paths.claude_cli_credentials
        return (mac.rig.keychains.of(mac.keychain), file.read_bytes() if file.exists() else None,
                read_json(mac.paths.claude_user_config))

    def test_only_the_login_and_the_accounts_name_go(self):
        for beside in (False, True):
            with self.subTest(beside=beside):
                rig, mac = self.in_use(beside=beside)
                before = self.stored(mac)
                tx = self.empty(mac)
                self.assertEqual(mac.item(), self.MCP)
                self.assertEqual((mac.live_login(), mac.live()), (None, None))
                if beside:
                    self.assertEqual(read_json(mac.paths.claude_cli_credentials), self.MCP)
                self.assertEqual(self.stored(mac)[2], {name: value for name, value in before[2].items()
                                                       if name != "oauthAccount"})
                # It is nobody's loss: no account asks for a sign-in because of it.
                self.assertIsNone(mac.engine.cli.mirror())
                self.assertEqual(mac.asks(), set())
                tx.rollback()
                self.assertEqual(self.stored(mac), before)
                # From there a switch starts as on a new Mac, and the MCP sign-ins go along.
                self.empty(mac).commit()
                mac.tick()
                mac.use(WORK)
                self.assertEqual(mac.item()["mcpOAuth"], self.MCP["mcpOAuth"])
                self.assertEqual(mac.asks(), set())
                rig.check()

    def test_cut_short_it_is_put_back(self):
        kept = []

        def make():
            rig, mac = self.in_use(beside=True)
            kept[:] = [self.stored(mac)]
            return rig

        def then(rig, _last):
            mac = rig["Main"]
            mac.tick()
            self.assertEqual((self.stored(mac), mac.asks(), mac.engine.recovery), (kept[0], set(), []))
        self.assertGreater(crash_everywhere(make, lambda rig: self.empty(rig["Main"]), then, meanwhile=(False,)), 5)


if __name__ == "__main__":
    unittest.main()


class TwoMacsTestCase(RigTestCase):
    def two_macs(self, provider="claude_cli", **options):
        """(rig, Main, Laptop, Work's SignIn): two linked Macs. The Main Mac's app is on Home, and Work is saved beside
        it; the Laptop has nothing."""
        rig = self.rig(moves=Moves, **options)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add(provider, HOME, live=True)
        work = main.add(provider, WORK)
        rig.link(main, laptop)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        return rig, main, laptop, work


class LendTests(TwoMacsTestCase):
    """SPEC §6.3 and §6.4: lend, and give back."""

    def test_a_sign_in_goes_there_and_back(self):
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                self.assertIn("move", rig.lend(work, laptop))
                rig.run()
                laptop.tick()
                self.assertTrue(laptop.engine.runner.wait(30))
                self.assertEqual((rig.where(work)["on"], laptop.live(provider)), (["Laptop"], work.identity))
                self.assertEqual(main.move_state(work), "took")
                self.assertIn("move", rig.give_back(work))
                rig.run()
                self.assertEqual((rig.where(work)["on"], laptop.live(provider)), (["Main"], None))
                rig.nothing_lost()

    def test_what_a_session_remembers_is_used_up(self):
        """§6.1 rule 1, the first review's F1: a session on the Main Mac remembers Work's login. Seal renews it before it
        leaves, so that session can't use it any more."""
        rig, main, laptop, work = self.two_macs()
        main.use(WORK)
        session = main.session()
        main.use(HOME)
        rig.lend(work, laptop)
        rig.run()
        self.assertEqual((rig.where(work)["on"], session.renew()), (["Laptop"], "refused"))
        rig.nothing_lost()


class CrashTests(TwoMacsTestCase):
    """The crash column of §6.3 and §6.4: AccountDeck on either Mac ends after any step of a lend or a return, and starts
    again: the giver once the other Mac went on, the receiver at once. Every move ends, the sign-in is usable on one
    Mac, and nothing is lost but what §6.13 allows."""

    def sweep(self, provider, on, meanwhile, *, back=False):
        def make():
            rig, main, laptop, self.work = self.two_macs(provider)
            if provider == "claude_cli":            # a session may remember it: Seal renews it before it leaves
                key = main.account(self.work)["id"]
                main.engine.vault.put(key, {**main.record(self.work), "touched": True}, generation=False)
            if back:
                rig.lend(self.work, laptop)
                rig.run()
                laptop.tick()
            return rig

        def act(rig):
            rig.give_back(self.work) if back else rig.lend(self.work, rig["Laptop"])
            rig.run()

        def then(rig, last):
            rig.live(300, step=150)
            self.assertEqual([(mac.name, move["kind"], move["state"]) for mac in rig.macs
                              for move in mac.tables().moves if move["closed"] is None], [])
            # §6.13: what a renewal was told died with AccountDeck, or nobody can say whether it was asked.
            asked = last in ("provider:ask", "provider:answer") or last.startswith("vault:cli-stash-")
            self.assertEqual(len(rig.where(self.work)["on"]), 1 - (asked and rig.where(self.work)["lost"]))
            rig.nothing_lost(*[self.work] * asked)
        crashes = crash_everywhere(make, act, then, on=on, meanwhile=(meanwhile,))
        self.assertGreater(crashes, 8)

    def test_a_lend_cut_short_anywhere(self):
        for on, meanwhile in (("Main", True), ("Laptop", False)):
            with self.subTest(on=on):
                self.sweep("claude_cli", on, meanwhile)

    def test_a_return_cut_short_anywhere(self):
        for provider, on, meanwhile in (("claude_cli", "Laptop", True), ("claude_cli", "Main", False),
                                        ("codex", "Laptop", False)):
            with self.subTest(provider=provider, on=on):
                self.sweep(provider, on, meanwhile, back=True)


class GhostTests(TwoMacsTestCase):
    """§6.1 rule 3 and N14 (2.3.0 has it too): a session writes back the login that this Mac gave away, with the
    account's name beside it or alone. It is never saved, and the next look puts the login of the account in use back."""

    def test_an_old_login_written_back_is_replaced(self):
        for name in (True, False):
            with self.subTest(name=name):
                rig, main, laptop, work = self.two_macs()
                main.use(WORK)
                session = main.session()        # it remembers Work's login...
                main.use(HOME)
                rig.lend(work, laptop)          # ... which Seal uses up on its way out
                rig.run()
                session.write_back(name=name)
                main.tick()
                main.tick()
                self.assertEqual(main.live(), main.account(HOME)["identity"])
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                self.assertIn("ghost", [window for window, _account, _args in main.link.alerts])
                self.assertIsNone(main.record(work))            # nothing was saved of it
                rig.nothing_lost()

    def test_one_written_back_before_it_left_keeps_it_here(self):
        """Written back while Seal asks Claude: the account is in use here. Without its name too (A11 point 8)."""
        for name in (True, False):
            with self.subTest(name=name):
                rig, main, laptop, work = self.two_macs()
                main.use(WORK)
                session = main.session()
                main.use(HOME)
                main.at("vault:cli-stash-*", lambda: session.write_back(name=name))
                self.assertIn("move", rig.lend(work, laptop))
                rig.run()
                main.tick()
                main.tick()
                self.assertEqual((main.move_state(work), rig.where(work)["on"]), ("aborted", ["Main"]))
                rig.nothing_lost()

    def test_a_switch_that_finds_one_saves_nothing(self):
        """§6.1 rule 3: the owner switches before the next look. The old login is saved under no account."""
        rig, main, laptop, work = self.two_macs()
        other = main.add("claude_cli", "other@example.test")
        main.use(WORK)
        session = main.session()
        main.use(HOME)
        rig.lend(work, laptop)
        rig.run()
        session.write_back(name=False)
        main.use(other)
        self.assertNotEqual(main.record(HOME)["fingerprint"], main.record(other)["fingerprint"])
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        rig.nothing_lost()


    def test_an_emptied_login_is_not_taken_for_the_end_of_the_account_named_beside_it(self):
        """§0A A18 point 10, the rig's finding: the old login goes back without its name, and a new terminal renews it
        before AccountDeck looks: refused, Claude Code empties its store, and `.claude.json` still names Home. Home's
        saved login is asked once: it works, so it goes in. One that is really over still asks for a sign-in."""
        for over in (False, True):
            with self.subTest(over=over):
                rig, main, laptop, work = self.two_macs()
                home = rig.authority.sign_ins[0]
                main.use(WORK)
                session = main.session()
                main.tick()
                main.use(HOME)
                rig.live(60)
                rig.lend(work, laptop)
                rig.run()
                session.write_back(name=False)
                self.assertEqual(main.session().renew(), "refused")
                self.assertIsNone(main.live_login())
                if over:
                    rig.authority.next("refused", mac="Main", identity=home.identity)
                rig.live(120)
                if over:
                    self.assertEqual(main.account(HOME)["credential_state"], "reauth_required")
                else:
                    self.assertEqual(main.live(), home.identity)
                rig.nothing_lost(*[home] * over)


class WindowTests(OneMacTestCase):
    def test_a_window_stores_its_login_once(self):
        """N13 (2.3.0 has it too): its clean-up fails, and meanwhile the account gets a newer login. The next look at the
        window stores nothing over that, and cleans up."""
        rig, mac, _work = self.one_mac()
        mac.fail("keychain:* deleted")
        new = mac.sign_in("new@example.test")
        mac.tick()
        mac.fail("keychain:* deleted", on=False)
        self.assertIsNotNone(mac.engine.cli.enrollment)         # still there: it can't be cleaned up
        mac.renew(new)
        newer = mac.record(new)["fingerprint"]
        mac.tick()
        self.assertEqual(mac.record(new)["fingerprint"], newer)
        self.assertIsNone(mac.engine.cli.enrollment)
        rig.nothing_lost()


class ReturnTests(TwoMacsTestCase):
    def lent(self, provider="claude_cli"):
        rig, main, laptop, work = self.two_macs(provider)
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        self.assertEqual(laptop.live(provider), work.identity)
        return rig, main, laptop, work

    def test_a_return_cut_short_meets_a_new_login(self):
        """N17: B3 took Claude Code's login out, AccountDeck stopped, and the owner typed /login meanwhile. The new
        login is an answer: it stays, nothing is put back over it, and the return ends. Where Claude Code keeps its
        login in the keychain, the rollback finds that item changed (a conflict, which is closed as `kept`)."""
        for keychain in (False, True):
            with self.subTest(keychain=keychain):
                rig, main, laptop, work = self.two_macs()
                if keychain:                    # once Claude Code has an item there, every login goes there
                    laptop.type_login("claude_cli", "own@example.test")
                    laptop.tick()
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                self.assertEqual(laptop.live(), work.identity)
                with laptop.crash(after="keychain:Claude Code-credentials" if keychain else CREDENTIALS):
                    rig.give_back(work)
                mine = laptop.type_login("claude_cli", "mine@example.test")
                laptop.start()
                rig.run()
                laptop.tick()
                self.assertEqual((laptop.move_state(work), laptop.live()), ("aborted", mine.identity))
                self.assertFalse(laptop.link.store.account("claude_cli", work.identity)["resume"])
                # Finished: no Recover waits, which would hold every switch and every update.
                self.assertEqual((laptop.link.moves._clearing(), recover_transactions(laptop.engine.vault)), ([], []))
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                rig.nothing_lost()

    def test_claude_code_keeps_its_name_when_its_login_cant_be_taken_out(self):
        """B3 takes the name out first. When the login can't follow, the name goes back: without it the login would
        count as nobody's (CLITransaction.wrote)."""
        rig, main, laptop, work = self.lent()

        def full():
            raise OSError(28, "No space left on device")
        laptop.at(before=CREDENTIALS, do=full)
        self.assertIn("move", rig.give_back(work))
        self.assertEqual(laptop.move_state(work), "aborted")
        self.assertEqual(read_json(laptop.paths.claude_user_config)["oauthAccount"]["accountUuid"], work.identity)
        self.assertEqual((laptop.live(), rig.where(work)["on"]), (work.identity, ["Laptop"]))
        rig.nothing_lost()

    def test_a_session_that_starts_while_the_login_is_taken_out(self):
        """B4: one more look under Claude Code's locks. A session that started meanwhile keeps the login."""
        rig, main, laptop, work = self.lent()
        laptop.at(CREDENTIALS, laptop.session)
        self.assertIn("move", rig.give_back(work))
        self.assertEqual((laptop.move_state(work), laptop.live()), ("aborted", work.identity))
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        rig.nothing_lost()

    def test_a_return_that_comes_to_nothing_goes_back_into_its_app(self):
        """`resume`: B5 took the login out, then Claude said no to Seal. The ordinary switch puts it back."""
        rig, main, laptop, work = self.lent()
        rig.authority.next("rejected", mac="Laptop")
        self.assertIn("move", rig.give_back(work))
        self.assertEqual((laptop.move_state(work), laptop.live()), ("aborted", None))
        laptop.tick()
        self.assertEqual(laptop.live(), work.identity)
        self.assertFalse(laptop.link.store.account("claude_cli", work.identity)["resume"])
        rig.nothing_lost()

    def test_an_unused_sign_in_goes_back_by_itself(self):
        """§6.10: after link_return_minutes without a session it goes back, unless it is kept here. A session sets the
        count to 0, and the Main Mac says why the account came back."""
        rig, main, laptop, work = self.lent()
        laptop.engine.prefs.set_internal("link_return_minutes", 10)
        session = laptop.session()
        rig.live(700)
        self.assertEqual(rig.where(work)["on"], ["Laptop"])     # in use all along
        session.end()
        rig.live(300)
        self.assertEqual(rig.where(work)["on"], ["Laptop"])     # the count began when the session ended
        laptop.link.store.set_account("claude_cli", work.identity, keep=True)
        rig.live(700)
        self.assertEqual(rig.where(work)["on"], ["Laptop"])     # kept here
        laptop.link.store.set_account("claude_cli", work.identity, keep=False)
        rig.live(700)
        self.assertEqual(rig.where(work)["on"], ["Main"])
        self.assertIn("went_back", [window for window, _account, _args in main.link.alerts])
        rig.nothing_lost()


class DeclinedTests(TwoMacsTestCase):
    """§6.2: what each "declined" leads to. The sign-in is back on the Main Mac each time."""

    def test_a_sign_in_that_didnt_work_there(self):
        rig, main, laptop, work = self.two_macs()
        rig.authority.next("refused", mac="Laptop")
        rig.lend(work, laptop)
        rig.run()
        self.assertEqual((main.move_state(work), rig.where(work)["on"]), ("returned", ["Main"]))
        self.assertIn("unusable", [window for window, _account, _args in main.link.alerts])
        refused = rig.lend(work, laptop)                        # it works here: no more until Try Again
        self.assertIn("didn’t work on this Mac", refused["refused"])
        main.link.moves.try_again(laptop.id, "claude_cli")
        rig.lend(work, laptop)
        rig.run()
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        rig.nothing_lost()

    def test_a_sign_in_it_could_not_open(self):
        """§6.2 and A12 point 6: each try is a new move, sealed to a new key; after three in a row no more by itself."""
        rig, main, laptop, work = self.two_macs()
        from accountdeck.link import crypto
        with mock.patch.object(crypto, "open_signin", side_effect=crypto.LinkCryptoError("damaged", "unreadable")):
            rig.lend(work, laptop)
            for _ in range(6):
                rig.run()
                main.tick()
                laptop.tick()
        lends = [move for move in main.tables().moves if move["kind"] == "lend"]
        self.assertEqual([(move["state"], move["reason"]) for move in lends], [("returned", "unreadable")] * 3)
        self.assertEqual(len({move["id"] for move in lends} | {move["otk"] for move in lends}), 6)
        self.assertEqual(rig.where(work)["on"], ["Main"])
        rig.nothing_lost()

    def test_a_mac_that_cannot_decide_says_so(self):
        """N4: while a "never" condition holds on the receiver it says nothing, for 120 s at most; then "busy"."""
        rig, main, laptop, work = self.two_macs()
        with mock.patch.object(laptop.engine.updates, "_updating", return_value=True):
            rig.lend(work, laptop)
            rig.run()
            self.assertEqual(main.move_state(work), "sent")
            rig.live(130, step=130)
        self.assertEqual((main.move_state(work), rig.where(work)["on"]), ("returned", ["Main"]))
        self.assertEqual(laptop.tables().moves[-1]["reason"], "busy")
        rig.nothing_lost()

    def test_nothing_starts_by_itself_after_a_move_without_an_answer(self):
        """A10 point 6: Claude was silent to Seal. The account asks for a sign-in (§6.13), and for 10 minutes the Main
        Mac picks none by itself; an account the owner names still goes."""
        rig, main, laptop, work = self.two_macs()
        other = main.add("claude_cli", "other@example.test")
        main.engine.vault.put(main.account(work)["id"], {**main.record(work), "touched": True}, generation=False)
        rig.may_lose(work)
        rig.authority.next("lost", mac="Main")
        rig.lend(work, laptop)
        self.assertEqual(main.move_state(work), "aborted")
        picked = main.link.moves.lend(laptop.id, {"provider": "claude_cli"})
        self.assertIn("isn’t answering", picked["refused"])
        self.assertIn("renewal", rig.lend(work, laptop)["refused"])     # its stash waits to be settled
        rig.lend(other, laptop)
        rig.run()
        self.assertEqual(rig.where(other)["on"], ["Laptop"])


class NeverTests(TwoMacsTestCase):
    """§6.1's "never" conditions and §7.2: what a lend or a return waits for, and what the Main Mac never lends."""

    def test_what_the_main_mac_never_lends(self):
        rig, main, laptop, work = self.two_macs()
        home = rig.authority.sign_ins[0]
        self.assertIn("terminals are using it", rig.lend(home, laptop)["refused"])
        rig.lend(work, laptop)
        rig.run()
        other = main.add("claude_cli", "other@example.test")
        self.assertIn("already has a Claude Code account", rig.lend(other, laptop)["refused"])
        rig.nothing_lost()

    def test_a_login_under_another_accounts_name_is_in_use(self):
        """A11 point 8: Claude Code is known by its login. Here it has Work's, and `.claude.json` names Home (an older
        build's rollback put the name back alone, say). Work stays, and the terminals keep working."""
        rig, main, laptop, work = self.two_macs()
        main.use(WORK)
        config = read_json(main.paths.claude_user_config)
        config["oauthAccount"] = main.record(HOME)["oauthAccount"]
        main.paths.claude_user_config.write_bytes(json_bytes(config))
        self.assertIn("terminals are using it", rig.lend(work, laptop)["refused"])
        self.assertEqual(rig.where(work)["on"], ["Main"])
        rig.nothing_lost()

    def test_no_move_while_the_other_mac_hasnt_read_the_answer(self):
        """A12 point 3: the Laptop took Work, and the Main Mac's newest ctl still offers that lend. Were the Laptop's
        folder put back now, it would answer that offer anew: so Work stays here until the answer has been read."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        main.turn()
        laptop.turn()
        self.assertEqual(laptop.move_state(work), "took")
        self.assertIn("waiting", rig.give_back(work))
        rig.run()
        self.assertIn("move", rig.give_back(work))
        rig.run()
        self.assertEqual(rig.where(work)["on"], ["Main"])
        rig.nothing_lost()

    def test_a_removed_macs_moves_make_no_row(self):
        """M3 and §0A A18 point 2: the Main Mac answers a move of a Mac it removed `declined`, `removed`, and writes
        nothing down. Such notes once made a database 41 MB bigger."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        main.link.store.update_peer(laptop.id, removed=main.clock())
        known = len(main.tables().moves)
        self.assertIn("move", rig.give_back(work))
        laptop.turn()                           # its note leaves; that it was removed it hears later (step 5)
        main.turn()
        self.assertEqual(len(main.tables().moves), known)
        self.assertEqual([(answer["outcome"], answer["reason"]) for answer in main.link.moves.answers(laptop.id)
                          if answer["reason"] == "removed"], [("declined", "removed")])

    def test_a_removed_macs_new_moves_send_nothing_to_the_other_macs(self):
        """§0A A41 point 3 (REVIEW-END-SECURITY E3, walk_amp.py): a removed Mac that ignores its removal and goes on
        listing new moves makes the Main Mac send nothing to the other Macs; it gets its answers by the heartbeat."""
        rig = self.rig(moves=Moves)
        main, air, hostile = rig.mac("Main"), rig.mac("Air"), rig.mac("Hostile")
        main.add("claude_cli", HOME, live=True)
        rig.link(main, air, hostile)
        for mac in (main, air, hostile):
            mac.tick()
        rig.run()
        rig.partition(main, hostile)
        main.link.moves.remove(hostile.id)
        for _ in range(3):
            main.tick()
            rig.run()
        rig.partition(main, hostile, on=False)
        made_up = iter(range(1, 1000))

        def offered(_peer):
            n = next(made_up)
            return [{"id": f"{n:032x}", "kind": "lend", "provider": "claude_cli", "identity": f"made-up-{n}",
                     "main_id": None, "epoch": 1, "swap_for": None, "fingerprint": None, "otk": f"{n:016x}",
                     "sealed": base64.b64encode(b"x" * 64).decode()}]
        since = len(rig.notes)
        with mock.patch.object(hostile.link.moves, "was_removed"), mock.patch.object(hostile.link.moves, "offered",
                                                                                     offered):
            for _ in range(20):
                hostile.link.send_soon()
                hostile.turn()
                main.turn()
                main.turn()
        self.assertEqual(sum((note.mac, note.recipient) == ("Main", air.id) for note in rig.notes[since:]), 0)

    def test_a_power_cut_right_after_the_note_left(self):
        """N11: the note with the sign-in has left, and the power goes. What made it `sent` is on the disk before
        (core.full_sync), so the Main Mac doesn't start with its own copy back."""
        rig, main, laptop, work = self.two_macs()
        with main.crash(after="note:ctl", power=True, when=lambda: main.move_state(work) == "sent"):
            rig.lend(work, laptop)
            rig.run()
        rig.run()
        main.start()
        rig.run()
        rig.live(60)
        self.assertEqual((main.move_state(work), rig.where(work)["on"]), ("took", ["Laptop"]))
        rig.nothing_lost()


class CodexTests(TwoMacsTestCase):
    def test_a_codex_that_may_still_have_it_holds_it_here(self):
        """§6.10: Codex reads its login when it starts. After a `codex login` by hand every Codex that ran with the
        account before may still have it, and it isn't lent until the last of them has ended."""
        rig, main, laptop, work = self.two_macs("codex")
        home = rig.authority.sign_ins[0]
        main.tick()
        session = main.session("codex")
        main.tick()
        main.type_login("codex", "other@example.test")
        main.tick()
        self.assertIn("may still use it", rig.lend(home, laptop)["refused"])
        self.assertIn("move", rig.lend(work, laptop))           # nothing ran with it
        rig.run()
        session.end()
        main.tick()
        rig.give_back(work)
        rig.run()
        self.assertIn("move", rig.lend(home, laptop))
        rig.run()
        self.assertEqual(rig.where(home)["on"], ["Laptop"])
        rig.nothing_lost()


class CodexProofTests(TwoMacsTestCase):
    """SPEC §0A A18 point 3: a Codex sign-in that another Mac sends is not believed on its word. The Laptop, in the
    wrong hands, gives Work back with an access token whose end it made up."""

    def forged(self, days, *, refresh=None):
        """Work, lent to the Laptop, whose sign-in there now says it ends in `days` days. A thief would keep the real
        refresh token; `refresh` makes that up too."""
        rig, main, laptop, work = self.two_macs("codex")
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        record = laptop.record(work, "codex")
        claims = codex.jwt_claims(record["tokens"]["access_token"])
        tokens = {**record["tokens"], "access_token": unsigned_jwt({**claims, "exp": int(laptop.clock() + days * 86400)})}
        if refresh:
            tokens["refresh_token"] = refresh
        forged = {**record, "tokens": tokens}
        laptop.plant(laptop.account(work, "codex")["id"], forged)
        laptop.store_login("codex", forged)
        return rig, main, laptop, work, forged

    def test_an_end_further_off_than_any_is_not_believed(self):
        """b: R3 declines it, before any look, so also while Codex gives no answer. As a stored one it has no freshness,
        so it replaces nothing."""
        rig, main, laptop, work, forged = self.forged(1000)
        with mock.patch.object(main.engine.providers["codex"], "usage", side_effect=DeckError("No Codex.", "not_installed")):
            self.assertIn("move", rig.give_back(work))
            rig.run()
        self.assertEqual((main.tables().moves[-1]["state"], main.tables().moves[-1]["reason"]), ("declined", "unusable"))
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        self.assertIsNone(codex.freshness(forged, main.clock()))
        self.assertIsNotNone(codex.freshness(main.record(HOME, "codex"), main.clock()))
        rig.nothing_lost()

    def test_a_look_that_is_refused_declines_it(self):
        """a: its access token says it has more than an hour left, so the look must answer, and it is refused."""
        rig, main, laptop, work, _forged = self.forged(30)
        rig.give_back(work)
        rig.run()
        self.assertEqual((main.tables().moves[-1]["state"], main.tables().moves[-1]["reason"]), ("declined", "unusable"))
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        rig.nothing_lost()

    def test_one_that_came_without_an_answer_is_renewed_at_the_next_read(self):
        """a and d: Codex gave no answer, so it was taken unconfirmed. The next read is refused although the access token
        says 30 days: one renewal at once tells. With the real refresh token it works again; with a made-up one the
        account asks for a sign-in."""
        for made_up in (False, True):
            with self.subTest(made_up=made_up):
                rig, main, laptop, work, _forged = self.forged(30, refresh="made-up-refresh" if made_up else None)
                adapter = main.engine.providers["codex"]
                with mock.patch.object(adapter, "usage", side_effect=DeckError("Install Codex CLI.", "not_installed")):
                    laptop.link.moves.give_back("codex", work.identity, reason="manual")     # the rig can't tell it
                    rig.run()
                self.assertEqual(main.move_state(work), "took")
                key = main.account(work, "codex")["id"]
                main.engine.accounts.read(key, active_identity=main.engine.active_identity)
                row = main.account(work, "codex")
                if made_up:
                    self.assertEqual(row["credential_state"], "reauth_required")
                else:
                    self.assertIsNotNone(rig.authority.admit("Main", main.record(work, "codex")["tokens"]["access_token"]))
                    self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost(*[work] * made_up)



LAMBDA = "lambda@example.test"


class DeliverTestCase(TwoMacsTestCase):
    def signed_in(self, mac, email, provider="claude_cli", **how):
        """Add as a person does it on that Mac, to its end: the sign-in window takes the login and it is placed."""
        sign_in = mac.sign_in(email, provider=provider, **how)
        for _ in range(3):
            mac.tick()
        mac.engine.runner.wait(30)
        return sign_in

    def row(self, mac, sign_in):
        return mac.engine.store.find(sign_in.provider, sign_in.identity)


class DeliverTests(DeliverTestCase):
    """SPEC §6.5: a sign-in made on a Linked Mac goes to the Main Mac, sealed, and is never used on the way."""

    def test_a_new_account_goes_to_the_main_mac_and_waits_for_the_owner_there(self):
        """§6.5 and §0A A18 point 1, A21: the row it makes on the Main Mac is marked with the Laptop and not accepted;
        its e-mail is only what the provider said there (Claude Code's proof names it, Codex's doesn't)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, _work = self.two_macs(provider)
                lam = self.signed_in(laptop, LAMBDA, provider)
                rig.run()
                laptop.tick()
                rig.run()
                self.assertEqual(rig.where(lam)["on"], ["Main"])
                self.assertIsNone(self.row(laptop, lam))
                row = self.row(main, lam)
                brought = row["flags"]["brought"]
                self.assertEqual((brought["mac"], brought["name"], brought["accepted"]), (laptop.id, "Laptop", None))
                self.assertEqual(row["email"], LAMBDA if provider == "claude_cli" else "")
                self.assertEqual((laptop.move_state(lam), main.move_state(lam)), ("took", "took"))
                self.assertEqual([args["waits"] for window, _key, args in laptop.link.alerts if window == "delivered"],
                                 [True])
                rig.nothing_lost()

    def test_delivered_says_it_waits_only_while_the_main_mac_asks_the_owner(self):
        """§6.5: `waits` follows the deck's own `accept_new` (the Main Mac's `link_accept_new`, a setting of its own)."""
        for accept in (True, False):
            with self.subTest(accept=accept):
                rig, main, laptop, _work = self.two_macs()
                laptop.link.deck = {**laptop.link.deck, "accept_new": accept}
                self.signed_in(laptop, LAMBDA)
                rig.run()
                self.assertEqual([args["waits"] for window, _key, args in laptop.link.alerts if window == "delivered"],
                                 [accept])

    def test_a_codex_account_learns_its_e_mail_from_a_renewal_there(self):
        """§0A A21 point 2: what the Laptop's login says is the note's word. The Main Mac's own renewal is the
        provider's."""
        rig, main, laptop, _work = self.two_macs("codex")
        lam = self.signed_in(laptop, LAMBDA, "codex")
        rig.run()
        row = self.row(main, lam)
        self.assertEqual(row["email"], "")
        main.engine.accounts.renew_codex(row, main.engine.vault.get(row["id"]))
        self.assertEqual(self.row(main, lam)["email"], LAMBDA)
        rig.nothing_lost()

    def test_one_that_waits_is_lent_only_to_the_mac_that_brought_it(self):
        """§0A A18 point 1 b (G0), named or chosen by the Main Mac (`lend_pick(to=)`)."""
        rig = self.rig(moves=Moves)
        main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
        main.add("claude_cli", HOME, live=True)
        rig.link(main, laptop, air)
        rig.run()
        lam = self.signed_in(laptop, LAMBDA)
        rig.run()
        laptop.tick()
        rig.run()
        key = self.row(main, lam)["id"]
        refused = main.link.moves.lend(air.id, {"provider": "claude_cli", "account": key})
        self.assertEqual(refused, {"refused": "Accept lambda on Main first."})
        main.tick()                             # so that Home, live here, is no choice
        self.assertIn("refused", main.link.moves.lend(air.id, {"provider": "claude_cli"}))
        self.assertIn("move", main.link.moves.lend(laptop.id, {"provider": "claude_cli"}))
        rig.run()
        self.assertEqual(rig.where(lam)["on"], ["Laptop"])
        rig.nothing_lost()

    def test_one_mac_brings_only_so_many(self):
        """§0A A18 point 1 i: one past BROUGHT_MAX is declined `capacity` and stays on the Laptop as an account it holds
        (`adopted`, §6.2); with `link_accept_new` off it is accepted as it comes, and the count is of the last day."""
        for ask in (True, False):
            with self.subTest(ask=ask), mock.patch.object(protocol, "BROUGHT_MAX", 1):
                rig, main, laptop, _work = self.two_macs()
                main.engine.prefs.update({"link_accept_new": ask})
                first = self.signed_in(laptop, LAMBDA)
                rig.run()
                second = self.signed_in(laptop, "mu@example.test")
                rig.run()
                laptop.tick()
                rig.run()
                self.assertEqual((rig.where(first)["on"], rig.where(second)["on"]), (["Main"], ["Laptop"]))
                self.assertEqual(laptop.tables().moves[-1]["reason"], "capacity")
                self.assertEqual(laptop.link.store.account("claude_cli", second.identity)["status"], "adopted")
                self.assertIn("Main has 1 accounts from this Mac to accept first.",
                              [notice["message"] for notice in laptop.engine.notices])
                accepted = self.row(main, first)["flags"]["brought"]["accepted"]
                self.assertEqual(accepted is None, ask)
                rig.nothing_lost()

    def test_a_new_sign_in_of_an_account_held_here_stays_here(self):
        """§6.5: this Mac holds the account (it borrowed it), so the new sign-in replaces its record here, as Sign In
        Again does, and nothing goes to the Main Mac."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        again = self.signed_in(laptop, WORK)
        rig.run()
        self.assertEqual(rig.where(again)["on"], ["Laptop"])
        self.assertEqual([move["kind"] for move in laptop.tables().moves], ["lend"])
        rig.nothing_lost(work)

    def test_one_that_waits_beside_a_return_is_decided_when_the_return_ends(self):
        """§0A A10: the delivery stays in `freezing` while the return of its account is open. The return comes back:
        it is decided anew, and goes to the Main Mac, which holds the account by then."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        main.stop()
        rig.give_back(work)
        rig.run()
        again = self.signed_in(laptop, WORK)
        self.assertEqual([move["state"] for move in laptop.tables().moves if move["kind"] == "deliver"], ["freezing"])
        self.assertEqual(rig.where(again)["under way"] != [], True)
        main.start()
        rig.run()
        laptop.tick()
        rig.run()
        self.assertEqual(rig.where(again)["on"], ["Main"])
        self.assertEqual([move["state"] for move in laptop.tables().moves if move["kind"] == "deliver"], ["took"])
        self.assertEqual([args["waits"] for window, _key, args in laptop.link.alerts if window == "delivered"],
                         [False])                # the Main Mac has Work: nothing waits there
        rig.nothing_lost(work)

    def test_the_main_macs_own_add_of_an_account_another_mac_has(self):
        """§6.5, §0A A11 point 7: the Laptop has Work and is there, so the new sign-in is put away; it is silent, so the
        Main Mac takes it as Sign In Again, at a new epoch."""
        for silent in (False, True):
            with self.subTest(silent=silent):
                rig, main, laptop, work = self.two_macs()
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                if silent:
                    laptop.stop()
                    rig.live(protocol.OFFLINE_AFTER + 60, step=300)
                again = self.signed_in(main, WORK)
                rig.run()
                if silent:
                    self.assertEqual(rig.where(again)["on"], ["Main"])
                    link = main.link.store.account("claude_cli", work.identity)
                    self.assertEqual((link["holder"], link["status"]), (main.id, "held"))
                    self.assertGreater(link["epoch"], main.tables().moves[0]["epoch"])
                else:
                    self.assertEqual((rig.where(again)["on"], len(rig.where(again)["put away"])), ([], 1))
                    self.assertEqual(rig.where(work)["on"], ["Laptop"])
                self.assertEqual(main.tables().moves[-1]["state"], "aborted")
                rig.nothing_lost(again)


class DeliveryDeclinedTests(DeliverTestCase):
    """§6.2, the delivery column: only `taken` deletes the new sign-in."""

    def declined(self, reason, provider="claude_cli"):
        """The Laptop's new account, which the Main Mac declines `reason` once, at R1."""
        rig, main, laptop, _work = self.two_macs(provider)
        lam = laptop.sign_in(LAMBDA, provider=provider)
        if reason == "taken":
            rig.may_lose(lam)               # the Main Mac says it has it, and here it doesn't
        moves, real, said = main.link.moves, main.link.moves._refuses_delivery, []

        def once(peer, offer):
            if said:
                return real(peer, offer)
            said.append(offer["id"])
            return reason
        with mock.patch.object(moves, "_refuses_delivery", side_effect=once):
            for _ in range(3):
                laptop.tick()
            laptop.engine.runner.wait(30)
            rig.run()
            laptop.tick()
            rig.run()
        self.assertEqual((main.tables().moves[0]["state"], main.tables().moves[0]["reason"]), ("declined", reason))
        return rig, main, laptop, lam

    def deliveries(self, mac):
        return [(move["state"], move["reason"]) for move in mac.tables().moves if move["kind"] == "deliver"]

    def test_taken_deletes_it(self):
        rig, _main, laptop, lam = self.declined("taken")
        self.assertEqual(self.deliveries(laptop), [("returned", "taken")])
        self.assertEqual(rig.where(lam), {"on": [], "under way": [], "put away": [], "lost": True})
        self.assertFalse(list(laptop.engine.vault.root.glob("link-out-*")))

    def test_held_elsewhere_puts_it_away(self):
        rig, _main, laptop, lam = self.declined("held_elsewhere")
        self.assertEqual((rig.where(lam)["on"], len(rig.where(lam)["put away"])), ([], 1))
        self.assertIn("put_away", [window for window, _key, _args in laptop.link.alerts])
        rig.nothing_lost(lam)

    def test_busy_sends_the_same_sign_in_again_after_a_pause(self):
        rig, main, laptop, lam = self.declined("busy")
        self.assertEqual(self.deliveries(laptop), [("returned", "busy"), ("freezing", None)])
        rig.live(protocol.RETURN_RETRY - 60, step=60)
        self.assertEqual(rig.where(lam)["on"], [])
        rig.live(180, step=60)
        self.assertEqual(rig.where(lam)["on"], ["Main"])
        self.assertEqual(self.deliveries(laptop), [("returned", "busy"), ("took", None)])
        rig.nothing_lost()

    def test_unusable_keeps_it_here(self):
        """Claude Code: the Main Mac is marked, and nothing goes there by itself. Codex: the answer is about the sign-in
        alone (§0A A18), so no Mac is marked, and its reading here is due at once (§0A A24 point 2, N71)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider), mock.patch.object(
                    Moves, "_read_soon", autospec=True, side_effect=Moves._read_soon) as read_soon:
                rig, main, laptop, lam = self.declined("unusable", provider)
                self.assertEqual(rig.where(lam)["on"], ["Laptop"])
                link = laptop.link.store.account(provider, lam.identity)
                self.assertEqual((link["holder"], link["status"]), (laptop.id, "adopted"))
                marked = laptop.link.store.peer(main.id)["info"].get("unusable") or {}
                self.assertEqual(provider in marked, provider == "claude_cli")
                asked = [key for moves, key in (call.args for call in read_soon.call_args_list)
                         if moves is laptop.link.moves]
                self.assertEqual(asked, [self.row(laptop, lam)["id"]] if provider == "codex" else [])
                rig.nothing_lost()

    def test_any_other_keeps_it_here(self):
        for reason in ("unverified", "version", "removed"):
            with self.subTest(reason=reason):
                rig, _main, laptop, lam = self.declined(reason)
                self.assertEqual(rig.where(lam)["on"], ["Laptop"])
                self.assertEqual(laptop.link.store.account("claude_cli", lam.identity)["status"], "adopted")
                rig.nothing_lost()


class BesideADeclinedReturnTests(TwoMacsTestCase):
    """§6.5 and §0A A10 (P8-1): a sign-in made on the Laptop while its return of the account is open waits as a
    delivery; the Main Mac declines the return, and the Laptop has the account back."""

    def beside(self, provider="claude_cli"):
        """(rig, Main, Laptop, Work, the new sign-in): the Main Mac declines `unusable`, as its look at the sign-in that
        went back is refused there, while the Laptop's works."""
        rig, main, laptop, work = self.two_macs(provider)
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        main.stop()
        self.assertIn("move", rig.give_back(work))
        rig.run()
        again = laptop.sign_in(WORK, provider=provider)
        for _ in range(3):
            laptop.tick()
        self.assertEqual([move["state"] for move in laptop.tables().moves if move["kind"] == "deliver"], ["freezing"])
        rig.authority.refuse(work.identity, "Main")
        main.start()
        for _ in range(4):
            rig.run()
            for mac in (main, laptop):
                mac.tick()
        return rig, main, laptop, work, again

    def test_the_new_sign_in_replaces_the_one_that_came_back(self):
        """Whatever the Laptop's question to Claude (whose fault, §7.2) did to the one that came back: renewed there, it
        looked newer, and the new one was dropped. Now the new one is in the record, the one that came back is put
        away while it works (§0A A27 point 1), and the Main Mac is marked as the decline says (Claude Code)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, again = self.beside(provider)
                self.assertEqual([(move["kind"], move["state"]) for move in laptop.tables().moves],
                                 [("lend", "took"), ("return", "returned"), ("deliver", "aborted")])
                self.assertEqual((rig.where(again)["on"], [place.partition(":")[0] for place in rig.where(work)[
                    "put away"]]), (["Laptop"], ["Laptop"]))
                marked = laptop.link.store.peer(main.id)["info"].get("unusable") or {}
                self.assertEqual(provider in marked, provider == "claude_cli")
                rig.nothing_lost()


class UnnamedDeliveryTests(DeliverTestCase):
    """§0A A34 point 5 (REVIEW-SECURITY-2 V7, its walk `x_delivery_owner.py`): a Claude Code sign-in that Claude hasn't
    named never replaces one that works on the Main Mac. It goes into a row whose own doesn't work, unnamed, as before;
    and every delivery from another Mac leaves a line in the Main Mac's history that says what became of it."""

    def forged(self, rig, main, laptop, work, email="evil@example.test", *, answers=False, checked=True, keyless=False,
               lost=False):
        """A Laptop in the wrong hands delivers a login of an account of its own, written as Work's. The Main Mac renews
        it (it is a real login), and its lookup of whose it is gets no answer, unless `answers`. Its SignIn. Not
        `checked`: where that login ends up filed under Work by the forgery itself (on the Laptop, which keeps a
        declined one, or in a row whose own sign-in doesn't work), the rig's check would stop at it. `keyless`: the
        record has no `fingerprint` key; `lost`: the Main Mac's renewal of it gets no answer."""
        if not checked:
            rig.check = lambda *args, **kwargs: None
        evil, (credentials, account) = rig.authority.sign_in("claude_cli", email)
        record = profile(credentials, {**account, "accountUuid": work.identity, "emailAddress": WORK}, laptop.clock())
        if not answers:
            adapter = main.engine.cli.adapter
            asks = adapter.http

            def http(method, url, *, token=None, **how):
                if (method, url) == ("GET", OAUTH_PROFILE_URL) and rig.authority.admit(main.name, token) is evil:
                    raise ProviderError(classify_http(url, 403), http=403, meta={"status": 403, "class": "4xx"})
                return asks(method, url, token=token, **how)
            adapter.http = http
        rig.may_lose(evil)
        if keyless:
            del record["fingerprint"]
        if lost:
            rig.authority.next("lost", mac=main.name, identity=evil.identity)
        laptop.link.moves.deliver("claude_cli", record, discard=lambda: None)
        for _ in range(4):
            rig.run()
            laptop.tick()
            main.tick()
        rig.run()
        return evil

    @staticmethod
    def lines(main):
        return [event["message"] for event in reversed(main.engine.store.events(50)) if "Laptop sent" in event["message"]]

    def test_one_that_claude_does_not_name_is_put_away(self):
        """The review's walk. Before, it went into Work's record unconfirmed, and its owner's own login went out of use."""
        rig, main, laptop, work = self.two_macs()
        before, label = main.record(work)["fingerprint"], main.account(work)["label"]
        evil = self.forged(rig, main, laptop, work)
        (away,) = [main.link.moves._record("link-retired-" + name) for name in main.link.moves._ids("link-retired-")]
        self.assertEqual((main.record(work)["fingerprint"], away["unnamed"], [(move["kind"], move["state"]) for move in (
            main.tables().moves)]), (before, True, [("deliver", "took")]))
        self.assertEqual(self.lines(main), [f"Laptop sent a sign-in for {label} that Claude didn’t confirm as this "
                                            "account’s. The one on this Mac works, so the one that came was put away."])
        main.use(WORK)
        self.assertEqual(main.live(), work.identity)
        rig.nothing_lost(evil)                          # the forged one lies put away

    def test_one_without_its_fingerprint_whose_renewal_gets_no_answer(self):
        """The lead's reading of `90314e8`: a sealed record may carry no `fingerprint` key, and after a renewal that gets
        no answer it goes on as it came. The key is the one its credentials give, and only a `verified` that is there
        names a sign-in: it is put away unnamed, the stored one stays, and the move ends. Before, None read as named,
        and saving it failed on the missing key at each pass, so the move never ended."""
        rig, main, laptop, work = self.two_macs()
        before = main.record(work)["fingerprint"]
        evil = self.forged(rig, main, laptop, work, keyless=True, lost=True)
        (away,) = [main.link.moves._record("link-retired-" + name) for name in main.link.moves._ids("link-retired-")]
        self.assertEqual((main.record(work)["fingerprint"], away["unnamed"], [(move["kind"], move["state"]) for move in (
            main.tables().moves)]), (before, True, [("deliver", "took")]))
        self.assertEqual(away["record"]["fingerprint"], main.tables().moves[0]["fingerprint"])
        self.assertEqual([place.partition(":")[0] for place in rig.where(evil)["put away"]], ["Main"])
        rig.nothing_lost(evil)

    def test_the_next_one_is_declined_while_one_lies_put_away(self):
        """They don't pile up: one put away for each account, and the next is declined `unverified`. Before, three of
        them pushed Work's own login out of its three generations."""
        rig, main, laptop, work = self.two_macs()
        before, label = main.record(work)["fingerprint"], main.account(work)["label"]
        for number in range(2):
            self.forged(rig, main, laptop, work, f"evil{number}@example.test", checked=False)
        self.assertEqual([(move["state"], move["reason"]) for move in main.tables().moves], [
            ("took", None), ("declined", "unverified")])
        self.assertEqual((main.record(work)["fingerprint"], len(main.link.moves._ids("link-retired-"))), (before, 1))
        self.assertEqual(self.lines(main)[1:], [f"Laptop sent a new sign-in for {label}. It wasn’t taken."])

    def test_one_claude_names_as_another_account_s_is_declined(self):
        """The review's control: with the lookup answering, the sign-in is another account's, and is declined."""
        rig, main, laptop, work = self.two_macs()
        before, label = main.record(work)["fingerprint"], main.account(work)["label"]
        self.forged(rig, main, laptop, work, answers=True, checked=False)
        self.assertEqual(([(move["state"], move["reason"]) for move in main.tables().moves], main.record(work)[
            "fingerprint"]), ([("declined", "unusable")], before))
        self.assertIn("wrong_account", [window for window, _key, _args in main.link.alerts])
        self.assertEqual(self.lines(main), [f"Laptop sent a new sign-in for {label}. It wasn’t taken."])

    def test_into_one_that_does_not_work_it_goes_unnamed(self):
        """Work's own sign-in on the Main Mac has ended: the one that came goes into its row, not confirmed, as before."""
        rig, main, laptop, work = self.two_macs()
        label = main.account(work)["label"]
        work.ended = "by its owner"
        rig.live(9 * 3600, step=3600)                   # Work isn't in use, so its renewal is tried, and refused
        self.assertIn(("claude_cli", work.identity), main.asks())
        evil = self.forged(rig, main, laptop, work, checked=False)
        record = main.record(work)
        self.assertEqual((rig.where(evil)["on"], record.get("verified") == record["fingerprint"]), (["Main"], False))
        self.assertEqual(self.lines(main), [f"Laptop sent a new sign-in for {label}. This Mac uses it now."])

    def test_made_up_deliveries_leave_an_earlier_line_in_the_history(self):
        """§0A A38 point 5 (REVIEW-SECURITY-3 W1, its `x_delivery_lines.py`), with A34 point 4: the Laptop sends a Codex
        sign-in of Work, put away here with its line; then, in the wrong hands, 40 notes of 16 made-up deliveries each,
        new ids for accounts nobody has, sealed to nothing. Before, each left a line straight in the history, around
        that Mac's lines an hour, and the 500 lines it keeps lost the first one; and each made a row. Now their lines
        count in the Laptop's hour, and once 64 ended untaken in a day the rest make no row; one refused at once for an
        account this Mac doesn't have leaves no line."""
        rig, main, laptop, work = self.two_macs("codex")
        label = main.account(work, "codex")["label"]
        self.signed_in(laptop, WORK, "codex")
        rig.run()
        laptop.tick()
        rig.run()
        first = f"Laptop sent a new sign-in for {label}. The one on this Mac works, so the new one was put away."
        self.assertEqual(self.lines(main), [first])

        def offered(_peer):
            return [{"id": os.urandom(16).hex(), "kind": "deliver", "provider": "codex", "identity": os.urandom(16).hex(),
                     "main_id": None, "epoch": 1, "swap_for": None, "fingerprint": os.urandom(4).hex(),
                     "otk": os.urandom(8).hex(), "sealed": base64.b64encode(os.urandom(64)).decode()}
                    for _ in range(protocol.MOVES_MAX)]
        with mock.patch.object(laptop.link.moves, "offered", offered):
            for _ in range(40):
                laptop.link.send_soon()
                rig.run()
                main.tick()
                rig.run()
        lines = [event["message"] for event in main.engine.store.events(1000)]
        unknown = "Laptop sent a sign-in of an account this Mac doesn’t have. It wasn’t taken."
        rows = len([move for move in main.tables().moves if move["giver"] == laptop.id])
        self.assertEqual((first in lines, lines.count(unknown), rows), (True, AFAR_LINES - 1, 1 + CLOSED_A_DAY + 1))
        self.assertEqual(len([line for line in lines if line.startswith("Laptop sent many sign-ins today")]), 1)
        refused = {"id": "c" * 32, "kind": "deliver", "provider": "codex", "identity": "nobody", "main_id": None,
                   "epoch": 1, "swap_for": None, "fingerprint": None, "otk": None}
        rig.pass_time(86400 + 60)
        with mock.patch.object(main.link.moves, "_refuses", lambda _peer, _offer: "capacity"):
            main.link.moves.on_moves(laptop.id, [refused])
        self.assertEqual(([move["reason"] for move in main.tables().moves if move["id"] == "c" * 32],
                          [event["message"] for event in main.engine.store.events(1000)].count(unknown)),
                         (["capacity"], AFAR_LINES - 1))
        rig.nothing_lost()

    def test_a_codex_one_beside_one_that_works_is_put_away_with_a_line(self):
        """Codex as before (§0A A18 point 3 c), now with its line."""
        rig, main, laptop, work = self.two_macs("codex")
        label = main.account(work, "codex")["label"]
        again = self.signed_in(laptop, WORK, "codex")
        rig.run()
        laptop.tick()
        rig.run()
        self.assertEqual((rig.where(work)["on"], [place.partition(":")[0] for place in rig.where(again)["put away"]]),
                         (["Main"], ["Main"]))
        self.assertEqual(self.lines(main), [f"Laptop sent a new sign-in for {label}. The one on this Mac works, so the "
                                            "new one was put away."])
        rig.nothing_lost()


class DeliverMoreTests(DeliverTestCase):
    def beside_a_return(self):
        """(rig, Main, Laptop, Work's SignIn): the Laptop borrowed Work and gives it back while the Main Mac is away, so
        a delivery of Work waits there in `freezing` (§0A A10)."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        main.stop()
        rig.give_back(work)
        rig.run()
        return rig, main, laptop, work

    def deliveries(self, mac):
        return [move for move in mac.tables().moves if move["kind"] == "deliver"]
    def test_a_codex_sign_in_never_replaces_one_that_works_on_the_main_mac(self):
        """§0A A18 point 3 c: it is put away there, and "took" closes the delivery with its fingerprint and epoch. A dead
        one is replaced by any other (§0A A14)."""
        for dead in (False, True):
            with self.subTest(dead=dead):
                rig, main, laptop, work = self.two_macs("codex")
                key, stored = main.account(work, "codex")["id"], main.record(work, "codex")
                if dead:
                    main.engine.store.update(key, credential_state="reauth_required")
                again = self.signed_in(laptop, WORK, "codex")
                rig.run()
                laptop.tick()
                rig.run()
                took = main.tables().moves[-1]
                self.assertEqual((took["state"], took["fingerprint"]), ("took", laptop.tables().moves[-1]["fingerprint"]))
                self.assertEqual(main.link.store.account("codex", work.identity)["epoch"], took["epoch"])
                self.assertEqual(laptop.move_state(again), "took")
                if dead:
                    self.assertEqual(rig.where(again)["on"], ["Main"])
                else:
                    self.assertEqual(main.record(work, "codex"), stored)
                    self.assertEqual((rig.where(again)["on"], len(rig.where(again)["put away"])), ([], 1))
                    self.assertTrue(main.link.store.taken(took["fingerprint"]))
                rig.nothing_lost(*[again] * (not dead))

    def test_a_removed_mac_s_delivery_is_never_written_down(self):
        """§6.9 M3, §0A A18 point 2: the Main Mac answers `removed` and keeps no row of it; the Laptop keeps it. The
        answer goes with the heartbeat (§0A A41 point 3)."""
        rig, main, laptop, _work = self.two_macs()
        main.link.store.update_peer(laptop.id, removed=main.clock())
        lam = self.signed_in(laptop, LAMBDA)
        with mock.patch.object(laptop.link.moves, "was_removed"):      # what it does then is step 5's
            rig.run()
            laptop.tick()
            rig.run()
            rig.live(protocol.HEARTBEAT + 60)
        self.assertEqual(main.tables().moves, [])
        self.assertEqual([(move["state"], move["reason"]) for move in laptop.tables().moves], [("returned", "removed")])
        self.assertEqual(rig.where(lam)["on"], ["Laptop"])
        rig.nothing_lost()

    def test_a_sign_in_window_stores_its_login_once(self):
        """§0A A11 point 7: the same login found again (its folder wasn't cleaned up) makes no second delivery: while
        it waits, it is the same one; once it went, it is not new."""
        rig, main, laptop, work = self.beside_a_return()
        again = self.signed_in(laptop, WORK)
        delivery, = self.deliveries(laptop)
        record = laptop.engine.vault.get("link-out-" + delivery["id"])["record"]
        for _ in range(2):
            self.assertEqual(laptop.link.moves.deliver("claude_cli", record, discard=lambda: None)["move"],
                             delivery["id"])
        main.start()
        rig.run()
        laptop.tick()
        rig.run()
        self.assertEqual(laptop.link.moves.deliver("claude_cli", record, discard=lambda: None), {"kept": None})
        self.assertEqual([move["state"] for move in self.deliveries(laptop)], ["took"])
        self.assertEqual(rig.where(again)["on"], ["Main"])
        rig.nothing_lost(work)

    def test_a_newer_sign_in_takes_the_place_of_one_that_waits(self):
        """§6.5 D1: while a delivery waits the owner signs in once more; only the newer one goes."""
        rig, main, laptop, work = self.beside_a_return()
        first = self.signed_in(laptop, WORK)
        rig.may_lose(first)
        second = self.signed_in(laptop, WORK)
        self.assertEqual([move["state"] for move in self.deliveries(laptop)], ["aborted", "freezing"])
        main.start()
        rig.run()
        laptop.tick()
        rig.run()
        self.assertEqual([move["state"] for move in self.deliveries(laptop)], ["aborted", "took"])
        self.assertEqual(rig.where(second)["on"], ["Main"])
        rig.nothing_lost(first, work)

    def test_the_mark_follows_the_sign_in(self):
        """§0A A24 point 4, N72: a sign-in that another Mac puts into a row that waits makes that Mac the one that
        brought it: into the Main Mac's own copy, or into the row while the Laptop has it and is silent."""
        for lent in (False, True):
            with self.subTest(lent=lent):
                rig = self.rig(moves=Moves)
                main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
                main.add("claude_cli", HOME, live=True)
                rig.link(main, laptop, air)
                rig.run()
                first = self.signed_in(laptop, LAMBDA)
                rig.run()
                laptop.tick()
                rig.run()
                if lent:
                    main.link.moves.lend(laptop.id, {"provider": "claude_cli", "account": self.row(main, first)["id"]})
                    rig.run()
                    laptop.tick()
                    laptop.stop()
                    rig.live(protocol.OFFLINE_AFTER + 60, step=300)
                again = self.signed_in(air, LAMBDA)
                rig.run()
                air.tick()
                rig.run()
                self.assertEqual(rig.where(again)["on"], ["Main"])
                mark = self.row(main, again)["flags"]["brought"]
                self.assertEqual((mark["mac"], mark["name"], mark["accepted"]), (air.id, "Air", None))
                rig.nothing_lost()

    def test_an_add_that_goes_on_again_leaves_no_copy_of_itself_put_away(self):
        """§0A A28 point 1, N77, its last part: the Main Mac's own Add of Work was put away, and the database put back
        from before it, so it goes on (played here by its put-away copy, laid beside the Add). The Laptop has Work and
        hasn't answered since the start, so the Add waits. Once the Laptop counts as silent it is taken, and once Work
        is back it is saved over the login that came back if it ends later (`older`). Its put-away copy goes with it;
        one that ends sooner isn't saved, and its copy stays put away."""
        for back in (None, "later", "sooner"):
            with self.subTest(back=back):
                rig, main, laptop, work = self.two_macs()
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                laptop.stop()
                main.restart()
                again = self.signed_in(main, WORK)
                add, moves = main.tables().moves[-1], main.link.moves
                self.assertEqual((add["kind"], add["closed"], rig.where(again)["on"]), ("deliver", None, []))
                moves._put_away(add["id"], "claude_cli", work.identity, moves._record("link-out-" + add["id"])["record"])
                if back:
                    if back == "later":
                        rig.authority.access["claude_cli"] = 3600       # the login that comes back ends in an hour
                    laptop.start()
                    rig.run()
                    rig.give_back(work)
                    rig.run()
                    main.tick()
                else:
                    rig.live(protocol.OFFLINE_AFTER + 60, step=300)
                self.assertEqual(main.link.store.move(add["id"])["state"], "aborted")
                if back == "sooner":
                    self.assertEqual((rig.where(again)["on"], len(rig.where(again)["put away"])), ([], 1))
                    self.assertEqual(rig.where(work)["on"], ["Main"])
                else:
                    self.assertEqual((rig.where(again)["on"], rig.where(again)["put away"]), (["Main"], []))
                rig.nothing_lost(work)

    def test_a_linked_mac_s_add_that_comes_back_leaves_no_copy_of_itself_put_away(self):
        """§0A A28 point 1 on a Linked Mac: its Add of an account the Main Mac has no room for comes back to it
        (`capacity`), and the put-away copy that a database put back left beside it goes."""
        rig, main, laptop, work = self.two_macs()
        moves, real = laptop.link.moves, laptop.link.moves._adopt_delivery

        def beside(move, out, reason):
            moves._put_away(move["id"], move["provider"], move["identity"], out["record"])
            return real(move, out, reason)
        with mock.patch.object(protocol, "BROUGHT_MAX", 0), mock.patch.object(moves, "_adopt_delivery", side_effect=beside):
            mine = self.signed_in(laptop, "own@example.test")
            rig.run()
            laptop.tick()
            rig.run()
        self.assertEqual(laptop.link.store.account("claude_cli", mine.identity)["status"], "adopted")
        self.assertEqual((rig.where(mine)["on"], rig.where(mine)["put away"]), (["Laptop"], []))
        rig.nothing_lost()

    def test_the_main_mac_s_own_add_once_decided_is_named_by_its_move(self):
        """§0A A24 point 3, N73: the account is held here at the Add's epoch, so the ledger item names the Add's move."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        laptop.stop()
        rig.live(protocol.OFFLINE_AFTER + 60, step=300)
        self.signed_in(main, WORK)
        add = main.tables().moves[-1]
        link = main.link.store.account("claude_cli", work.identity)
        self.assertEqual((add["kind"], add["state"], add["giver"], add["receiver"]), ("deliver", "aborted", main.id, main.id))
        self.assertEqual((link["holder"], link["epoch"]), (main.id, add["epoch"]))
        self.assertGreater(add["epoch"], main.tables().moves[0]["epoch"])
        held = main.link.keyring.load_ledger().held
        self.assertEqual(held[protocol.account_ref("claude_cli", work.identity)].move, add["id"])


class BroughtTests(DeliverTestCase):
    """Review F1 (§6.5, §7.4; §0A A18 point 1, A23 point 3): whatever the move's kind, a sign-in that another Mac puts
    into no row of the Main Mac, or into the frozen row that only shows that Mac's own holding, is brought."""

    def own(self, rig, laptop, email, provider):
        """An account of the Laptop's own that the Main Mac never had: its delivery was declined `capacity`, so the
        Laptop holds it `adopted` (§6.2)."""
        with mock.patch.object(protocol, "BROUGHT_MAX", 0):
            who = self.signed_in(laptop, email, provider)
            rig.run()
            laptop.tick()
            rig.run()
        link = laptop.link.store.account(provider, who.identity)
        self.assertEqual((link["status"], rig.where(who)["on"]), ("adopted", ["Laptop"]))
        return who

    def test_a_return_of_an_account_the_main_mac_never_had_waits_for_the_owner(self):
        """The return makes the row: it waits, a switch to it is refused, and one more than BROUGHT_MAX of that Mac is
        declined `capacity` at R1. The Main Mac's own account that comes back gets no mark."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider), mock.patch.object(protocol, "BROUGHT_MAX", 1):
                rig, main, laptop, work = self.two_macs(provider)
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                rig.give_back(work)
                rig.run()
                self.assertEqual(rig.where(work)["on"], ["Main"])
                self.assertNotIn("brought", self.row(main, work)["flags"])
                lam, mu = self.own(rig, laptop, LAMBDA, provider), self.own(rig, laptop, "mu@example.test", provider)
                for who in (lam, mu):
                    rig.give_back(who)
                    rig.run()
                self.assertEqual((rig.where(lam)["on"], rig.where(mu)["on"]), (["Main"], ["Laptop"]))
                row = self.row(main, lam)
                brought = row["flags"]["brought"]
                self.assertEqual((brought["mac"], brought["accepted"]), (laptop.id, None))
                self.assertEqual(main.link.waiting(provider), {lam.identity})
                with self.assertRaises(DeckError) as refused:
                    main.engine.action("switch-plan", {"id": row["id"]})
                self.assertEqual(str(refused.exception), f"Accept {row['label']} on Main first.")
                self.assertEqual([move["reason"] for move in main.tables().moves if move["kind"] == "return"],
                                 [None, None, "capacity"])
                self.assertEqual(laptop.link.store.account(provider, mu.identity)["status"], "adopted")
                rig.nothing_lost()

    def test_a_return_into_the_row_that_only_shows_the_holding_waits_too(self):
        """§7.4: the Main Mac's frozen row for what the Laptop holds as its own gets the mark when the sign-in comes,
        and from then on holds it."""
        rig, main, laptop, _work = self.two_macs()
        lam = self.own(rig, laptop, LAMBDA, "claude_cli")
        held = laptop.link.store.account("claude_cli", lam.identity)
        key = main.engine.store.save_account("claude_cli", lam.identity, "lambda", owner="moved")
        main.engine.store.update(key, flags={"shows": laptop.id})
        main.link.store.set_account("claude_cli", lam.identity, holder=laptop.id, status="adopted",
                                    epoch=held["epoch"])
        rig.give_back(lam)
        rig.run()
        self.assertEqual(rig.where(lam)["on"], ["Main"])
        row = self.row(main, lam)
        self.assertEqual((row["id"], row["owner"], row["flags"]["brought"]["mac"]), (key, "v2", laptop.id))
        self.assertNotIn("shows", row["flags"])
        self.assertEqual(main.link.waiting("claude_cli"), {lam.identity})
        rig.nothing_lost()


class TakeTests(DeliverTestCase):
    """What a receiver does between R1 and R5 (§6.3), from the code review's F5 and F6."""

    def test_a_row_that_became_usable_after_r1_ends_the_take(self):
        """Review F6: R5 never fills a usable row. Codex's take is declined `busy` after DECIDE_WITHIN, as R1 would have
        declined it, and the sign-in is back on the Main Mac. Claude Code's was renewed by R4b on the Laptop, so the
        Main Mac's copy is used up: that take waits for the row, and goes on once it is frozen again. Here the row is
        made usable by hand, as an adopt might."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                rig.give_back(work)
                rig.run()
                key = laptop.account(work)["id"]
                real = Moves._place

                def place(moves, move, incoming):
                    if moves is laptop.link.moves and laptop.account(work)["owner"] == "moved":
                        laptop.engine.store.update(key, owner="v2")
                    return real(moves, move, incoming)

                with mock.patch.object(Moves, "_place", place):
                    rig.lend(work, laptop)
                    rig.run()
                    self.assertEqual(laptop.tables().moves[-1]["state"], "taking")
                    rig.live(protocol.DECIDE_WITHIN + protocol.HEARTBEAT + 60, step=60)
                last = laptop.tables().moves[-1]
                if provider == "codex":
                    self.assertEqual((last["state"], last["reason"]), ("declined", "busy"))
                    self.assertEqual(rig.where(work)["on"], ["Main"])
                else:
                    self.assertEqual((last["state"], rig.where(work)["on"]), ("taking", []))
                    laptop.engine.store.update(key, owner="moved")
                    rig.live(protocol.HEARTBEAT + 60, step=60)
                    self.assertEqual((laptop.tables().moves[-1]["state"], rig.where(work)["on"]), ("took", ["Laptop"]))
                rig.nothing_lost()

    def test_one_that_passed_r1_in_a_race_is_declined_at_r5_only_while_it_wasn_t_renewed(self):
        """§6.2's `capacity` is R1's. When another account of the same Mac was marked between R1 and R5, R5 declines
        only while the Laptop's copy is the one that came: Claude Code's was renewed by R4b on the Main Mac, so it is
        taken, one more than BROUGHT_MAX."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, _work = self.two_macs(provider)
                real, calls = Moves._brought_full, []

                def full(moves, peer):
                    calls.append(peer)
                    return len(calls) > 1 and real(moves, peer)           # R1 finds room, R5 none

                with mock.patch.object(Moves, "_brought_full", full), mock.patch.object(protocol, "BROUGHT_MAX", 0):
                    lam = self.signed_in(laptop, LAMBDA, provider)
                    rig.run()
                    laptop.tick()
                    rig.run()
                moves = [(move["state"], move["reason"]) for move in main.tables().moves if move["kind"] == "deliver"]
                if provider == "codex":
                    self.assertEqual((rig.where(lam)["on"], moves), (["Laptop"], [("declined", "capacity")]))
                else:
                    self.assertEqual((rig.where(lam)["on"], moves), (["Main"], [("took", None)]))
                    self.assertEqual(main.link.waiting(provider), {lam.identity})
                rig.nothing_lost()

    def test_a_clock_that_went_back_keeps_the_used_keys(self):
        """Review F5: a used receive key goes once the newer one is DECIDE_WITHIN old, as a note on its way may be
        sealed to it. A clock that went back says the newer one is younger still."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        moves = laptop.link.moves
        keys = set(moves._ids("link-otk-"))
        self.assertEqual(len(keys), 2)                  # the one the lend used, and the newer one
        laptop.skew = -3600.0
        moves._drop_keys()
        self.assertEqual(set(moves._ids("link-otk-")), keys)
        laptop.skew = 0.0
        rig.pass_time(protocol.DECIDE_WITHIN)
        moves._drop_keys()
        self.assertEqual(set(moves._ids("link-otk-")), {moves.receive_key()["id"]})
        rig.nothing_lost()


class DeliverCrashTests(DeliverTestCase):
    """The crash column of §6.5: AccountDeck on either Mac ends after any step of a delivery, and starts again, at once
    or after the other went on. The delivery ends, the new sign-in is usable on the Main Mac alone, marked there, and
    nothing is lost but what §6.13 allows."""

    def sweep(self, on, **how):
        def make():
            rig, _main, laptop, _work = self.two_macs()
            self.lam = laptop.sign_in(LAMBDA)               # the window is closed; its login isn't taken yet
            return rig

        def act(rig):
            laptop = rig["Laptop"]
            for _ in range(3):
                laptop.tick()
            laptop.engine.runner.wait(30)
            rig.run()
            laptop.tick()
            rig.run()

        def then(rig, last):
            rig.live(300, step=150)
            self.assertEqual([(mac.name, move["kind"], move["state"]) for mac in rig.macs
                              for move in mac.tables().moves if move["closed"] is None], [])
            asked = last in ("provider:ask", "provider:answer")         # §6.13: R4's renewal died with AccountDeck
            if not (asked and rig.where(self.lam)["lost"]):
                self.assertEqual(rig.where(self.lam)["on"], ["Main"])
                self.assertIsNone(self.row(rig["Main"], self.lam)["flags"]["brought"]["accepted"])
            rig.nothing_lost(*[self.lam] * asked)
        return crash_everywhere(make, act, then, on=on, **how)

    def test_a_delivery_cut_short_on_the_linked_mac(self):
        self.assertGreater(self.sweep("Laptop"), 20)

    def test_a_delivery_cut_short_on_the_main_mac(self):
        self.assertGreater(self.sweep("Main"), 20)

    def test_the_power_goes_during_a_delivery(self):
        """What nothing had flushed goes too: no note leaves before the step it tells is on the disk (§0A A11 point 6)."""
        for on in ("Laptop", "Main"):
            with self.subTest(on=on):
                self.assertGreater(self.sweep(on, power=True), 10)


class CodexUnusableTests(TwoMacsTestCase):
    def test_after_codex_unusable_an_automatic_return_waits(self):
        """§0A A24 point 2, N71: the Main Mac's look refused the Laptop's Codex sign-in. The same return doesn't go out
        again at every tick: it waits as after `busy`, and the Laptop's own reading of it is due at once."""
        rig, main, laptop, work = self.two_macs("codex")
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        laptop.engine.prefs.set_internal("link_return_minutes", 10)
        moves, real, said = main.link.moves, main.link.moves._refuses, []

        def once(peer, offer):
            if said:
                return real(peer, offer)
            said.append(offer["id"])
            return "unusable"
        with mock.patch.object(moves, "_refuses", side_effect=once), mock.patch.object(
                Moves, "_read_soon", autospec=True, side_effect=Moves._read_soon) as read_soon:
            rig.live(700)
            self.assertEqual([(move["kind"], move["state"], move["reason"]) for move in laptop.tables().moves],
                             [("lend", "took", None), ("return", "returned", "unusable")])
            self.assertIn(laptop.account(work, "codex")["id"],
                          [key for one, key in (call.args for call in read_soon.call_args_list) if one is laptop.link.moves])
            rig.live(protocol.RETURN_RETRY - 120)
            self.assertEqual(len(laptop.tables().moves), 2)
            rig.live(240)
        self.assertEqual(rig.where(work)["on"], ["Main"])
        rig.nothing_lost()


class RefusedLookTests(TwoMacsTestCase):
    """§0A A28 point 7 as A29 point 1 words it: the provider refuses a look at the Codex sign-in in this Mac's own
    auth.json, which AccountDeck never renews. It is `refused`, not dead: nothing moves it by itself, nobody counts on it,
    and nothing is brought back or deleted on its strength."""

    def lent(self):
        rig, main, laptop, work = self.two_macs("codex")
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        self.assertEqual(laptop.live("codex"), work.identity)
        rig.authority.refuse(work.identity, "Laptop")
        return rig, main, laptop, work

    @staticmethod
    def look(mac, who):
        """The read of the account that the scheduler makes, now."""
        mac.engine.accounts.read(mac.account(who, "codex")["id"], active_identity={"codex": who.identity})
        return [one["health"] for one in mac.link.moves.holdings()]

    def test_with_hours_left_on_its_access_token_it_is_refused_here(self):
        """The Laptop's notes say `refused`, which the Main Mac doesn't take for dead, and nothing sends it back by itself
        until a look is answered. A sign-in that comes by a move again starts without the mark."""
        rig, main, laptop, work = self.lent()
        self.assertEqual(self.look(laptop, work), ["refused"])
        laptop.link.send_soon()
        rig.run()
        self.assertFalse(main.link.dead(protocol.account_ref("codex", work.identity)))
        self.assertEqual(rig.give_back(work, reason="idle"), {"waiting": "AccountDeck can’t confirm this sign-in yet."})
        rig.authority.accept(work.identity, "Laptop")
        self.assertEqual(self.look(laptop, work), ["ok"])
        rig.authority.refuse(work.identity, "Laptop")
        self.assertEqual(self.look(laptop, work), ["refused"])
        rig.authority.accept(work.identity, "Laptop")
        self.assertIn("move", rig.give_back(work))      # by hand: no look of the Laptop's since
        rig.run()
        self.assertEqual(rig.where(work)["on"], ["Main"])
        rig.lend(work, laptop)
        rig.run()
        self.assertEqual([one["health"] for one in laptop.link.moves.holdings()], ["ok"])
        rig.nothing_lost()

    def test_with_an_hour_or_less_left_it_says_nothing(self):
        """Codex renews that one itself."""
        for left in (1800, -3600):
            with self.subTest(left=left):
                rig, main, laptop, work = self.lent()
                laptop.skew = laptop.account(work, "codex")["expires_at"] - left - laptop.clock()
                self.assertEqual(self.look(laptop, work), ["ok"])

    def test_the_main_mac_s_own(self):
        """The Main Mac goes on naming itself for an account whose sign-in in its own auth.json is refused. Once Codex
        there has another account, that one's reading is judged as any saved sign-in's."""
        rig, main, laptop, work = self.two_macs("codex")
        rig.lend(work, laptop)
        rig.run()
        rig.give_back(work)
        rig.run()
        main.use(work, "codex")
        rig.authority.refuse(work.identity, "Main")
        self.look(main, work)
        self.assertIn("refused", main.account(work, "codex")["flags"])
        ref = protocol.account_ref("codex", work.identity)
        self.assertEqual([(one["holder"], one["status"]) for one in main.link.moves.accounts_for(laptop.id)
                          if one["ref"] == ref], [(main.id, "held")])
        main.type_login("codex", "other@example.test")
        self.look(main, work)
        self.assertNotIn("refused", main.account(work, "codex")["flags"])


class RefusedStoredTests(DeliverTestCase):
    """§0A A39 (P8-15, the rig's walk 7): the Main Mac's Codex is on Work, whose sign-in there the provider has ended, so
    its row says `refused`. A new sign-in of Work comes from the Laptop, delivered or as a return above the row's epoch.
    Where the Main Mac's own look at it answers, it takes the row, and the stored one is put away, not deleted; the row is
    `refused` no more. Without an answer (Codex can't be asked there), the one that came is put away, as before.

    Codex's own auth.json keeps the login it has until R7's switch gives Codex the row's sign-in, once no Codex runs
    (A39 point 4 as changed at 22:30, CodexBackInTests), as where a dead stored one is replaced (A14); so the rig is told
    not to count it as a login left in an app (`excused`)."""

    def refused(self, rig, main, work):
        main.use(work, "codex")
        work.ended = "by its owner"
        RefusedLookTests.look(main, work)
        self.assertIn("refused", main.account(work, "codex")["flags"])
        rig.excused.add(work)
        return codex.fingerprint(main.record(work, "codex"))

    @staticmethod
    def no_look(main, answers):
        """R4b's look gives no answer where Codex can't be asked on the Main Mac."""
        return contextlib.nullcontext() if answers else mock.patch.object(
            main.engine.providers["codex"], "usage", side_effect=OSError("no codex here"))

    def took(self, rig, main, work, came, stored, answers, line):
        """The one that came is in the row, the stored one put away beside nothing else, and the row is `refused` no more;
        or, without an answer, the reverse. `line`: the history line of a take whose look answered."""
        row = main.account(work, "codex")
        away = [codex.fingerprint(one["record"]) for _name, one in main.link.moves._put_aways().get(
            ("codex", work.identity), [])]
        state = (rig.where(came)["on"], [place.partition(":")[0] for place in rig.where(came)["put away"]])
        self.assertEqual((state, codex.fingerprint(main.record(work, "codex")) == stored, away == [stored],
                          "refused" in row["flags"]),
                         ((["Main"], []), False, True, False) if answers else (([], ["Main"]), True, False, True))
        self.assertEqual(line in [event["message"] for event in main.engine.store.events(20)], answers)
        rig.nothing_lost(*[] if answers else [came])

    def test_a_delivery(self):
        for answers in (True, False):
            with self.subTest(answers=answers):
                rig, main, laptop, work = self.two_macs("codex")
                stored = self.refused(rig, main, work)
                came = self.signed_in(laptop, WORK, "codex")
                with self.no_look(main, answers):
                    rig.run()
                    laptop.tick()
                    rig.run()
                self.assertEqual(main.move_state(came), "took")
                label = main.account(work, "codex")["label"]
                self.took(rig, main, work, came, stored, answers,
                          f"Laptop sent a new sign-in for {label}. This Mac uses it now.")
                for _ in range(3):
                    main.tick()
                self.assertEqual((rig.where(came)["on"], rig.where(came)["put away"] != []),
                                 (["Main"], False) if answers else ([], True))

    def test_a_return_above_the_row_s_epoch(self):
        for answers in (True, False):
            with self.subTest(answers=answers):
                rig, main, laptop, work, mine = NewerReturnTests.offered(self, "codex", dead=False)
                stored = self.refused(rig, main, work)
                with self.no_look(main, answers):
                    rig.run()
                self.assertEqual([move["state"] for move in main.tables().moves if move["kind"] == "return"], ["took"])
                label = main.account(work, "codex")["label"]
                self.took(rig, main, work, mine, stored, answers,
                          f"{label} came back from Laptop. It is newer than the sign-in here, which was put away.")

    def test_a_take_cut_short(self):
        """R5's crash column: wherever the Main Mac stops while it takes, the stored one is in the row or put away there,
        never deleted (A39 point 2), and nothing is lost."""
        stored = {}

        def make():
            rig, main, laptop, work = self.two_macs("codex")
            stored[rig] = self.refused(rig, main, work)
            self.signed_in(laptop, WORK, "codex")
            return rig

        def then(rig, _last):
            main, laptop = rig["Main"], rig["Laptop"]
            laptop.tick()
            rig.run()
            row = main.account(rig.authority.sign_ins[-1], "codex")
            away = [codex.fingerprint(one["record"]) for _name, one in main.link.moves._put_aways().get(
                ("codex", row["identity"]), [])]
            self.assertIn(stored.pop(rig), [codex.fingerprint(main.engine.vault.get(row["id"])), *away])
            rig.nothing_lost()
        self.assertGreater(crash_everywhere(make, lambda rig: (rig.run(), rig["Laptop"].tick(), rig.run()), then), 5)


class LastCopyTests(TwoMacsTestCase):
    """§0A A27 point 1 (the code review's F2): the `link-out` of a lend or return that wasn't taken goes only once its
    sign-in is back in its row; else what would have been put back is put away first. T6 offers it to the Main Mac
    (step 4): until then the rig counts a sign-in that is only put away as one the owner signs in again, so these tests
    check that its working copy is kept instead."""

    def removed(self, mac, who):
        """What the owner's Remove does to a row (`engine._do_remove`), which P4 refuses for such an account from now on."""
        mac.engine.store.remove(mac.account(who)["id"])

    def test_a_return_declined_after_its_row_was_removed(self):
        """The review's scene: the return is sent, the owner removes the account on the Laptop, and the Main Mac
        declines. The sign-in is put away on the Laptop, not deleted."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                self.assertIn("move", rig.give_back(work))
                self.removed(laptop, work)
                with mock.patch.object(main.link.moves, "_refuses", return_value="busy"):
                    rig.run()
                self.assertEqual([(move["kind"], move["state"], move["reason"]) for move in laptop.tables().moves],
                                 [("lend", "took", None), ("return", "returned", "busy")])
                where = rig.where(work)
                self.assertEqual((where["on"], [place.partition(":")[0] for place in where["put away"]]),
                                 ([], ["Laptop"]))
                self.assertEqual(laptop.link.moves._ids("link-out-"), [])
                # Nobody has it now (`signin`): once the declined return's pause is over (§6.2), T6 offers a Claude
                # Code one to the Main Mac, which takes it; a Codex one stays put away, as nothing proves it (§6.14).
                HighestEpochTests.settle(rig, main, laptop)
                self.assertEqual([move["kind"] for move in laptop.tables().moves], ["lend", "return"])
                rig.live(protocol.RETURN_RETRY + 60, step=300)
                HighestEpochTests.settle(rig, main, laptop)
                if provider == "claude_cli":
                    self.assertEqual((rig.where(work)["on"], laptop.link.moves._ids("link-retired-")), (["Main"], []))
                    self.assertEqual([(move["kind"], move["state"]) for move in laptop.tables().moves][-1],
                                     ("deliver", "took"))
                    rig.nothing_lost()
                else:
                    self.assertEqual([place.partition(":")[0] for place in rig.where(work)["put away"]], ["Laptop"])
                    rig.nothing_lost(work)

    def test_a_return_declined_after_something_newer_was_decided(self):
        """`_close` changes only a frozen row at the move's epoch (§6.1): with a newer one in the link row nothing is put
        back, and the frozen row keeps no sign-in. It is put away."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        move = laptop.link.store.move(rig.give_back(work)["move"])
        laptop.link.store.set_account("claude_cli", work.identity, epoch=move["epoch"] + 1)
        with mock.patch.object(main.link.moves, "_refuses", return_value="busy"):
            rig.run()
        self.assertEqual((laptop.tables().moves[-1]["state"], laptop.account(work)["owner"]), ("returned", "moved"))
        self.assertEqual(laptop.link.moves._ids("link-out-"), [])
        self.assertEqual([place.partition(":")[0] for place in rig.where(work)["put away"]], ["Laptop"])
        rig.nothing_lost(work)

    def test_a_give_undone_after_its_row_was_removed(self):
        """`_undo` with no row, after G2 wrote the `link-out` (the only copy from then on) and the give failed before
        `sent`: the same."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        store = laptop.link.store
        real = store.set_move

        def set_move(name, state, **how):
            if state == "sent":
                self.removed(laptop, work)
                raise OSError("ended here")
            return real(name, state, **how)

        with mock.patch.object(store, "set_move", side_effect=set_move):
            rig.give_back(work)
        self.assertEqual(laptop.tables().moves[-1]["state"], "aborted")
        self.assertEqual(laptop.link.moves._ids("link-out-"), [])
        self.assertEqual([place.partition(":")[0] for place in rig.where(work)["put away"]], ["Laptop"])
        rig.nothing_lost(work)

    def test_a_crash_between_the_two_does_it_again(self):
        """Put away, then the `link-out` goes: AccountDeck ends in between, and the next pass deletes it."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        rig.give_back(work)
        self.removed(laptop, work)
        real = laptop.engine.vault.remove

        def remove(name):
            if name.startswith("link-out-"):
                raise OSError("ended here")
            return real(name)

        with mock.patch.object(main.link.moves, "_refuses", return_value="busy"), mock.patch.object(
                laptop.engine.vault, "remove", side_effect=remove):
            rig.run()
        moves = laptop.link.moves
        self.assertEqual((len(moves._ids("link-out-")), len(moves._ids("link-retired-"))), (1, 1))
        laptop.tick()
        laptop.engine.runner.wait(30)
        self.assertEqual((len(moves._ids("link-out-")), len(moves._ids("link-retired-"))), (0, 1))
        self.assertEqual([place.partition(":")[0] for place in rig.where(work)["put away"]], ["Laptop"])
        rig.nothing_lost(work)


class LeftRecordTests(TwoMacsTestCase):
    def test_a_record_of_a_given_account_that_no_row_has_goes(self):
        """§0A A34 point 7: once a give of an account was taken, a record of that account that no row has goes on the
        Mac that gave it. The Laptop borrowed Work and has a second record of it that no row has, as a database put
        back by hand leaves one (§0A A33 point 3); it gives Work back, and once the Main Mac took it that record goes.
        The rig counts such a record as usable, so its check waits until then. One that a move is bringing to the
        Laptop (`arriving`) stays."""
        for provider, arriving in (("claude_cli", False), ("codex", False), ("claude_cli", True)):
            with self.subTest(provider=provider, arriving=arriving):
                rig, main, laptop, work = self.two_macs(provider)
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                vault, check = laptop.engine.vault, rig.check
                left = "f" * 32
                vault.put(left, vault.get(laptop.engine.store.find(provider, work.identity)["id"]))
                rig.check = lambda *args, **kwargs: None
                with mock.patch.object(laptop.link.moves, "arriving", lambda _provider, _record: arriving):
                    rig.give_back(work)
                    rig.run()
                    laptop.tick()
                self.assertEqual((main.move_state(work), laptop.move_state(work), vault.path(left).exists()),
                                 ("took", "took", arriving))
                vault.remove(left)
                rig.check = check
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()


class LeftOverTests(DeliverTestCase):
    """§0A A26 point 1: no move of an account starts or is taken while a `link-out` of it that belongs to no open move
    is there; each pass deletes such leftovers of closed moves."""

    def test_a_lend_waits_for_the_leftover_of_an_add(self):
        """The Laptop has Work and is silent, so the Main Mac's own Add of Work is decided there (§0A A24 point 3), and
        the deletion of its `link-out` fails: a lend of Work to the Air waits until the next pass has deleted it, then
        goes."""
        rig = self.rig(moves=Moves)
        main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
        main.add("claude_cli", HOME, live=True)
        work = main.add("claude_cli", WORK)
        rig.link(main, laptop, air)
        rig.run()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        laptop.stop()
        rig.live(protocol.OFFLINE_AFTER + 60, step=300)
        real = main.engine.vault.remove

        def remove(name):
            if not name.startswith("link-out-"):
                return real(name)
        with mock.patch.object(main.engine.vault, "remove", side_effect=remove):
            again = self.signed_in(main, WORK)
        add = main.tables().moves[-1]
        self.assertEqual((add["kind"], add["state"], main.link.moves._ids("link-out-")),
                         ("deliver", "aborted", [add["id"]]))
        self.assertEqual(rig.lend(again, air), {"later": True})
        main.tick()
        main.engine.runner.wait(30)
        self.assertEqual(main.link.moves._ids("link-out-"), [])
        self.assertIn("move", rig.lend(again, air))
        rig.run()
        self.assertEqual(rig.where(again)["on"], ["Air"])

    def test_a_delivery_held_back_by_a_leftover_goes_at_the_tick_that_deletes_it(self):
        """§0A A29 point 3: the Laptop gives Work back, and the deletion of that return's `link-out` fails. A new sign-in
        of Work made there waits for that leftover, sealed, and the tick that deletes it sends it."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        real = laptop.engine.vault.remove

        def remove(name):
            if not name.startswith("link-out-"):
                return real(name)
        with mock.patch.object(laptop.engine.vault, "remove", side_effect=remove):
            rig.give_back(work)
            rig.run()
            back = laptop.tables().moves[-1]
            self.assertEqual((back["kind"], back["state"], laptop.link.moves._ids("link-out-")),
                             ("return", "took", [back["id"]]))
            self.signed_in(laptop, WORK)
            add = laptop.tables().moves[-1]
            self.assertEqual((add["kind"], add["state"]), ("deliver", "freezing"))
        laptop.tick()
        laptop.engine.runner.wait(30)
        self.assertEqual((laptop.link.store.move(add["id"])["state"], laptop.link.moves._ids("link-out-")),
                         ("sent", [add["id"]]))


class WrongAccountTests(DeliverTestCase):
    def test_wrong_account_is_told_once_for_each_mac_and_sign_in(self):
        """§0A A26 point 2: the Laptop offers a Codex sign-in that the Main Mac finds to be another account's, keeps it
        (`adopted`) and gives it back by hand: declined again, and the owner is told once."""
        rig, main, laptop, _work = self.two_macs("codex")
        moves = main.link.moves

        def foreign(_name, incoming):
            return {**incoming, "proof": "foreign"}
        with mock.patch.object(moves, "_ask_whose", side_effect=foreign):
            lam = self.signed_in(laptop, LAMBDA, "codex")
            rig.run()
            laptop.tick()
            rig.run()
            self.assertEqual(laptop.link.store.account("codex", lam.identity)["status"], "adopted")
            self.assertIn("move", rig.give_back(lam))
            rig.run()
        self.assertEqual([(move["kind"], move["state"], move["reason"]) for move in main.tables().moves],
                         [("deliver", "declined", "unusable"), ("return", "declined", "unusable")])
        self.assertEqual([window for window, _key, _args in main.link.alerts].count("wrong_account"), 1)
        self.assertEqual(rig.where(lam)["on"], ["Laptop"])
        rig.nothing_lost()

    def test_a_lend_of_another_account_s_codex_sign_in_is_named_as_the_lend_s(self):
        """P8-13 (§6.3): Work's record on the Main Mac has another account's Codex login in it (it can only be
        planted: Work's `account_id` beside the stranger's tokens), and is lent. The Laptop, which has no row of Work,
        declines it and tells `wrong_account` naming Work, as the Main Mac's deck calls it. Before, it named the
        stranger, whose e-mail the login's id token has."""
        rig, main, laptop, work = self.two_macs("codex")
        rig.authority.asks_whose = True
        held = main.record(work, "codex")
        stranger, login = rig.authority.sign_in("codex", "stranger@example.test")
        rig.may_lose(work, stranger)
        rig.excused.add(stranger)
        main.plant(main.account(work, "codex")["id"], {**held, "tokens": {
            **login["tokens"], "account_id": held["tokens"]["account_id"]}})
        rig.take_stock()
        self.assertIsNone(laptop.account(work, "codex"))
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        rig.run()
        told = [args["label"] for window, _key, args in laptop.link.alerts if window == "wrong_account"]
        self.assertEqual(told, [main.account(work, "codex")["label"]])
        self.assertNotIn("Laptop", rig.where(stranger)["on"])


class RetireTests(TwoMacsTestCase):
    """§6.14 T1 to T4: a Linked Mac's own sign-in of an account that the Main Mac has with a working one is put away,
    never sent and never deleted while it may be needed."""

    def own(self, live=False):
        """(rig, Main, Laptop, the Main Mac's Work, the Laptop's own sign-in of Work)."""
        rig, main, laptop, work = self.two_macs()
        mine = laptop.add("claude_cli", WORK, live=live)
        laptop.tick()
        rig.run()
        return rig, main, laptop, work, mine

    def test_an_own_sign_in_is_put_away(self):
        for live in (False, True):
            with self.subTest(live=live):
                rig, main, laptop, work, mine = self.own(live)
                answer = laptop.link.moves.retire("claude_cli", mine.identity)
                self.assertIn("move", answer)
                move = laptop.link.store.move(answer["move"])
                link = laptop.link.store.account("claude_cli", mine.identity)
                self.assertEqual((move["kind"], move["state"], link["holder"], link["status"]),
                                 ("retire", "retired", None, "retired"))
                self.assertEqual(laptop.account(mine)["owner"], "moved")
                self.assertEqual([place.partition(":")[0] for place in rig.where(mine)["put away"]], ["Laptop"])
                self.assertEqual((rig.where(mine)["on"], rig.where(work)["on"]), ([], ["Main"]))
                if live:
                    self.assertIsNone(laptop.live("claude_cli"))
                    self.assertFalse(link["resume"])
                rig.nothing_lost()

    def test_a_retire_goes_whatever_is_left_over(self):
        """§0A A28 point 4, N76: a `link-out` of the account that belongs to no open move holds back what sends or takes
        a sign-in, never a retire: a copy that the rules want out of use goes out of use."""
        rig, main, laptop, work, mine = self.own()
        moves = laptop.link.moves
        moves.vault.put("link-out-" + "e" * 32, {"provider": "claude_cli", "identity": mine.identity})
        self.assertTrue(moves._left_out("claude_cli", mine.identity))
        answer = moves.retire("claude_cli", mine.identity)
        self.assertIn("move", answer)
        self.assertEqual(laptop.link.store.move(answer["move"])["state"], "retired")
        self.assertEqual([place.partition(":")[0] for place in rig.where(mine)["put away"]], ["Laptop"])
        rig.nothing_lost()

    def test_one_whose_record_is_gone_goes_as_a_dead_one(self):
        """The merge plan's ask (reports/P3-merge.md, "What the plan needs"): a row here without a record, of an account
        that the Main Mac has with a working sign-in, is retired as a dead one is: T3 keeps nothing, T4 as usual. It used
        to wait at every try for the record. A login live in the app is saved again first, and put away as usual."""
        for provider in ("claude_cli", "codex"):
            for live in (False, True):
                with self.subTest(provider=provider, live=live):
                    rig, main, laptop, work = self.two_macs(provider)
                    mine = laptop.add(provider, WORK, live=live)
                    laptop.tick()
                    rig.run()
                    moves = laptop.link.moves
                    moves.vault.remove(laptop.account(mine)["id"])
                    if not live:
                        rig.may_lose(mine)
                    answer = moves.retire(provider, mine.identity)
                    self.assertIn("move", answer)
                    link = laptop.link.store.account(provider, mine.identity)
                    self.assertEqual((laptop.link.store.move(answer["move"])["state"], link["holder"],
                                      link["status"], laptop.account(mine)["owner"]),
                                     ("retired", None, "retired", "moved"))
                    self.assertEqual(([place.partition(":")[0] for place in rig.where(mine)["put away"]],
                                      rig.where(work)["on"], laptop.asks()), (["Laptop"] if live else [], ["Main"], set()))
                    rig.nothing_lost()

    def test_it_waits_while_a_session_uses_it_or_nobody_else_has_one(self):
        """T1 and B2: a session on the live login, and a Main Mac whose own is dead, each keep it here."""
        rig, main, laptop, work, mine = self.own(live=True)
        session = laptop.session()
        self.assertIn("waiting", laptop.link.moves.retire("claude_cli", mine.identity))
        session.end()
        main.link.store.set_account("claude_cli", work.identity, holder=None, status="signin")
        main.link.send_soon()
        rig.run()
        self.assertEqual(laptop.link.moves.retire("claude_cli", mine.identity),
                         {"waiting": "No other Mac has a working sign-in of this account right now."})
        self.assertEqual(rig.where(mine)["on"], ["Laptop"])
        rig.nothing_lost(work)                  # the Main Mac's link row was made to say so

    def test_it_waits_while_the_deck_can_t_tell(self):
        """T1: a deck that says a move of the account has had no answer for a while (`unknown`), or that its look was
        refused there (`refused`, §0A A29 point 1), shows no working sign-in on another Mac."""
        for said in ({"status": "unknown"}, {"refused": True}):
            with self.subTest(said=said):
                rig, main, laptop, work, mine = self.own()
                ref, deck = protocol.account_ref("claude_cli", work.identity), laptop.link.deck
                laptop.link.deck = {**deck, "accounts": [{**one, "link": {**one["link"], **said}} if (
                    one.get("link") or {}).get("ref") == ref else one for one in deck["accounts"]]}
                self.assertEqual(laptop.link.moves.retire("claude_cli", mine.identity),
                                 {"waiting": "No other Mac has a working sign-in of this account right now."})
                laptop.link.deck = deck
                self.assertIn("move", laptop.link.moves.retire("claude_cli", mine.identity))

    def test_a_retire_cut_short(self):
        """T1 to T4's crash column on the Laptop: the sign-in is put away or back in its row, never lost; a live one
        goes back into Claude Code by `resume`."""
        def make():
            rig, *_ = self.own(live=True)
            return rig

        def act(rig):
            mine = next(one for one in rig.authority.sign_ins if one.email == WORK and one.account and rig.where(one)[
                "on"] == ["Laptop"])
            rig["Laptop"].link.moves.retire("claude_cli", mine.identity)

        def then(rig, last):
            laptop = rig["Laptop"]
            laptop.tick()
            laptop.engine.runner.wait(30)
            self.assertEqual([move["kind"] for move in laptop.tables().moves if move["closed"] is None], [])
            for one in rig.authority.sign_ins:
                self.assertLessEqual(len(rig.where(one)["on"]), 1)
            mine = [one for one in rig.authority.sign_ins if one.email == WORK and "Laptop" in str(rig.where(one))]
            retire = [move for move in laptop.tables().moves if move["kind"] == "retire"]
            if retire:                          # retired: put away; undone: back in its row
                where = rig.where(mine[0])
                self.assertEqual(([place.partition(":")[0] for place in where["put away"]], where["on"]),
                                 (["Laptop"], []) if retire[-1]["state"] == "retired" else ([], ["Laptop"]))
            self.assertTrue(mine and not rig.where(mine[0])["lost"])
            rig.nothing_lost()
        self.assertGreater(crash_everywhere(make, act, then, on="Laptop", meanwhile=(False,)), 5)


class StaleEpochTests(TwoMacsTestCase):
    """§6.2's `stale_epoch` (P8-4): a lend that comes at an epoch the Laptop already knows the account at."""

    def lends(self, main):
        return [(move["state"], move["reason"]) for move in main.tables().moves if move["kind"] == "lend"]

    def test_the_first_borrow_after_a_retire_is_taken(self):
        """The merge's rule 1 put the Laptop's own Work away at epoch 0, and the ledger item says it went at 1 (0 would
        mean no link took it). The floor of the Laptop's notes says as much from the retire on, so the Main Mac's first
        lend of its Work goes above it and is taken: no decline."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                mine = laptop.add(provider, WORK)       # retired before a pass adopts it, as the merge does
                self.assertIn("move", laptop.link.moves.retire(provider, mine.identity))
                self.assertEqual(laptop.link.store.account(provider, mine.identity)["epoch"], 0)
                rig.run()
                self.assertIn("move", rig.lend(work, laptop))
                rig.run()
                self.assertEqual((rig.where(work)["on"], self.lends(main)), (["Laptop"], [("took", None)]))
                rig.nothing_lost()

    def test_one_declined_goes_again_by_itself_above_the_floor(self):
        """However high the epoch the Laptop knows the account at, its decline brings that epoch as its floor, and the
        lend goes again by itself at the Main Mac's next tick, above it and to the same key: only `unreadable` asks for
        another one."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                laptop.link.store.set_account(provider, work.identity, holder=None, status="retired", epoch=9)
                rig.lend(work, laptop)
                rig.run()
                self.assertEqual(self.lends(main), [("returned", "stale_epoch")])
                main.tick()
                rig.run()
                self.assertEqual((rig.where(work)["on"], self.lends(main)),
                                 (["Laptop"], [("returned", "stale_epoch"), ("took", None)]))
                first, again = [move for move in main.tables().moves if move["kind"] == "lend"]
                self.assertEqual((again["otk"], again["epoch"]), (first["otk"], 10))
                rig.nothing_lost()


class TooManyTests(TwoMacsTestCase):
    def test_a_mac_whose_moves_end_untaken_makes_no_more_rows(self):
        """§0A A34 point 4 (REVIEW-SECURITY-2 V4, its `x_move_rows.py`): a Laptop in the wrong hands sends made-up moves,
        each declined here with a row kept DECIDED_DAYS. Once more than 64 ended so in a day, its new ones are answered
        as a removed Mac's are, without a row, and the history says so once a day with its name; a day later they make
        rows again."""
        rig, main, laptop, work = self.two_macs()
        moves, laptop_id, number = main.link.moves, laptop.id, iter(range(1, 1000))

        def offer():
            return {"id": f"{next(number):032x}", "kind": "lend", "provider": "claude_cli", "identity": work.identity,
                    "epoch": 1, "main_id": None, "fingerprint": None, "otk": None, "swap_for": None}

        def send(count):
            sent = [offer() for _ in range(count)]
            moves.on_moves(laptop_id, sent)
            return sent

        def rows():
            return [move for move in main.tables().moves if move["giver"] == laptop_id]

        for _ in range(4):
            send(16)
        send(1)
        self.assertEqual((len(rows()), {move["reason"] for move in rows()}), (65, {"not_linked"}))
        sent = send(3)
        self.assertEqual(len(rows()), 65)
        self.assertEqual([(answer["id"], answer["outcome"]) for answer in moves.answers(laptop_id)],
                         [(one["id"], "declined") for one in sent])
        lines = [event["message"] for event in main.engine.store.events(20) if "sent many" in event["message"]]
        self.assertEqual(lines, ["Laptop sent many sign-ins today that weren’t taken. Until a day has passed, the rest "
                                 "are turned down."])
        send(2)
        self.assertEqual((len(rows()), len([event for event in main.engine.store.events(20) if "sent many" in event[
            "message"]])), (65, 1))
        rig.pass_time(86400 + 60)
        send(1)
        self.assertEqual(len(rows()), 66)
        rig.nothing_lost()


class OldKeyTests(TwoMacsTestCase):
    def test_an_offer_that_ended_holds_no_key(self):
        """§0A A34 point 6 (REVIEW-SECURITY-2 V6): the Main Mac's one-time key that a return used goes once its newer
        one is DECIDE_WITHIN old, also while a Laptop in the wrong hands goes on listing an offer that names it, of a
        move that was declined long ago. One that is still being decided keeps its key."""
        rig, main, laptop, work = self.two_macs()
        moves, laptop_id = main.link.moves, laptop.id
        used = moves.receive_key()["id"]
        rig.lend(work, laptop)
        rig.run()
        rig.give_back(work)
        rig.run()
        self.assertNotEqual(moves.receive_key()["id"], used)
        ended = {"id": "e" * 32, "kind": "lend", "provider": "claude_cli", "identity": work.identity, "epoch": 1,
                 "main_id": None, "fingerprint": None, "otk": used, "swap_for": None}
        moves.on_moves(laptop_id, [ended])
        self.assertEqual(main.link.store.move("e" * 32)["state"], "declined")
        rig.pass_time(protocol.DECIDE_WITHIN + 1)
        with mock.patch.object(moves, "_decide"):       # a new offer that is still being decided
            moves.on_moves(laptop_id, [ended, {**ended, "id": "f" * 32, "otk": "a" * 32}])
            moves.vault.put("link-otk-" + "a" * 32, {"v": 1, "private": "", "pub": "", "made": main.engine.clock()})
            main.tick()
        kept = set(moves._ids("link-otk-"))
        self.assertEqual((used in kept, "a" * 32 in kept), (False, True))
        rig.nothing_lost()


class PendingSwitchTests(TwoMacsTestCase):
    """§6.1 and §0A A35 point 3 (P8-7): a switch of an app that waits for its sessions holds its accounts' locks all
    that time. Nothing of the moves waits for one of them meanwhile: not a pass (the engine's tick), not the owner's
    Give Back."""

    def test_a_lock_that_a_pending_switch_holds_is_never_waited_for(self):
        rig, main, laptop, work = self.two_macs("codex")
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        key, runner = laptop.account(work, "codex")["id"], laptop.engine.runner
        held, done = threading.Event(), threading.Event()

        def switch():
            with laptop.engine.scheduler.account_lock(key):
                held.set()
                done.wait(30)
        thread = threading.Thread(target=switch)
        thread.start()
        held.wait(5)
        try:
            with mock.patch.object(type(runner), "busy", new_callable=mock.PropertyMock, return_value=True), \
                    mock.patch.object(runner, "pending", return_value={"provider": "codex", "phase": "waiting_idle"}):
                began = time.monotonic()
                with self.assertRaises(DeckError) as caught:
                    with laptop.link.moves._account(key):
                        pass
                self.assertLess(time.monotonic() - began, 0.5)
                self.assertIn("A switch is running", str(caught.exception))
                began = time.monotonic()
                answer = laptop.link.moves.give_back("codex", work.identity, reason="manual")
                self.assertLess(time.monotonic() - began, 0.5)
                self.assertIn("A switch is running", answer["waiting"])
        finally:
            done.set()
            thread.join(5)
        rig.nothing_lost()


class OneNoticeTests(TwoMacsTestCase):
    """The lead (00:05; P4's ask): R7's switch after a borrow is quiet, so a borrow shows one notice, `moved_here` or
    `took_one`, not also the switch's own `switch_result` (the engine's `quiet`, for a success only)."""

    @staticmethod
    def notices(mac):
        return ([window for window, _account, _args in mac.link.alerts if window in ("moved_here", "took_one")],
                [alert["kind"] for alert in mac.engine.store.alerts(include_dismissed=True, limit=1000)
                 if alert["kind"] == "switch_result"])

    def test_a_borrow_shows_one_notice(self):
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                self.assertTrue(laptop.engine.runner.wait(30))
                told, switched = self.notices(laptop)
                self.assertEqual((laptop.live(provider), len(told), switched), (work.identity, 1, []))
                rig.nothing_lost()

    def test_a_switch_seen_late_is_still_told(self):
        """The pass that sees the switch done comes after GO_IN_WITHIN (a busy or sleeping Mac): the borrow is told all
        the same, as its notice is the only one now."""
        rig, main, laptop, work = self.two_macs()
        moves = laptop.link.moves
        with mock.patch.object(Moves, "_go_in", return_value=True):         # asked; the switch ends later
            rig.lend(work, laptop)
            rig.run()
        row = laptop.account(work)
        self.assertEqual((list(moves._to_use), self.notices(laptop)), ([row["id"]], ([], [])))
        self.assertTrue(moves._go_in(row, "manual", quiet=True))
        self.assertTrue(laptop.engine.runner.wait(30))
        later = laptop.engine.real_monotonic() + GO_IN_WITHIN + 1
        with mock.patch.object(laptop.engine, "real_monotonic", return_value=later):
            moves._use()
        told, switched = self.notices(laptop)
        self.assertEqual((laptop.live("claude_cli"), len(told), switched, moves._to_use), (work.identity, 1, [], {}))
        rig.nothing_lost()


class QueueTests(TwoMacsTestCase):
    """The move thread's queue, and the pass that each tick puts on it (the merge engineer's "Found on the way" 1, 2)."""

    def test_a_pass_that_could_not_be_queued_comes_at_the_next_tick(self):
        rig, main, laptop, work = self.two_macs()
        moves = laptop.link.moves
        with mock.patch.object(moves.queue, "add", side_effect=RuntimeError("can't start new thread")):
            with self.assertRaises(RuntimeError):
                moves.tick(rig.clock(), None)
        self.assertFalse(moves._passing)
        with mock.patch.object(moves, "_pass") as passes:
            moves.tick(rig.clock(), None)
        self.assertEqual(passes.call_count, 1)

    def test_a_thread_that_could_not_start_is_started_by_the_next_job(self):
        queue = _Queue(types.SimpleNamespace(inline=False, closers=[]))
        try:
            with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                with self.assertRaises(RuntimeError):
                    queue.add(lambda tell: tell("first"))
            self.assertEqual((queue.thread, list(queue.jobs)), (None, []))     # nothing left that would never run
            job = queue.add(lambda tell: tell("second"))
            self.assertTrue(job.answered.wait(5))
            self.assertEqual(job.answer, "second")
        finally:
            queue.close()


class EpochTestCase(TwoMacsTestCase):
    """What the tests of the highest epoch and of T7 share."""

    @staticmethod
    def link_of(mac, who, provider="claude_cli"):
        return mac.link.store.account(provider, who.identity)

    @staticmethod
    def settle(rig, *macs, rounds=3):
        """Notes both ways, and a pass on each Mac after each round."""
        for _ in range(rounds):
            for mac in macs:
                mac.link.send_soon()
            rig.run()
            for mac in macs:
                mac.tick()

    def lent(self, provider="claude_cli"):
        rig, main, laptop, work = self.two_macs(provider)
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        self.assertEqual(laptop.live(provider), work.identity)
        return rig, main, laptop, work

    def died(self, rig, main, laptop, work):
        """Work's sign-in ends while the Laptop has it; once its access token has run out, the Laptop's notes say so."""
        work.ended = "by its owner"
        rig.live(9 * 3600, step=3600)                   # an access token lasts 8 hours
        self.assertEqual([one["health"] for one in laptop.link.moves.holdings()], ["needs_signin"])
        self.settle(rig, laptop, main)


class HighestEpochTests(EpochTestCase):
    """§6.11, the highest epoch wins on every fresh ctl. The Main Mac goes by each Linked Mac's holdings: a holder without
    a working sign-in holds nothing, a higher epoch it has no lend for is a claim, the same epoch as another holder's a
    conflict. A Linked Mac goes by the Main Mac's accounts."""

    def test_a_holder_whose_sign_in_died_holds_nothing(self):
        """Work's sign-in on the Laptop dies: its notes say so, and the Main Mac makes the account nobody's. Work signed
        in again on the Main Mac gets a higher epoch, and the Laptop puts its dead copy away at once, keeping nothing
        of it, and takes it out of Claude Code (`ghost`)."""
        rig, main, laptop, work = self.lent()
        self.died(rig, main, laptop, work)
        link = self.link_of(main, work)
        self.assertEqual((link["holder"], link["status"]), (None, "signin"))
        new = main.sign_in(WORK)
        self.settle(rig, main, laptop)
        self.assertEqual(rig.where(new)["on"], ["Main"])
        self.assertGreater(self.link_of(main, work)["epoch"], link["epoch"])
        self.assertEqual((self.link_of(laptop, work)["status"], laptop.live()), ("retired", None))
        self.assertEqual(laptop.link.moves._ids("link-retired-"), [])
        self.assertIn("ghost", [window for window, _key, _args in laptop.link.alerts])
        rig.nothing_lost()

    def test_a_holder_signed_in_again_holds_again(self):
        """Nobody's on the Main Mac, the account is the Laptop's again once its own sign-in works: Sign In Again there
        saves it there (§6.5), and its notes say so."""
        rig, main, laptop, work = self.lent()
        self.died(rig, main, laptop, work)
        epoch = self.link_of(main, work)["epoch"]
        new = laptop.sign_in(WORK)
        self.settle(rig, laptop, main)
        link = self.link_of(main, work)
        self.assertEqual((link["holder"], link["status"], link["epoch"]), (laptop.id, "lent", epoch))
        self.assertEqual(rig.where(new)["on"], ["Laptop"])
        rig.nothing_lost()

    def test_a_claim_that_finds_no_sign_in_here_to_put_away_says_so(self):
        """As below, but the Main Mac's own record of Work is gone when the claim comes: its retire keeps nothing, and
        the history line says what the notice says there (`away` false): no record of lending it (§0A A38 point 4)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                saved = main.copy()
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                main.stop()
                main.put_back(saved, "whole")
                main.start()
                main.engine.vault.remove(main.account(work, provider)["id"])
                self.settle(rig, main, laptop)
                self.assertEqual((main.link.moves._ids("link-retired-"), self.link_of(main, work, provider)["holder"]),
                                 ([], laptop.id))
                said = [event["message"] for event in main.engine.store.events(50)
                        if event["message"].startswith("Laptop says it has")]
                self.assertEqual(said, [f"Laptop says it has {main.account(work)['label']}. This Mac has no record of "
                                        "lending it."])
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                rig.nothing_lost()

    def test_a_claim_is_believed_and_what_it_puts_away_is_kept(self):
        """The Main Mac is put back whole from before a lend and has forgotten it: the Laptop's holding at the higher
        epoch is only a claim. The Main Mac believes the epoch and puts its own sign-in away, Codex's too, and the
        notice `claimed` stands until the Laptop no longer names the account."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                ref = protocol.account_ref(provider, work.identity)
                main.use(work, provider)                # in use on the Main Mac when the copy is made
                saved = main.copy()
                main.use(HOME, provider)                # what this does to Home's login, the put-back below undoes
                home = next(line for line in rig.authority.sign_ins if line.account == (
                    provider, main.account(HOME, provider)["identity"]))
                rig.may_lose(home)
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                epoch = self.link_of(laptop, work, provider)["epoch"]
                main.stop()
                main.put_back(saved, "whole")
                main.start()
                self.settle(rig, main, laptop)
                link = self.link_of(main, work, provider)
                self.assertEqual((link["holder"], link["status"], link["epoch"]), (laptop.id, "lent", epoch))
                self.assertEqual(len(main.link.moves._ids("link-retired-")), 1)
                self.assertEqual(main.link.store.peer(laptop.id)["info"]["claimed"], {ref: None})
                self.assertEqual(main.engine.store.events(1)[0]["message"], f"Laptop says it has "
                                 f"{main.account(work)['label']}. This Mac put its own sign-in for it away.")
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                # Claude Code's login there is a ghost from then on, and gets the next account's (§6.1); Codex's is
                # taken out, as a Codex that starts would use it.
                self.assertEqual(main.live(provider), main.account(HOME, provider)["identity"] if provider ==
                                 "claude_cli" else None)
                self.assertIn("move", rig.give_back(work))
                self.settle(rig, laptop, main)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                self.assertIsNotNone(main.link.store.peer(laptop.id)["info"]["claimed"][ref])
                rig.nothing_lost(home)

    def test_what_a_holder_no_longer_lists_is_nobody_s(self):
        """Neither in its holdings nor in its moves: the Laptop has it no more."""
        rig, main, laptop, work = self.lent()
        main.link.moves.on_holdings(laptop.id, [])
        link = self.link_of(main, work)
        self.assertEqual((link["holder"], link["status"]), (None, "signin"))

    def test_named_at_a_higher_epoch_the_laptop_takes_it_over(self):
        """Beside the sign-in, then in the row (§6.1)."""
        rig, main, laptop, work = self.lent()
        epoch = self.link_of(laptop, work)["epoch"]
        laptop.link.moves.on_accounts([{"ref": protocol.account_ref("claude_cli", work.identity), "holder": laptop.id,
                                        "epoch": epoch + 5, "status": "lent"}])
        self.assertEqual(self.link_of(laptop, work)["epoch"], epoch + 5)
        self.assertEqual(laptop.link.moves.epoch_of(laptop.account(work)), epoch + 5)
        self.assertEqual(rig.where(work)["on"], ["Laptop"])

    def test_another_holder_at_the_same_epoch_is_a_conflict(self):
        """Nobody can tell which copy is the newer one. The Main Mac says `conflict` at a new epoch, and puts its own copy
        away if it has one; a Linked Mac that holds the account puts its Claude Code copy away, and deletes its Codex
        one. The holding is one that a give on record explains (§0A A34 point 3): here the lend to the Laptop, while a
        restore has left the row naming another Mac at that very epoch."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider, side="main"):
                rig, main, laptop, work = self.lent(provider)
                link = self.link_of(main, work, provider)
                rig.may_lose(work)
                main.link.store.set_account(provider, work.identity, holder="a1" * 16, status="lent",
                                            epoch=link["epoch"])
                main.link.moves.on_holdings(laptop.id, [UnexplainedHoldingTests.says(provider, work.identity,
                                                                                     link["epoch"])])
                after = self.link_of(main, work, provider)
                self.assertEqual((after["holder"], after["status"]), (None, "conflict"))
                self.assertGreater(after["epoch"], link["epoch"])
            with self.subTest(provider=provider, side="linked"):
                rig, main, laptop, work = self.lent(provider)
                rig.may_lose(work)
                laptop.link.moves.on_accounts([{"ref": protocol.account_ref(provider, work.identity), "holder": None,
                                                "epoch": self.link_of(laptop, work, provider)["epoch"] + 1,
                                                "status": "conflict"}])
                for _ in range(3):
                    laptop.tick()                       # the rig's ghost check: nothing is left in the app
                self.assertEqual((self.link_of(laptop, work, provider)["status"], laptop.record(work)), ("retired", None))
                self.assertEqual((rig.where(work)["on"], laptop.live(provider)), ([], None))
                self.assertEqual(len(laptop.link.moves._ids("link-retired-")), 1 if provider == "claude_cli" else 0)


class UnexplainedHoldingTests(EpochTestCase):
    """§0A A34 point 3 (REVIEW-SECURITY-2 V3, its two walks `x_conflict_claim.py`): a holding that no give explains is
    never a `conflict`. A Mac that names itself the holder at the account's epoch or a lower one, with no lend to it on
    record at that epoch, changes nothing, and epoch 0 is never a holding's. Above the row's epoch it is a claim."""

    @staticmethod
    def says(provider, identity, epoch, status="held"):
        return {"provider": provider, "identity": identity, "main_id": None, "epoch": epoch, "status": status,
                "keep": False, "idle_s": 0.0, "login_ends_at": None, "health": "ok"}

    def three(self, provider):
        """(rig, Main, Laptop, Hostile, Work): three linked Macs; the Main Mac's app is on Home, Work beside it."""
        rig = self.rig(moves=Moves)
        main, laptop, hostile = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Hostile")
        main.add(provider, HOME, live=True)
        work = main.add(provider, WORK)
        rig.link(main, laptop, hostile)
        for mac in (main, laptop, hostile):
            mac.tick()
        rig.run()
        return rig, main, laptop, hostile, work

    def test_the_main_mac_s_own_at_epoch_0(self):
        """The Main Mac's own Work, never lent, has no link row: Hostile says it holds it at epoch 0. Before, that was a
        conflict, and the Main Mac's own sign-in went out of use untold."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, hostile, work = self.three(provider)
                main.link.moves.on_holdings(hostile.id, [self.says(provider, work.identity, 0)])
                self.assertEqual((rig.where(work)["on"], self.link_of(main, work, provider),
                                  main.link.moves._ids("link-retired-")), (["Main"], None, []))
                rig.nothing_lost()

    def test_at_the_epoch_of_a_lend_to_another_mac(self):
        """The Laptop borrowed Work; Hostile says it holds Work at the epoch that the Main Mac's `accounts` gives it.
        Before, the account became `conflict` and the Laptop's copy went out of use (its Codex one deleted)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, hostile, work = self.three(provider)
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                link = self.link_of(main, work, provider)
                main.link.moves.on_holdings(hostile.id, [self.says(provider, work.identity, link["epoch"])])
                self.settle(rig, main, laptop)
                for _ in range(3):
                    laptop.tick()
                after = self.link_of(main, work, provider)
                self.assertEqual((after["holder"], after["status"], after["epoch"]), (laptop.id, "lent", link["epoch"]))
                self.assertEqual((rig.where(work)["on"], laptop.link.moves._ids("link-retired-")), (["Laptop"], []))
                rig.nothing_lost()

    def test_a_mac_this_mac_named_the_holder_holds_again(self):
        """A claim the Main Mac believed names the Laptop the holder at an epoch no lend had; the row names nobody for a
        while (its ctl didn't list it). The Laptop's holding at that epoch is explained by the note this Mac made
        (`info.named`), so it holds again; Hostile's at that epoch is not."""
        rig, main, laptop, hostile, work = self.three("claude_cli")
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        epoch = self.link_of(main, work)["epoch"] + 3
        main.link.moves.on_holdings(laptop.id, [self.says("claude_cli", work.identity, epoch)])
        main.link.moves.on_holdings(laptop.id, [])
        self.assertEqual([self.link_of(main, work)[part] for part in ("holder", "status", "epoch")],
                         [None, "signin", epoch])
        main.link.moves.on_holdings(hostile.id, [self.says("claude_cli", work.identity, epoch)])
        self.assertEqual(self.link_of(main, work)["holder"], None)
        main.link.moves.on_holdings(laptop.id, [self.says("claude_cli", work.identity, epoch)])
        self.assertEqual([self.link_of(main, work)[part] for part in ("holder", "status", "epoch")],
                         [laptop.id, "lent", epoch])

    @staticmethod
    def told(main, claimer):
        """(`info.claimed` of the Mac whose id is `claimer`, the lines that say this Mac has no record of lending, the
        notices' kinds)."""
        lines = [event["message"] for event in main.engine.store.events(100)
                 if event["message"].endswith("This Mac has no record of lending it.")]
        return (main.link.store.peer(claimer)["info"].get("claimed"), lines,
                [notice["kind"] for notice in main.engine.snapshot()["link"].get("notice") or []])

    def test_a_claim_of_an_account_another_mac_borrowed(self):
        """§0A A38 points 1 and 2 (REVIEW-SECURITY-3 W2, its `x_claim_frozen.py`): the Laptop borrowed Work, and
        Hostile's notes say that it holds Work one epoch above, in each ctl, or in its last word (`kept`). Before, the
        Main Mac's row named Hostile untold, and the Laptop took its own copy out of use: its Codex one deleted, with no
        working copy of Work left anywhere. Now the row stays the Laptop's, which goes on using Work, and the claim is
        told once: `info.claimed`, one line, the notice."""
        for provider, case in ((provider, case) for provider in ("claude_cli", "codex") for case in ("ctl", "goodbye")):
            with self.subTest(provider=provider, case=case):
                rig, main, laptop, hostile, work = self.three(provider)
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                link, ref = self.link_of(main, work, provider), protocol.account_ref(provider, work.identity)
                claim = self.says(provider, work.identity, link["epoch"] + 1, "held" if case == "ctl" else "kept")
                hostile_id = hostile.id                 # None once it has left
                real = hostile.link.moves.holdings
                with mock.patch.object(hostile.link.moves, "holdings", lambda: [*real(), claim]):
                    if case == "goodbye":
                        GoodbyeTests.says_goodbye(hostile)
                    for _ in range(3):
                        self.settle(rig, hostile, main, laptop)
                after = self.link_of(main, work, provider)
                self.assertEqual((after["holder"], after["status"], after["epoch"]), (laptop.id, "lent", link["epoch"]))
                self.assertEqual((rig.where(work)["on"], laptop.live(provider), laptop.link.moves._ids("link-retired-"),
                                  main.link.moves._ids("link-retired-")), (["Laptop"], work.identity, [], []))
                label = main.account(work, provider)["label"]
                claimed, lines, notices = self.told(main, hostile_id)
                self.assertEqual((claimed, lines, "claimed" in notices), (
                    {ref: None}, [f"Hostile says it has {label}. This Mac has no record of lending it."], True))
                self.assertEqual((main.link.store.peer(hostile_id)["removed"] is not None, main.link.moves.back_from(
                    hostile_id)), (case == "goodbye", []))
                rig.nothing_lost()

    def test_a_claim_of_an_account_nobody_holds(self):
        """§0A A38 point 1, with two Macs: the Laptop borrowed Work, then its notes named it no more for a while, so
        the Main Mac's frozen row names nobody; then they say that it holds Work one epoch above, with no lend to it on
        record. That is believed, as before; before, nobody was told. Now the claim is told once, nothing put away."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                with mock.patch.object(laptop.link.moves, "holdings", lambda: []):
                    self.settle(rig, laptop, main)
                link, ref = self.link_of(main, work, provider), protocol.account_ref(provider, work.identity)
                self.assertEqual((link["holder"], link["status"]), (None, "signin"))
                claim = self.says(provider, work.identity, link["epoch"] + 1)
                with mock.patch.object(laptop.link.moves, "holdings", lambda: [claim]):
                    for _ in range(3):
                        self.settle(rig, laptop, main)
                after = self.link_of(main, work, provider)
                self.assertEqual((after["holder"], after["status"], after["epoch"]), (laptop.id, "lent", link["epoch"] + 1))
                label = main.account(work, provider)["label"]
                claimed, lines, notices = self.told(main, laptop.id)
                self.assertEqual((claimed, lines, "claimed" in notices), (
                    {ref: None}, [f"Laptop says it has {label}. This Mac has no record of lending it."], True))
                self.assertEqual((main.link.moves.back_from(laptop.id), main.link.moves._ids("link-retired-")), ([], []))
                rig.nothing_lost()


class RepairedRecordTests(EpochTestCase):
    def test_a_record_being_repaired_is_not_said_to_be_dead(self):
        """REVIEW-CODE-2 R2-6 (§0A A29 point 1): on the Laptop, Work's record is gone while its app is signed in to
        Work, so the row asks for a sign-in until the live login is saved again. That is no word of the provider's: its
        holding isn't `needs_signin`, and T7 on the Main Mac has no reason to bring a copy back. With the app on
        another account it is, as before. Nothing is lost: the live login has it."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                before = laptop.account(work, provider)
                key, record = before["id"], laptop.engine.vault.get(before["id"])
                laptop.engine.vault.remove(key)
                laptop.engine._follow_record(laptop.account(work, provider))
                self.assertEqual(laptop.account(work, provider)["credential_state"], "reauth_required")
                (one,) = laptop.link.moves.holdings()
                self.assertEqual(one["health"], "ok")
                with mock.patch.dict(laptop.engine.active_identity, {provider: "another"}):
                    (one,) = laptop.link.moves.holdings()
                self.assertEqual(one["health"], "needs_signin")
                if provider == "claude_cli":
                    laptop.tick()                       # the live login is saved again
                    self.assertIsNotNone(laptop.record(work, provider))
                else:                                   # as Codex's is saved when Codex is switched away
                    laptop.engine.vault.put(key, record)
                    laptop.engine.store.update(key, **{part: before[part] for part in (
                        "flags", "credential_state", "error", "error_code")})
                rig.nothing_lost()


class RepairedRecordServiceTests(EpochTestCase):
    """R2-6 with the real LinkService, whose ctl sends what `LinkService._holdings` says."""
    service = LinkService

    def test_the_main_mac_hears_it_from_the_real_service_too(self):
        """§0A A40 point 1's one exception (the lead's ruling on P3.md 65): the Laptop's app is signed in to Work, and
        Work's record there is gone. What the Laptop sends says that its sign-in works, as `Moves.holdings` does: the
        Main Mac doesn't take Work for dead, and Work stays the Laptop's. Before, the Main Mac made Work nobody's while
        the Laptop's sign-in worked."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                before = laptop.account(work, provider)
                key, record = before["id"], laptop.engine.vault.get(before["id"])
                laptop.engine.vault.remove(key)
                laptop.engine._follow_record(laptop.account(work, provider))
                who = (provider, work.identity)
                for _ in range(3):                      # notes and the Main Mac's passes; the record is still gone
                    laptop.link.send_soon()
                    rig.run()
                    main.tick()
                self.assertFalse(main.link.dead(protocol.account_ref(*who)))
                link = main.link.store.account(*who)
                self.assertEqual((link["status"], link["holder"]), ("lent", laptop.id))
                laptop.engine.vault.put(key, record)    # the live login saved again
                laptop.engine.store.update(key, **{part: before[part] for part in (
                    "flags", "credential_state", "error", "error_code")})
                rig.nothing_lost()


class BringBackTests(EpochTestCase):
    """T7 of §6.14, on the Main Mac: put away is not final while nobody has a working sign-in of the account. Its newest
    put-away one without the mark of a copied Mac comes back on `signin` or `dead`; Codex only on `dead`, and only one
    that names the account (§0A A28 point 6); never on a refused look (§0A A29 point 1), nor after `conflict`."""

    def claimed(self):
        """The Laptop's true claim on Codex (§6.11): the Main Mac, put back whole from before the lend, puts its own
        sign-in away, the very one the Laptop goes on using."""
        rig, main, laptop, work = self.two_macs("codex")
        main.use(work, "codex")
        saved = main.copy()
        main.use(HOME, "codex")
        home = next(line for line in rig.authority.sign_ins if line.account == (
            "codex", main.account(HOME, "codex")["identity"]))
        rig.may_lose(home)
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        main.stop()
        main.put_back(saved, "whole")
        main.start()
        self.settle(rig, main, laptop)
        self.assertEqual((self.link_of(main, work, "codex")["holder"], len(main.link.moves._ids("link-retired-"))),
                         (laptop.id, 1))
        return rig, main, laptop, work, home

    @staticmethod
    def put_away(mac, provider, email, under, name):
        """A new sign-in of `email`'s account, put away on `mac` under the account of SignIn `under`, as a switch puts
        away a login typed by hand (§6.14): by a retire of its own, so that `ghost_of` knows it. Answers its SignIn."""
        line, login = mac.rig.authority.sign_in(provider, email)
        record = login if provider == "codex" else profile(*login, mac.clock())
        moves = mac.link.moves
        moves.store.add_move(name, kind="retire", provider=provider, identity=under.identity, giver=mac.id,
                             receiver=mac.id, epoch=moves.store.account(provider, under.identity)["epoch"],
                             side="giver", state="freezing", reason=TYPED, fingerprint=codex.fingerprint(record) if (
                                 provider == "codex") else record["fingerprint"])
        moves.store.set_move(name, "retired")
        moves._put_away(name, provider, under.identity, record)
        return line

    def test_a_refused_look_brings_nothing_back(self):
        """The architect's walk of §0A A29 point 1: a look at the Laptop's Codex sign-in is refused while its access
        token has hours left, as a clock far behind makes it. That is not dead, so the copy of that very sign-in which
        the Main Mac put away for the claim stays put away, and the Laptop's stays the only usable one."""
        rig, main, laptop, work, home = self.claimed()
        rig.authority.refuse(work.identity, "Laptop")
        self.assertEqual(RefusedLookTests.look(laptop, work), ["refused"])
        self.settle(rig, laptop, main)
        link = self.link_of(main, work, "codex")
        self.assertEqual((link["holder"], link["status"]), (laptop.id, "lent"))
        self.assertFalse(main.link.dead(protocol.account_ref("codex", work.identity)))
        self.assertEqual((rig.where(work)["on"], len(main.link.moves._ids("link-retired-"))), (["Laptop"], 1))
        rig.nothing_lost(home)

    def test_what_the_main_mac_signed_in_comes_back_when_the_holder_s_dies(self):
        """Add on the Main Mac for an account the Laptop has is put away (§6.5). Once the Laptop says its own sign-in is
        dead, the account is nobody's, and T7 brings the Add back: held here at a new epoch, its put-away copy gone, and
        the Laptop puts its dead one out of use. One with the mark of a copied Mac stays put away."""
        for marked in (False, True):
            with self.subTest(marked=marked):
                rig, main, laptop, work = self.lent()
                again = main.sign_in(WORK)
                self.settle(rig, main, laptop)
                self.assertEqual((rig.where(work)["on"], rig.where(again)["on"]), (["Laptop"], []))
                (name,) = main.link.moves._ids("link-retired-")
                if marked:
                    kept = main.link.moves._record("link-retired-" + name)
                    main.link.moves._put_away(name, "claude_cli", work.identity, kept["record"], copied="copy")
                epoch = self.link_of(main, work)["epoch"]
                work.ended = "by its owner"
                rig.live(9 * 3600, step=3600)           # an access token lasts 8 hours
                self.settle(rig, laptop, main)
                link = self.link_of(main, work)
                if marked:
                    self.assertEqual((link["holder"], link["status"], len(rig.where(again)["put away"])),
                                     (None, "signin", 1))
                    rig.nothing_lost(work, again)
                    continue
                self.assertEqual((link["holder"], link["status"]), (main.id, "held"))
                self.assertGreater(link["epoch"], epoch)
                self.assertEqual((rig.where(again)["on"], main.link.moves._ids("link-retired-")), (["Main"], []))
                self.assertEqual((self.link_of(laptop, work)["status"], laptop.live()), ("retired", None))
                rig.nothing_lost()

    def test_merely_nobody_s_brings_back_claude_code_and_not_codex(self):
        """The Laptop no longer lists the account: `signin`, and not `dead`. A Claude Code sign-in is proved on its way,
        so the one that comes back is used up or new; nothing proves a Codex one, which stays put away (§6.14). And
        while a leftover `link-out` of the account is there, nothing comes back (§0A A26 point 1)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                mine = self.put_away(main, provider, WORK, work, "a" * 32)
                main.link.moves.vault.put("link-out-" + "c" * 32, {"v": 1, "move": "c" * 32, "provider": provider,
                                                                     "identity": work.identity})
                main.link.moves.on_holdings(laptop.id, [])
                main.tick()
                self.assertEqual((self.link_of(main, work, provider)["status"], rig.where(mine)["on"]), ("signin", []))
                main.link.moves.vault.remove("link-out-" + "c" * 32)
                main.tick()
                link = self.link_of(main, work, provider)
                if provider == "codex":
                    self.assertEqual((link["status"], rig.where(mine)["on"]), ("signin", []))
                    self.assertEqual(main.link.moves._ids("link-retired-"), ["a" * 32])
                else:
                    self.assertEqual((link["holder"], link["status"], rig.where(mine)["on"]), (main.id, "held", ["Main"]))
                    self.assertEqual(main.link.moves._ids("link-retired-"), [])

    def test_a_codex_one_comes_back_only_on_dead_and_only_its_own_account_s(self):
        """§0A A28 point 6. Work's sign-in on the Main Mac dies, and three Codex sign-ins lie put away under Work's name,
        each by a retire of this Mac's (`ghost_of` knows them): an older one of Work's, a newer one of Work's, and the
        newest, which is Home's. The newer one of Work's comes back over the dead one, as Sign In Again saves it."""
        rig, main, laptop, work = self.two_macs("codex")
        rig.lend(work, laptop)
        rig.run()
        rig.give_back(work)
        rig.run()
        epoch = self.link_of(main, work, "codex")["epoch"]
        older = self.put_away(main, "codex", WORK, work, "a" * 32)
        rig.live(60, step=60)
        newer = self.put_away(main, "codex", WORK, work, "b" * 32)
        rig.live(60, step=60)
        self.put_away(main, "codex", HOME, work, "c" * 32)
        work.ended = "by its owner"
        rig.live(9 * 3600, step=3600)
        main.tick()
        row, link = main.account(work, "codex"), self.link_of(main, work, "codex")
        self.assertEqual((row["credential_state"], link["holder"], link["status"]), ("fresh", main.id, "held"))
        self.assertGreater(link["epoch"], epoch)
        self.assertEqual((rig.where(newer)["on"], rig.where(older)["on"]), (["Main"], []))
        self.assertEqual(sorted(main.link.moves._ids("link-retired-")), ["a" * 32, "c" * 32])
        rig.nothing_lost(work, older)

    def test_nothing_comes_back_after_a_conflict(self):
        """Nobody knows which copy is the newer one, also once a Mac says its own is dead. (This Mac's books explain the
        Laptop's holding: it named the Laptop the holder at that epoch, `info.named`. One that nothing explains is
        passed over, §0A A34 point 3.)"""
        rig, main, laptop, work = self.lent()
        rig.give_back(work)
        rig.run()
        rig.may_lose(work)
        epoch = self.link_of(main, work)["epoch"]
        main.link.store.note_peer(laptop.id, named={protocol.account_ref("claude_cli", work.identity): epoch})
        holding = {"provider": "claude_cli", "identity": work.identity, "main_id": None, "status": "held",
                   "epoch": epoch, "keep": False, "idle_s": 0.0, "login_ends_at": None, "health": "ok"}
        main.link.moves.on_holdings(laptop.id, [holding])
        main.link.said[laptop.id] = [{**holding, "health": "needs_signin"}]
        self.assertTrue(main.link.dead(protocol.account_ref("claude_cli", work.identity)))
        main.tick()
        self.assertEqual((self.link_of(main, work)["status"], len(main.link.moves._ids("link-retired-"))),
                         ("conflict", 1))

    def test_a_bring_back_cut_short(self):
        """T7's crash column, as M2's: the record goes into the frozen row first, then one transaction; a crash before
        it does it again, one after it leaves the put-away copy beside the row, which the next pass deletes."""
        def make():
            rig, main, laptop, work = self.lent()
            main.sign_in(WORK)
            self.settle(rig, main, laptop)
            with mock.patch.object(Moves, "_bring_back"):
                self.died(rig, main, laptop, work)
            self.assertEqual(self.link_of(main, work)["status"], "signin")
            return rig

        def then(rig, last):
            main = rig["Main"]
            again = [line for line in rig.authority.sign_ins if line.email == WORK][-1]
            # The same tick renews the sign-in that came back. Only between its note that it asks and the answer on the
            # disk nobody can tell what became of the login, as with any renewal (RenewingTests).
            stash = f"vault:cli-stash-{main.account(again)['id']}"
            unsure = last.startswith("provider:") or last == stash and rig.steps.count(f"Main: {stash}") % 2
            self.settle(rig, main, rig["Laptop"])
            link = main.link.store.account("claude_cli", again.identity)
            self.assertEqual((link["holder"], link["status"], main.link.moves._ids("link-retired-")),
                             (main.id, "held", []))
            if unsure:
                self.assertIn(("claude_cli", again.identity), main.asks())
                rig.nothing_lost(again)
                return
            self.assertEqual(rig.where(again)["on"], ["Main"])
            rig.nothing_lost()
        self.assertGreater(crash_everywhere(make, lambda rig: rig["Main"].tick(), then, meanwhile=(False,)), 3)


class OfferBackTests(EpochTestCase):
    """T6 of §6.14, on a Linked Mac: put away is not final while nobody has a working sign-in of the account. Its newest
    put-away one that the deck's `link` sends goes to the Main Mac as a delivery, and stays put away until the answer."""

    def own(self, provider="claude_cli", *, live=False):
        """The Laptop's own sign-in of Work, put away by T1 to T4 as the Main Mac has a working one: (rig, Main, Laptop,
        the Main Mac's Work, the Laptop's)."""
        rig, main, laptop, work = self.two_macs(provider)
        mine = laptop.add(provider, WORK, live=live)
        laptop.tick()
        rig.run()
        self.assertIn("move", laptop.link.moves.retire(provider, mine.identity))
        return rig, main, laptop, work, mine

    @staticmethod
    def dies(rig, main, work):
        """Work's sign-in on the Main Mac ends, and the Main Mac finds out."""
        work.ended = "by its owner"
        try:
            main.renew(work, work.provider)     # refused: Claude Code's renewal raises, Codex's says so in the row
        except DeckError:
            pass

    @staticmethod
    def deck_says(mac, who, **link):
        """The account's `link` in the Linked Mac's deck says so, as the Main Mac could."""
        ref, deck = protocol.account_ref(who.provider, who.identity), mac.link.deck
        mac.link.deck = {**deck, "accounts": [{**one, "link": {**one["link"], **link}} if (
            one.get("link") or {}).get("ref") == ref else one for one in deck["accounts"]]}

    @staticmethod
    def offers(mac):
        return [move for move in mac.tables().moves if move["kind"] == "deliver"]

    def test_on_dead_it_goes_to_the_main_mac(self):
        """The Main Mac's own sign-in of Work dies: the deck says `dead`, and the Laptop's put-away one goes there and
        replaces it. Its put-away copy goes with the answer."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, mine = self.own(provider)
                self.dies(rig, main, work)
                self.settle(rig, main, laptop)
                (offer,) = self.offers(laptop)
                self.assertEqual(offer["state"], "took")
                self.assertEqual((rig.where(mine)["on"], laptop.link.moves._ids("link-retired-")), (["Main"], []))
                rig.nothing_lost()

    def test_what_the_deck_s_column_sends(self):
        """The table of §6.14: on `dead` any; on `conflict` one without the mark; on `signin` a Claude Code one without
        it; on `kept`, or on a refused look (§0A A29 point 1), none. One with the mark goes `rebuilt`."""
        sends = {"dead": (True, True, True), "conflict": (True, True, False), "signin": (True, False, False),
                 "kept": (False, False, False), "refused": (False, False, False)}
        for column, (claude, plain_codex, marked) in sends.items():
            for provider, copied in (("claude_cli", False), ("codex", False), ("claude_cli", True), ("codex", True)):
                with self.subTest(column=column, provider=provider, copied=copied):
                    rig, main, laptop, work, mine = self.own(provider)
                    moves = laptop.link.moves
                    (name,) = moves._ids("link-retired-")
                    if copied:
                        kept = moves._record("link-retired-" + name)
                        moves._put_away(name, provider, mine.identity, kept["record"], copied="copy")
                    self.deck_says(laptop, work, holder=None, status="lent" if column == "refused" else column,
                                   dead=column == "dead", refused=column == "refused")
                    laptop.tick()
                    expected = marked if copied else claude if provider == "claude_cli" else plain_codex
                    self.assertEqual(len(self.offers(laptop)), int(expected))
                    if expected:
                        out = moves._record("link-out-" + self.offers(laptop)[0]["id"])
                        self.assertEqual((out["retired"], out["rebuilt"]), (name, copied))

    def test_a_codex_one_of_another_account_is_never_sent(self):
        """§0A A28 point 6: one that `codex.identity_key` says is another account's stays put away; the Main Mac would
        decline it each time."""
        rig, main, laptop, work, mine = self.own("codex")
        moves = laptop.link.moves
        (name,) = moves._ids("link-retired-")
        _other, login = rig.authority.sign_in("codex", HOME)
        moves._put_away(name, "codex", mine.identity, login)
        self.deck_says(laptop, work, holder=None, status="conflict", dead=True)
        laptop.tick()
        self.assertEqual((self.offers(laptop), moves._ids("link-retired-")), ([], [name]))

    def test_a_touched_one_is_renewed_first(self):
        """§6.1 rule 1: a session here may remember the login, so it is renewed (`prove`) before it leaves, and the new
        login takes the old one's place. Refused, the sign-in is dead and goes; another answer, or none, and it stays and
        is tried again after 10 minutes."""
        for step in (None, "refused", "lost", "rejected"):
            with self.subTest(step=step):
                rig, main, laptop, work, mine = self.own(live=True)
                moves = laptop.link.moves
                (name,) = moves._ids("link-retired-")
                before = moves._record("link-retired-" + name)["record"]["fingerprint"]
                self.assertTrue(laptop.engine.cli.touched(moves._record("link-retired-" + name)["record"]))
                self.deck_says(laptop, work, holder=None, status="signin", dead=False)
                if step:
                    rig.authority.next(step, mac="Laptop")
                laptop.tick()
                kept = moves._record("link-retired-" + name)
                if step == "refused":
                    self.assertEqual((kept, self.offers(laptop)), (None, []))
                    rig.may_lose(mine)
                    continue
                if step in ("lost", "rejected"):
                    self.assertEqual((kept["record"]["fingerprint"], kept["tries"], self.offers(laptop)), (before, 1, []))
                    laptop.tick()
                    self.assertEqual((moves._record("link-retired-" + name)["tries"], self.offers(laptop)), (1, []))
                    if step == "lost":
                        continue
                    rig.live(protocol.RETURN_RETRY + 60, step=300)
                    self.deck_says(laptop, work, holder=None, status="signin", dead=False)
                    laptop.tick()
                    kept = moves._record("link-retired-" + name)
                (offer,) = self.offers(laptop)
                self.assertNotEqual(kept["record"]["fingerprint"], before)
                self.assertFalse(kept["record"]["touched"])
                self.assertEqual(moves._record("link-out-" + offer["id"])["record"]["fingerprint"],
                                 kept["record"]["fingerprint"])

    def test_not_while_claude_code_starts_nothing_by_itself(self):
        """§6.1: for 10 minutes after a move without an answer nothing of Claude Code starts by itself, T6 neither."""
        rig, main, laptop, work, mine = self.own()
        laptop.link.moves._no_answer()
        self.deck_says(laptop, work, holder=None, status="signin", dead=False)
        laptop.tick()
        self.assertEqual(self.offers(laptop), [])
        rig.live(protocol.NO_ANSWER_PAUSE + 60, step=300)
        self.deck_says(laptop, work, holder=None, status="signin", dead=False)
        laptop.tick()
        self.assertEqual(len(self.offers(laptop)), 1)

    def test_kept_here_instead_it_takes_its_put_away_copy(self):
        """N58: the Laptop holds Work with a dead sign-in, so the delivery T6 makes of a put-away one is saved here,
        as Sign In Again saves one, and that `link-retired` goes right after."""
        rig, main, laptop, work = self.lent()
        moves = laptop.link.moves
        again, login = rig.authority.sign_in("claude_cli", WORK)
        moves._put_away("d" * 32, "claude_cli", work.identity, {**profile(*login, laptop.clock()), "touched": False})
        work.ended = "by its owner"
        rig.live(9 * 3600, step=3600)           # an access token lasts 8 hours
        self.settle(rig, main, laptop)
        (offer,) = self.offers(laptop)
        self.assertEqual(offer["state"], "aborted")
        self.assertEqual((rig.where(again)["on"], moves._ids("link-retired-")), (["Laptop"], []))
        rig.nothing_lost()

    def test_kept_here_a_codex_one_that_a_retire_put_away(self):
        """P8-5: N58 for Codex, the put-away sign-in being the Laptop's own, which a retire put away (the merge's rule 1).
        The Laptop borrows the Main Mac's Work, whose sign-in then ends while Codex is on another account here. T6's
        delivery of the put-away one is saved here as T7 brings one back (`back`): this Mac's retire gave that sign-in
        to nobody, so `left` doesn't hold it. Before, the save was refused at every pass, the delivery stayed `freezing`
        for good, and both Macs asked for a sign-in."""
        rig, main, laptop, work, mine = self.own("codex")
        rig.run()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        self.assertEqual(laptop.live("codex"), work.identity)
        laptop.add("codex", "solo@example.test", live=True)
        work.ended = "by its owner"
        rig.live(9 * 3600, step=3600)           # Work isn't in use here, so its renewal is tried, and refused
        self.settle(rig, main, laptop)
        (offer,) = self.offers(laptop)
        self.assertEqual(offer["state"], "aborted")
        self.assertEqual((rig.where(mine)["on"], laptop.link.moves._ids("link-retired-"), laptop.asks(), main.asks()),
                         (["Laptop"], [], set(), set()))
        rig.nothing_lost()

    def test_never_one_that_would_stay_or_that_was_replaced(self):
        """One that a new sign-in replaced is never sent (§0A A53), whoever has the account. Nor one with the mark of a
        copied Mac while this Mac has the account with a dead sign-in: its delivery would stay where it lay
        (`_keep_delivery`), and T6 made one at each pass (REVIEW-SIGNED-IN-AGAIN F3, the lead's probe)."""
        rig, main, laptop, work, mine = self.own("codex")
        moves = laptop.link.moves
        (name,) = moves._ids("link-retired-")
        record = moves._record("link-retired-" + name)["record"]
        moves._put_away(name, "codex", mine.identity, record, copied="copy", replaced=True)
        self.deck_says(laptop, work, holder=None, status="signin", dead=True)
        laptop.tick()
        self.assertEqual((self.offers(laptop), moves._ids("link-retired-")), ([], [name]))
        moves._put_away(name, "codex", mine.identity, record, copied="copy")
        rig.run()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        self.assertEqual(laptop.live("codex"), work.identity)
        laptop.add("codex", "solo@example.test", live=True)
        work.ended = "by its owner"
        rig.live(9 * 3600, step=3600)           # Work isn't in use here, so its renewal is tried, and refused
        self.settle(rig, main, laptop)
        self.assertEqual((self.offers(laptop), moves._ids("link-retired-"), laptop.asks()),
                         ([], [name], {work.account}))

    def test_nothing_while_the_plan_waits_or_the_deck_is_old(self):
        """T6 runs on a Linked Mac whose merge plan is confirmed, by the current deck (`deck_is_current`)."""
        for why in ("plan", "deck"):
            with self.subTest(why=why):
                rig, main, laptop, work, mine = self.own()
                self.deck_says(laptop, work, holder=None, status="signin", dead=False)
                if why == "plan":
                    laptop.link.store.set_meta(merge={"state": "ready", "outcomes": {}})
                    laptop.tick()
                else:
                    with mock.patch.object(laptop.link, "deck_is_current", return_value=False):
                        laptop.tick()
                self.assertEqual(self.offers(laptop), [])

    def test_an_offer_back_cut_short(self):
        """T6's crash column, as D1 to D4's: the sign-in goes to the Main Mac, or stays put away and goes at a later
        pass; never two usable copies, and never lost."""
        def make():
            rig, main, laptop, work, mine = self.own()
            self.dies(rig, main, work)
            with mock.patch.object(Moves, "_offer_back"):
                self.settle(rig, main, laptop)
            return rig

        def then(rig, last):
            main, laptop = rig["Main"], rig["Laptop"]
            self.settle(rig, laptop, main)
            mine = [line for line in rig.authority.sign_ins if line.email == WORK][-1]
            self.assertEqual((rig.where(mine)["on"], laptop.link.moves._ids("link-retired-")), (["Main"], []))
            rig.nothing_lost()
        self.assertGreater(crash_everywhere(make, lambda rig: rig["Laptop"].tick(), then, on="Laptop",
                                            meanwhile=(False,)), 3)


class CodexBackInTests(DeliverTestCase):
    """§0A A39 point 4 (changed 22:30): the Main Mac's Codex is on Work, whose stored sign-in is refused (A39) or dead
    (A14), and a new sign-in of Work comes from the Laptop and takes the row. The login Codex had is put away, and
    Codex gets the one that came by R7's switch as soon as no Codex runs, at each pass until it has; while a Codex runs,
    nothing changes in Codex. After the switch the rig needs no `excused`: no login that this Mac put away is left in
    an app, and the row is `refused` no more at the next reads."""

    def stored(self, rig, main, work, case):
        if case == "refused":
            return RefusedStoredTests.refused(self, rig, main, work)
        main.use(work, "codex")
        work.ended = "by its owner"
        main.engine.store.update(main.account(work, "codex")["id"], credential_state="reauth_required")
        rig.excused.add(work)
        return codex.fingerprint(main.record(work, "codex"))

    @staticmethod
    def app(main):
        return codex.fingerprint(main.live_login("codex"))

    def taken(self, rig, main, laptop, work, came, stored):
        self.assertEqual(main.move_state(came), "took")
        away = [codex.fingerprint(one["record"]) for _name, one in main.link.moves._put_aways().get(
            ("codex", work.identity), [])]
        self.assertEqual((codex.fingerprint(main.record(work, "codex")) != stored, away), (True, [stored]))

    def switched(self, rig, main, work, stored):
        record = codex.fingerprint(main.record(work, "codex"))
        self.assertEqual((self.app(main), record == stored), (record, False))   # nothing saved over it on the way
        self.assertTrue(main.engine.accounts.gone(stored))
        for _ in range(3):
            rig.live(600, step=300)
        self.assertEqual((self.app(main) == codex.fingerprint(main.record(work, "codex")),
                          "refused" in main.account(work, "codex")["flags"]), (True, False))
        rig.excused.discard(work)
        rig.check()
        rig.nothing_lost()

    def test_codex_gets_the_sign_in_that_came(self):
        for case in ("refused", "dead"):
            with self.subTest(case=case):
                rig, main, laptop, work = self.two_macs("codex")
                stored = self.stored(rig, main, work, case)
                came = self.signed_in(laptop, WORK, "codex")
                rig.run()
                laptop.tick()
                rig.run()
                self.taken(rig, main, laptop, work, came, stored)
                main.tick()
                self.switched(rig, main, work, stored)

    def test_not_while_a_codex_runs(self):
        for case in ("refused", "dead"):
            with self.subTest(case=case):
                rig, main, laptop, work = self.two_macs("codex")
                stored = self.stored(rig, main, work, case)
                session = main.session("codex")
                came = self.signed_in(laptop, WORK, "codex")
                rig.run()
                laptop.tick()
                rig.run()
                self.taken(rig, main, laptop, work, came, stored)
                for _ in range(3):
                    main.tick()
                self.assertEqual(self.app(main), stored)
                session.end()
                main.tick()
                self.switched(rig, main, work, stored)

    def test_a_crash_between_the_take_and_the_switch(self):
        for case in ("refused", "dead"):
            with self.subTest(case=case):
                rig, main, laptop, work = self.two_macs("codex")
                stored = self.stored(rig, main, work, case)
                came = self.signed_in(laptop, WORK, "codex")
                with main.crash(when=lambda: main.move_state(came) == "took"):
                    rig.run()
                    laptop.tick()
                    rig.run()
                self.assertEqual(self.app(main), stored)
                main.start()
                rig.run()
                main.tick()
                self.taken(rig, main, laptop, work, came, stored)
                self.switched(rig, main, work, stored)

    def test_a_login_typed_by_hand_since_stays_in_codex(self):
        """A login the person typed into Codex since the take is theirs: it becomes Work's, and Codex keeps it."""
        rig, main, laptop, work = self.two_macs("codex")
        stored = self.stored(rig, main, work, "dead")
        session = main.session("codex")
        came = self.signed_in(laptop, WORK, "codex")
        rig.run()
        laptop.tick()
        rig.run()
        self.taken(rig, main, laptop, work, came, stored)
        hand = main.type_login("codex", WORK)
        session.end()
        main.tick()
        self.assertEqual(rig.authority.found(main.live_login("codex"))[0][0], hand)
        rig.excused.discard(work)

    def put_away(self, case, way):
        """REVIEW-RECHECK-END N1: while a Codex runs on the Main Mac after the take, Work is put away there, by a claim
        above the row's epoch or by a goodbye that names it `kept`. The login Codex has is one this Mac put away: it is
        only cleared, at once, and the one that came is what is put away, not lost. (Without the change Codex's ended
        login was saved over it, and it was lost.)"""
        rig, main, laptop, work = self.two_macs("codex")
        stored = self.stored(rig, main, work, case)
        session = main.session("codex")
        came = self.signed_in(laptop, WORK, "codex")
        rig.run()
        laptop.tick()
        rig.run()
        self.taken(rig, main, laptop, work, came, stored)
        epoch = main.link.store.account("codex", work.identity)["epoch"] + 1
        says = [UnexplainedHoldingTests.says("codex", work.identity, epoch, "kept" if way == "goodbye" else "held")]
        if way == "claim":
            main.link.moves.on_holdings(laptop.id, says)
            main.tick()
            rig.run()
        else:
            with mock.patch.object(laptop.link.moves, "holdings", return_value=says):
                GoodbyeTests.says_goodbye(laptop)
                rig.run()
                main.tick()
                rig.run()
        away = [codex.fingerprint(one["record"]) for _name, one in main.link.moves._put_aways().get(
            ("codex", work.identity), [])]
        self.assertEqual((self.app(main), [place.partition(":")[0] for place in rig.where(came)["put away"]],
                          stored in away), (None, ["Main"], True))
        session.end()
        main.tick()
        self.assertIsNone(self.app(main))
        rig.excused.discard(work)
        rig.check()
        rig.nothing_lost(came)      # put away here, as a claim or a kept goodbye has it where that Mac has none

    def test_put_away_before_the_switch(self):
        for case in ("refused", "dead"):
            for way in ("claim", "goodbye"):
                with self.subTest(case=case, way=way):
                    self.put_away(case, way)


class CodexBackInServiceTests(DeliverTestCase):
    """The switch and N1's walk with the real LinkService, as the re-check tried them (REVIEW-RECHECK-END N1)."""
    service = LinkService
    stored, taken, switched, put_away = (CodexBackInTests.stored, CodexBackInTests.taken, CodexBackInTests.switched,
                                         CodexBackInTests.put_away)
    app = staticmethod(CodexBackInTests.app)
    test_codex_gets_the_sign_in_that_came = CodexBackInTests.test_codex_gets_the_sign_in_that_came
    test_put_away_before_the_switch = CodexBackInTests.test_put_away_before_the_switch


class NewerReturnTests(TwoMacsTestCase):
    """§6.4, last paragraph (§0A A11): a return that meets a usable row on the Main Mac, above that row's epoch, is the
    newer. The Main Mac puts its own away first, as for a claim: kept, unless it is dead (T3). Not a Codex one that
    works: it stays, and the one that came is put away (§0A A18 point 3 c). The merge plan's rule 2 sends one so."""

    def offered(self, provider, *, dead):
        """Work is saved on the Main Mac, and the Laptop had its own sign-in of Work when it was linked, `adopted` at a
        new epoch as the merge plan makes it (§7.4). The Main Mac's own is dead, or works. Answers once the Laptop's
        give back (`own`) is on its way."""
        rig = self.rig(moves=Moves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add(provider, HOME, live=True)
        work = main.add(provider, WORK)
        mine = laptop.add(provider, WORK)
        rig.link(main, laptop)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        if dead:
            work.ended = "by its owner"
            try:
                main.renew(work, provider)      # refused: Claude Code's renewal raises, Codex's says so in the row
            except DeckError:
                pass
            self.assertTrue(main.link.dead(protocol.account_ref(provider, work.identity)))
        store, row = laptop.link.store, laptop.account(mine, provider)
        epoch = store.next_epoch()
        laptop.link.moves.set_epoch(row, epoch)
        store.set_account(provider, mine.identity, main_id=None, holder=laptop.id, status="adopted", epoch=epoch)
        self.assertIn("move", laptop.link.moves.give_back(provider, mine.identity, reason="own"))
        return rig, main, laptop, work, mine

    @staticmethod
    def settle(rig, *macs):
        for _ in range(3):
            for mac in macs:
                mac.link.send_soon()
            rig.run()
            for mac in macs:
                mac.tick()

    def test_the_main_mac_s_own_goes_first(self):
        """Its own sign-in is put away, kept when it works and not when it is dead, with a line in the history; the
        return is taken at its epoch. A Codex one that works stays, gets that epoch, and the one that came is put away."""
        for provider, dead in (("claude_cli", True), ("claude_cli", False), ("codex", True), ("codex", False)):
            with self.subTest(provider=provider, dead=dead):
                rig, main, laptop, work, mine = self.offered(provider, dead=dead)
                self.settle(rig, laptop, main)
                back = laptop.tables().moves[-1]
                link = main.link.store.account(provider, work.identity)
                self.assertEqual((back["kind"], back["state"]), ("return", "took"))
                self.assertEqual((link["holder"], link["status"], link["epoch"]), (main.id, "held", back["epoch"]))
                self.assertEqual(main.link.moves.epoch_of(main.account(work, provider)), back["epoch"])
                line = main.engine.store.events(1)[0]["message"]
                if provider == "codex" and not dead:
                    self.assertEqual((rig.where(work)["on"], rig.where(mine)["on"]), (["Main"], []))
                    self.assertEqual([place.partition(":")[0] for place in rig.where(mine)["put away"]], ["Main"])
                    self.assertNotIn("came back", line)
                else:
                    self.assertEqual(rig.where(mine)["on"], ["Main"])
                    self.assertEqual(len(main.link.moves._ids("link-retired-")), 0 if dead else 1)
                    self.assertEqual(line, f"{main.account(work, provider)['label']} came back from Laptop. It is newer "
                                           "than the sign-in here, which was put away.")
                rig.nothing_lost(*[work] * dead)

    def test_a_declined_one_leaves_no_second_usable_copy(self):
        """§0A A35 point 1 (P8-9, S19's walk 17 in its shape): the whole Main Mac is put back from a copy made before it
        lent Work (Codex), and the Laptop's return of Work comes after. It is above the epoch the Main Mac knows, and
        the Main Mac's own Work works, so that stays for the take (§0A A18 point 3 c); but the return can't be opened,
        as the key it is sealed to is newer than the copy: declined `unreadable`. Before that is told, the Main Mac's
        own goes out of use: kept, a claim (no lend to the Laptop at that epoch is on record), the Laptop the holder at
        the return's epoch. The Laptop has Work back, and only it can use it. Before, both could, until its next ctl."""
        rig, main, laptop, work = self.two_macs("codex")
        saved = main.copy()
        rig.lend(work, laptop)
        rig.run()
        rig.give_back(work)                     # its take uses the Main Mac's key, which the copy has, and replaces it
        rig.run()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        rig.partition(main, laptop)
        rig.give_back(work)
        rig.run()
        main.stop()
        main.put_back(saved, "whole")
        main.start()
        rig.partition(main, laptop, on=False)
        self.settle(rig, laptop, main)
        (back,) = [move for move in main.tables().moves if move["kind"] == "return"]
        (away,) = [move for move in main.tables().moves if move["kind"] == "retire"]
        link = main.link.store.account("codex", work.identity)
        self.assertEqual((back["state"], back["reason"], away["state"], away["epoch"]),
                         ("declined", "unreadable", "retired", back["epoch"]))
        self.assertEqual((link["holder"], link["status"], link["epoch"]), (laptop.id, "lent", back["epoch"]))
        self.assertEqual(main.link.store.peer(laptop.id)["info"]["claimed"],
                         {protocol.account_ref("codex", work.identity): None})
        self.assertEqual((rig.where(work)["on"], [place.partition(":")[0] for place in rig.where(work)["put away"]]),
                         (["Laptop"], ["Main"]))
        rig.nothing_lost()

    def test_a_newer_return_cut_short(self):
        """R2 and R5's crash column: the return is taken, or declined and back on the Laptop, and one Mac at most can
        use the sign-in. Once the Main Mac has put its own away at the return's epoch, the same offer is `stale_epoch`
        there, and the Laptop has it back (§6.2)."""
        def make():
            return self.offered("claude_cli", dead=True)[0]

        def then(rig, last):
            main, laptop = rig["Main"], rig["Laptop"]
            self.settle(rig, laptop, main)
            *dead, mine = [line for line in rig.authority.sign_ins if line.email == WORK]
            # §6.13: what R4b's renewal was told died with AccountDeck, or nobody can say whether it was asked.
            asked = last in ("provider:ask", "provider:answer") or last.startswith("vault:cli-stash-")
            self.assertEqual(len(rig.where(mine)["on"]), 1 - (asked and rig.where(mine)["lost"]))
            rig.nothing_lost(*dead, *[mine] * asked)
        self.assertGreater(crash_everywhere(make, lambda rig: (rig.run(), rig["Main"].tick()), then,
                                            meanwhile=(False,)), 5)


class MergeSeamTests(TwoMacsTestCase):
    """What the merge plan (link/merge.py, §7.4) calls, and what it leaves to Moves."""

    def test_a_wish_of_the_plan_is_no_give_back_of_the_pass(self):
        """Its ask 8: `back` "own" or "retire" is the plan's to try again, after its own checks; one that a crash left
        behind is never given back by a pass. Any other wish is."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        moves, row = laptop.link.moves, laptop.account(work)
        self.assertEqual((moves.rest(row), moves.in_use("claude_cli")), (0.0, moves._in_use("claude_cli")))
        for back in ("own", "retire", "manual"):
            laptop.link.store.set_account("claude_cli", work.identity, back=back)
            laptop.tick()
            rig.run()
            self.assertEqual(rig.where(work)["on"], ["Main" if back == "manual" else "Laptop"])
        rig.nothing_lost()


class RecallTests(TwoMacsTestCase):
    """§6.7: Ask for It Back sets `recall` in the Main Mac's link row; the Laptop copies it and gives the account back as
    soon as no session uses it, also when it is kept there. Nothing is taken by force."""

    def lent(self):
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        laptop.link.store.set_account("claude_cli", work.identity, keep=True)
        return rig, main, laptop, work

    def test_a_dead_login_by_hand_asks_nothing_once_the_account_is_back(self):
        """§0A A35 point 2 (P8-10, S19's walk 18 in its shape): Work is lent; on the Main Mac the person signs in to
        Work by hand, which stays in Claude Code unsaved (§7.4, `recall`), and the provider ends that login. Work
        comes back. Its row says what its record says, the working sign-in that came back, and asks for nothing; Claude
        Code's dead login is replaced by it. Before, the refused reads of the dead login marked the record that came
        back dead too, as if Claude Code had renewed past it, and Work asked for a new sign-in."""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        hand = main.type_login("claude_cli", WORK)
        main.tick()
        self.assertIsNotNone(main.link.store.account("claude_cli", work.identity)["recall"])
        hand.ended = "by its owner"
        rig.may_lose(hand)
        rig.give_back(work)
        rig.run()
        rig.live(9 * 3600, step=3600)           # the dead login's access token runs out, and its reads are refused
        link = main.link.store.account("claude_cli", work.identity)
        self.assertEqual((link["holder"], link["status"], main.record(work)["health"]), (main.id, "held", "ok"))
        self.assertNotIn(work.account, main.asks())
        self.assertEqual(main.engine.cli.live_fingerprint(), main.record(work)["fingerprint"])
        rig.nothing_lost()

    def test_a_working_login_by_hand_stays_once_the_account_is_back(self):
        """§0A A35 point 2, the other half: the login made by hand on the Main Mac while Work was away works. Work
        comes back; Claude Code keeps the login the person made, whatever the ends say, and the one that came back is
        in the row. Neither is lost. (With P8-10 alone, Claude Code's was replaced as `older`.)"""
        rig, main, laptop, work = self.two_macs()
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        hand = main.type_login("claude_cli", WORK)
        main.tick()
        rig.give_back(work)
        rig.run()
        rig.live(3 * 3600, step=3600)
        self.assertEqual((main.live("claude_cli"), rig.where(hand)["on"]), (work.identity, ["Main"]))
        rig.nothing_lost()

    def ask(self, rig, main, work, at):
        main.link.store.set_account("claude_cli", work.identity, recall=at)      # the service's link-recall
        main.link.send_soon()
        rig.run()

    def test_it_goes_back_once_no_session_uses_it(self):
        rig, main, laptop, work = self.lent()
        session = laptop.session()
        self.ask(rig, main, work, main.clock())
        rig.live(120)
        self.assertEqual(rig.where(work)["on"], ["Laptop"])                     # a session uses it
        self.assertIsNotNone(laptop.link.store.account("claude_cli", work.identity)["recall"])
        session.end()
        rig.live(300)
        self.assertEqual(rig.where(work)["on"], ["Main"])
        self.assertIsNone(main.link.store.account("claude_cli", work.identity)["recall"])
        rig.nothing_lost()

    def test_never_mind(self):
        rig, main, laptop, work = self.lent()
        session = laptop.session()
        self.ask(rig, main, work, main.clock())
        self.ask(rig, main, work, None)
        self.assertIsNone(laptop.link.store.account("claude_cli", work.identity)["recall"])
        session.end()
        rig.live(300)
        self.assertEqual(rig.where(work)["on"], ["Laptop"])                     # kept there, and nobody asks
        rig.nothing_lost()


class SwapTests(TwoMacsTestCase):
    """§6.6: the borrowed account runs out; the Main Mac lends another with `swap_for`, R7 switches to it, and once it is
    live the old one goes back."""

    def swapped(self, rig):
        main, laptop = rig["Main"], rig["Laptop"]
        work = next(one for one in rig.authority.sign_ins if one.email == WORK)
        answer = main.link.moves.lend(laptop.id, {"provider": "claude_cli", "swap_for": main.account(work)["id"]})
        self.assertIn("move", answer)
        rig.live(120)

    def make(self):
        rig, main, laptop, work = self.two_macs()
        main.add("claude_cli", "third@example.test")
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        return rig

    def test_the_old_one_goes_back_once_the_new_one_is_live(self):
        rig = self.make()
        work = next(one for one in rig.authority.sign_ins if one.email == WORK)
        self.swapped(rig)
        laptop = rig["Laptop"]
        new = next(one for one in rig.authority.sign_ins if one.identity == laptop.live("claude_cli"))
        self.assertNotEqual(new.email, WORK)
        self.assertEqual((rig.where(work)["on"], rig.where(new)["on"]), (["Main"], ["Laptop"]))
        self.assertEqual([(move["kind"], move["state"]) for move in laptop.tables().moves],
                         [("lend", "took"), ("lend", "took"), ("return", "took")])
        rig.nothing_lost()

    def test_a_swap_cut_short_on_the_linked_mac(self):
        """S1 to S5's crash column on the Laptop: the next tick sees two held accounts, the older one not live. R7's
        switch cut short is recovered as today; once the new account is live, by the owner's switch if need be, the
        old one goes back."""
        def settle(rig):
            rig.live(300, step=150)
            rig["Main"].link.send_soon()        # its heartbeat, sooner: an automatic return waits until it is heard
            rig.run()
            rig.live(120)

        def then(rig, last):
            settle(rig)
            laptop = rig["Laptop"]
            work = next(one for one in rig.authority.sign_ins if one.email == WORK)
            self.assertEqual([(mac.name, move["kind"]) for mac in rig.macs for move in mac.tables().moves
                              if move["closed"] is None], [])
            others = [link["identity"] for link in laptop.link.store.accounts()
                      if link["holder"] == laptop.id and link["identity"] != work.identity]
            new = next((one for one in rig.authority.sign_ins if one.identity in others), None)
            if last in ("provider:ask", "provider:answer") or last.startswith("vault:cli-stash-"):
                # §6.13: what a renewal (R7's of the new one, Seal's of the old one) was told died with AccountDeck, or
                # nobody can say whether it was asked: that account may ask for a sign-in. None is on two Macs.
                for one in filter(None, (work, new)):
                    self.assertLessEqual(len(rig.where(one)["on"]), 1)
                rig.nothing_lost(*filter(None, (work, new)))
                return
            if laptop.live("claude_cli") == work.identity:
                laptop.use(new)
                settle(rig)
            self.assertEqual(rig.where(work)["on"], ["Main"])
            held = [link for link in laptop.link.store.accounts() if link["holder"] == laptop.id]
            self.assertEqual(len(held), 1)
            rig.nothing_lost()
        # Started again at once only: the sweeps of a lend and a return cover the Main Mac going on meanwhile.
        self.assertGreater(crash_everywhere(self.make, self.swapped, then, on="Laptop", meanwhile=(False,)), 20)


class AdoptTests(EpochTestCase):
    """§7.4 "Later": a sign-in made on a Linked Mac after its plan becomes `adopted` (the merge's ask 11), and so does a
    login typed by hand for an account whose row is frozen there (`Moves.adopt`, its ask 12). On the Main Mac such a
    login counts as Sign In Again, or the account is asked back."""

    def returned(self):
        """Work lent to the Laptop and given back: its row there is frozen."""
        rig, main, laptop, work = self.lent()
        rig.give_back(work)
        self.settle(rig, main, laptop)
        self.assertTrue(is_frozen(laptop.account(work)))
        return rig, main, laptop, work

    def test_a_row_without_a_link_row_becomes_adopted(self):
        """Each tick, at next_epoch(), which goes beside the sign-in first, and the ledger item names it. Not while the
        plan waits for the owner: then it joins the plan."""
        for provider in ("claude_cli", "codex"):
            for state in ("waiting", "ready", None, "running", "done"):
                with self.subTest(provider=provider, state=state):
                    rig, main, laptop, work = self.two_macs(provider)
                    store = laptop.link.store
                    if state is not None:
                        store.set_meta(merge={"state": state, "outcomes": {}})
                    floor = store.meta("epoch_floor") or 0
                    lam = laptop.add(provider, LAMBDA)
                    laptop.tick()
                    link = store.account(provider, lam.identity)
                    if state in ("waiting", "ready"):
                        self.assertIsNone(link)
                        continue
                    self.assertEqual((link["holder"], link["status"]), (laptop.id, "adopted"))
                    self.assertGreater(link["epoch"], floor)
                    self.assertEqual(laptop.link.moves.epoch_of(laptop.account(lam)), link["epoch"])
                    self.assertTrue(laptop.link.keyring.settled(store))
                    self.assertEqual(laptop.link.moves._in_item(provider, lam.identity), link["epoch"])   # §3.4
                    rig.nothing_lost()

    def test_a_login_typed_by_hand_for_a_frozen_row_is_adopted(self):
        """The record first, at next_epoch(), then owner "v2" and `adopted`; then the merge's two rules decide."""
        rig, main, laptop, work = self.returned()
        before = self.link_of(laptop, work)["epoch"]
        typed = laptop.type_login("claude_cli", WORK)
        laptop.tick()
        link = self.link_of(laptop, work)
        self.assertFalse(is_frozen(laptop.account(work)))
        self.assertEqual((link["holder"], link["status"]), (laptop.id, "adopted"))
        self.assertGreater(link["epoch"], before)
        self.assertEqual(laptop.link.moves.epoch_of(laptop.account(work)), link["epoch"])
        self.assertEqual(laptop.record(work)["verified"], laptop.record(work)["fingerprint"])
        self.assertEqual((rig.where(typed)["on"], rig.where(work)["on"]), (["Laptop"], ["Main"]))
        rig.nothing_lost()

    def test_while_a_move_of_it_is_open_it_waits(self):
        """§6.1: nobody knows yet whether the old sign-in comes back. The login stays in Claude Code, unsaved, and is
        adopted at the first look after the move has closed."""
        rig, main, laptop, work = self.lent()
        main.stop()
        rig.give_back(work)
        laptop.tick()
        typed = laptop.type_login("claude_cli", WORK)
        laptop.tick()
        self.assertTrue(is_frozen(laptop.account(work)))
        self.assertNotEqual(self.link_of(laptop, work)["status"], "adopted")
        self.assertIsNotNone(laptop.link.store.open_move("claude_cli", work.identity))
        main.start()
        self.settle(rig, main, laptop)
        link = self.link_of(laptop, work)
        self.assertEqual((link["holder"], link["status"]), (laptop.id, "adopted"))
        self.assertEqual((rig.where(typed)["on"], rig.where(work)["on"]), (["Laptop"], ["Main"]))
        rig.nothing_lost()

    def test_one_of_another_account_is_not_adopted(self):
        """A11 point 4: whose login it is, Claude says. One that a session wrote back under Work's name, which is Home's,
        is left alone."""
        rig, main, laptop, work = self.returned()
        before = self.link_of(laptop, work)
        with mock.patch.object(laptop.engine.cli, "owner", return_value="another-account"):
            laptop.type_login("claude_cli", WORK)
            laptop.tick()
        self.assertTrue(is_frozen(laptop.account(work)))
        self.assertEqual(self.link_of(laptop, work), before)

    def test_on_the_main_mac_it_is_asked_back_while_another_mac_uses_it(self):
        """§7.4: it stays in Claude Code, unsaved, and the Main Mac asks for the account back; once it is back, the
        account is held here again and `mirror()` keeps the newer login."""
        rig, main, laptop, work = self.lent()
        main.type_login("claude_cli", WORK)
        main.tick()
        self.assertTrue(is_frozen(main.account(work)))
        self.assertIsNotNone(self.link_of(main, work)["recall"])
        rig.live(300)
        link = self.link_of(main, work)
        self.assertEqual((link["holder"], link["status"], link["recall"]), (main.id, "held", None))
        self.assertFalse(is_frozen(main.account(work)))
        rig.nothing_lost()

    def test_on_the_main_mac_it_counts_as_sign_in_again_when_nobody_holds_it(self):
        """The account is nobody's (`signin`): held here at next_epoch(), and the Laptop puts its dead copy away."""
        rig, main, laptop, work = self.lent()
        self.died(rig, main, laptop, work)
        self.assertEqual(self.link_of(main, work)["status"], "signin")
        before = self.link_of(main, work)["epoch"]
        typed = main.type_login("claude_cli", WORK)
        main.tick()
        link = self.link_of(main, work)
        self.assertEqual((link["holder"], link["status"]), (main.id, "held"))
        self.assertGreater(link["epoch"], before)
        self.settle(rig, main, laptop)
        self.assertEqual(rig.where(typed)["on"], ["Main"])
        rig.nothing_lost(work)

    def test_an_adoption_cut_short(self):
        """The crash column: before the transaction the record lies in the frozen row, and the next look does it again;
        after it the account is adopted."""
        def make():
            rig, main, laptop, work = self.returned()
            laptop.type_login("claude_cli", WORK)
            return rig

        def then(rig, last):
            main, laptop = rig["Main"], rig["Laptop"]
            typed = [line for line in rig.authority.sign_ins if line.email == WORK][-1]
            self.settle(rig, main, laptop)
            link = laptop.link.store.account("claude_cli", typed.identity)
            self.assertEqual((link["holder"], link["status"]), (laptop.id, "adopted"))
            self.assertEqual(rig.where(typed)["on"], ["Laptop"])
            rig.nothing_lost()
        self.assertGreater(crash_everywhere(make, lambda rig: rig["Laptop"].tick(), then, on="Laptop",
                                            meanwhile=(False,)), 3)


class CodexByHandTests(EpochTestCase):
    """§7.4 for Codex, which has no mirror(): the tick saves a login made by hand on a Linked Mac, and hands one of an
    account whose row is frozen to `Moves.adopt`, on either Mac."""

    def test_a_codex_login_typed_by_hand_is_saved_and_adopted(self):
        """On a Linked Mac; while its plan waits for the owner it is saved and joins the plan instead."""
        for state in (None, "waiting"):
            with self.subTest(state=state):
                rig, main, laptop, work = self.two_macs("codex")
                if state is not None:
                    laptop.link.store.set_meta(merge={"state": state, "outcomes": {}})
                lam = laptop.type_login("codex", LAMBDA)
                laptop.tick()
                laptop.tick()
                row, link = laptop.account(lam), self.link_of(laptop, lam, "codex")
                self.assertFalse(is_frozen(row))
                if state is None:
                    self.assertEqual((link["holder"], link["status"]), (laptop.id, "adopted"))
                else:
                    self.assertIsNone(link)
                self.assertEqual(rig.where(lam)["on"], ["Laptop"])
                rig.nothing_lost()

    def test_on_the_main_mac_one_without_a_row_stays_unsaved(self):
        """As in 2.3: the Main Mac only shows it as unsaved, and the owner saves it if they want."""
        rig, main, laptop, work = self.two_macs("codex")
        lam = main.type_login("codex", LAMBDA)
        main.tick()
        self.assertIsNone(main.account(lam))

    def test_a_codex_login_typed_by_hand_for_a_frozen_row_is_adopted(self):
        rig, main, laptop, work = self.lent("codex")
        rig.give_back(work)
        self.settle(rig, main, laptop)
        self.assertTrue(is_frozen(laptop.account(work)))
        typed = laptop.type_login("codex", WORK)
        laptop.tick()
        laptop.tick()
        link = self.link_of(laptop, work, "codex")
        self.assertFalse(is_frozen(laptop.account(work)))
        self.assertEqual((link["holder"], link["status"]), (laptop.id, "adopted"))
        self.assertEqual(laptop.link.moves.epoch_of(laptop.account(work)), link["epoch"])
        self.assertEqual((rig.where(typed)["on"], rig.where(work)["on"]), (["Laptop"], ["Main"]))
        rig.nothing_lost()

    def test_one_it_gave_away_is_no_login_made_by_hand(self):
        """§6.1 rule 3: the very login that went back is not taken in, were it in auth.json again. (The rig can't have
        it there: two Macs could use it, which it reports at once.)"""
        rig, main, laptop, work = self.lent("codex")
        old = laptop.record(work)
        rig.give_back(work)
        self.settle(rig, main, laptop)
        with mock.patch.object(laptop.engine.providers["codex"], "current", return_value=old), mock.patch.object(
                Moves, "adopt") as adopt:
            laptop.link.moves._codex_by_hand()
        adopt.assert_not_called()
        self.assertTrue(is_frozen(laptop.account(work)))

    def test_on_the_main_mac_it_is_asked_back_or_signed_in_again(self):
        """As for Claude Code: asked back while the Laptop uses it; held here when nobody does."""
        rig, main, laptop, work = self.lent("codex")
        main.type_login("codex", WORK)
        main.tick()
        main.tick()
        self.assertTrue(is_frozen(main.account(work)))
        self.assertIsNotNone(self.link_of(main, work, "codex")["recall"])


class TypedAwayTests(EpochTestCase):
    """§6.14, "A login typed by hand that the app leaves" (§0A A11): on the Main Mac one of an account another Mac
    holds, on a Linked Mac one whose account has a move open. It is in use and saved nowhere, and its frozen row can't
    take it; a switch away from it puts it away and goes on, with no Undo, and no row or epoch changes."""

    @staticmethod
    def typed(mac):
        return [move for move in mac.tables().moves if (move["kind"], move["reason"]) == ("retire", TYPED)]

    @staticmethod
    def put_away(rig, sign_in):
        """The Macs where it is put away."""
        return [place.partition(":")[0] for place in rig.where(sign_in)["put away"]]

    def test_the_main_mac_puts_it_away_and_switches(self):
        """Work is on the Laptop; Work typed by hand on the Main Mac is left in the app, and a switch to Home puts it
        away. Nothing else changes: Work stays the Laptop's, at its epoch."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                link = self.link_of(main, work, provider)
                typed = main.type_login(provider, WORK)
                main.tick()
                main.use(HOME, provider)
                (move,) = self.typed(main)
                self.assertEqual(move["state"], "retired")
                self.assertEqual(self.put_away(rig, typed), ["Main"])
                self.assertEqual(main.link.moves._record("link-retired-" + move["id"])["record"].get("touched"),
                                 True if provider == "claude_cli" else None)
                after = self.link_of(main, work, provider)
                self.assertEqual((after["holder"], after["epoch"]), (link["holder"], link["epoch"]))
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                rig.nothing_lost()

    def test_a_linked_mac_puts_away_one_whose_account_is_on_its_way(self):
        """The Laptop gives Work back while the Main Mac is off, and Work is typed by hand meanwhile: a switch to the
        Laptop's own Lambda puts it away. Once the return is taken, the put-away one is the Laptop's."""
        rig, main, laptop, work = self.lent()
        lam = laptop.add("claude_cli", LAMBDA)
        laptop.tick()
        main.stop()
        rig.give_back(work)
        laptop.tick()
        typed = laptop.type_login("claude_cli", WORK)
        laptop.tick()
        laptop.use(lam)
        (move,) = self.typed(laptop)
        self.assertEqual((move["state"], self.put_away(rig, typed)), ("retired", ["Laptop"]))
        main.start()
        self.settle(rig, main, laptop)
        self.assertEqual(rig.where(work)["on"], ["Main"])
        rig.nothing_lost()

    def test_a_switch_that_comes_to_nothing_leaves_it_where_it_was(self):
        """The record goes, then `aborted`: the app still has the login."""
        rig, main, laptop, work = self.lent()
        typed = main.type_login("claude_cli", WORK)
        main.tick()
        with mock.patch.object(CLITransaction, "write_login", side_effect=DeckError("Claude Code is busy.", "busy")):
            with self.assertRaises(AssertionError):
                main.use(HOME, "claude_cli")
        (move,) = self.typed(main)
        self.assertEqual((move["state"], main.link.moves._ids("link-retired-")), ("aborted", []))
        self.assertEqual(rig.where(typed)["on"], ["Main"])
        rig.nothing_lost()

    def test_one_that_recover_has_waits_for_it(self):
        """A switch that can't be put back is left for Recover: nobody can tell yet which login the app will have, so
        neither the switch nor a pass decides. After Recover the login is back in the app, and its put-away copy goes."""
        rig, main, laptop, work = self.lent()
        typed = main.type_login("claude_cli", WORK)
        main.tick()
        with mock.patch.object(CLITransaction, "commit", side_effect=OSError("disk")), mock.patch.object(
                CLITransaction, "rollback", side_effect=OSError("disk")):
            main.confirm("switch", id=main.account(HOME, "claude_cli")["id"])
        self.assertTrue(main.engine.recovery)
        main.tick()
        (move,) = self.typed(main)
        self.assertEqual(move["state"], "freezing")
        main.confirm("recover")
        main.tick()
        (move,) = self.typed(main)
        self.assertEqual((move["state"], main.link.moves._ids("link-retired-")), ("aborted", []))
        self.assertEqual(rig.where(typed)["on"], ["Main"])
        rig.nothing_lost()

    def test_a_standalone_mac_refuses_as_before(self):
        """Without a link nothing is put away: the switch fails as in 2.3, and the login stays where it is."""
        rig, main, laptop, work = self.lent()
        typed = main.type_login("claude_cli", WORK)
        main.tick()
        with mock.patch.object(main.link.store, "role", return_value="standalone"):
            self.assertFalse(main.link.moves.leaves_typed("claude_cli", main.account(work)))
        self.assertTrue(main.link.moves.leaves_typed("claude_cli", main.account(work)))
        self.assertEqual(rig.where(typed)["on"], ["Main"])

    def test_a_switch_away_cut_short(self):
        """The crash column: a crash before the switch commits leaves the login in the app and its put-away copy goes;
        one after leaves it put away, `retired`. Either way the pass decides it once the switch's recovery is through,
        and the sign-in is in exactly one of the two places."""
        def make():
            rig, main, laptop, work = self.lent()
            main.type_login("claude_cli", WORK)
            main.tick()
            return rig

        def then(rig, last):
            main = rig["Main"]
            typed = [line for line in rig.authority.sign_ins if line.email == WORK][-1]
            home = next(line for line in rig.authority.sign_ins if line.email == HOME)
            # The switch renews Home first. Only between its note that it asks and the answer on the disk nobody can
            # tell what became of that login, as with any renewal (RenewingTests): Home may ask for a sign-in then.
            stash = f"vault:cli-stash-{main.account(home)['id']}"
            unsure = last.startswith("provider:") or last == stash and rig.steps.count(f"Main: {stash}") % 2
            self.settle(rig, main, rig["Laptop"])
            if main.engine.recovery:
                main.confirm("recover")
                self.settle(rig, main, rig["Laptop"])
            self.assertEqual([move["state"] for move in self.typed(main) if move["closed"] is None], [])
            where = rig.where(typed)
            self.assertEqual(len(where["on"]) + len(where["put away"]), 1)
            rig.nothing_lost(*((home,) if unsure else ()))
        self.assertGreater(crash_everywhere(make, lambda rig: rig["Main"].use(HOME, "claude_cli"), then,
                                            meanwhile=(False,)), 5)


class ShownTests(EpochTestCase):
    """§7.4 on the Main Mac: a Linked Mac's own sign-in (`adopted`) counts only where nobody else has the account; then
    a frozen row shows it there, at most ADOPTED_ROWS_MAX for one Mac, and it is brought when it comes."""

    def own(self, rig, main, laptop, email=LAMBDA):
        mine = laptop.add("claude_cli", email)
        laptop.tick()
        self.settle(rig, main, laptop)
        return mine

    def test_a_linked_mac_s_own_shows_on_the_main_mac(self):
        """A frozen row with the holding's label and no e-mail, marked `shows`; when the sign-in comes, R5 takes the mark
        off, gives the row the provider's e-mail and marks it brought."""
        rig, main, laptop, work = self.two_macs()
        lam = self.own(rig, main, laptop)
        link = self.link_of(main, lam)
        row = next(one for one in main.engine.store.accounts() if one["identity"] == lam.identity)
        self.assertTrue(is_frozen(row))
        self.assertEqual((row["flags"].get("shows"), row["email"], row["label"]),
                         (laptop.id, "", laptop.account(lam)["label"]))
        self.assertEqual((link["holder"], link["status"], link["epoch"]),
                         (laptop.id, "adopted", self.link_of(laptop, lam)["epoch"]))
        rig.give_back(lam, reason="own")
        self.settle(rig, main, laptop)
        row = main.account(lam)
        self.assertFalse(is_frozen(row))
        self.assertNotIn("shows", row["flags"])
        self.assertEqual((row["email"], row["flags"]["brought"]["mac"]), (LAMBDA, laptop.id))
        rig.nothing_lost()

    def test_where_somebody_has_it_it_doesn_t_count(self):
        """The Main Mac holds Work: the Laptop's own Work changes nothing here."""
        rig, main, laptop, work = self.two_macs()
        before = (main.account(work), self.link_of(main, work))
        self.own(rig, main, laptop, WORK)
        self.assertEqual((main.account(work), self.link_of(main, work)), before)

    def test_at_most_adopted_rows_max_for_one_mac(self):
        rig, main, laptop, work = self.two_macs()
        with mock.patch.object(protocol, "ADOPTED_ROWS_MAX", 1):
            self.own(rig, main, laptop)
            self.own(rig, main, laptop, "kappa@example.test")
        shown = [one for one in main.engine.store.accounts() if one["flags"].get("shows") == laptop.id]
        self.assertEqual(len(shown), 1)

    def test_one_that_goes_there_takes_its_row_along(self):
        """Removed on the Laptop, it is no longer named: the row that only showed it goes, as it never held a sign-in."""
        rig, main, laptop, work = self.two_macs()
        lam = self.own(rig, main, laptop)
        laptop.engine.store.remove(laptop.account(lam)["id"])
        self.settle(rig, main, laptop)
        self.assertEqual([one for one in main.engine.store.accounts() if one["identity"] == lam.identity], [])
        self.assertIsNone(self.link_of(main, lam))


class OwnReportTests(EpochTestCase):
    """§0A A45 point 1 and A41 point 1 (REVIEW-RECHECK-END N2): "this is my own sign-in" (`adopted`) is no way round a
    claim. Where the Main Mac's row names that Mac `lent` it changes nothing; where the row names nobody, above its
    epoch it is the claim it is, believed and told, and below it nothing. Nor does it explain a goodbye (`_given`)."""

    says = staticmethod(UnexplainedHoldingTests.says)
    own = ShownTests.own

    @staticmethod
    def row(main, work, provider):
        link = main.link.store.account(provider, work.identity)
        return link["holder"], link["status"], link["epoch"]

    def test_beside_a_lend_it_changes_nothing(self):
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                before = self.row(main, work, provider)
                main.link.moves.on_holdings(laptop.id, [self.says(provider, work.identity, before[2] + 5, "adopted")])
                self.assertEqual(self.row(main, work, provider), before)

    def test_above_a_row_that_names_nobody_it_is_a_claim(self):
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                epoch = self.row(main, work, provider)[2]
                dead = dict(self.says(provider, work.identity, epoch), health="needs_signin")
                main.link.moves.on_holdings(laptop.id, [dead])
                self.assertEqual(self.row(main, work, provider), (None, "signin", epoch))
                if epoch > 1:
                    main.link.moves.on_holdings(laptop.id, [self.says(provider, work.identity, epoch - 1, "adopted")])
                    self.assertEqual(self.row(main, work, provider), (None, "signin", epoch))
                main.link.moves.on_holdings(laptop.id, [self.says(provider, work.identity, epoch + 5, "adopted")])
                self.assertEqual(self.row(main, work, provider), (laptop.id, "lent", epoch + 5))
                ref = protocol.account_ref(provider, work.identity)
                self.assertIn(ref, main.link.store.peer(laptop.id)["info"].get("claimed") or {})
                self.assertIn(CLAIM_UNLENT.format(mac="Laptop", label=main.account(work, provider)["label"]),
                              [event["message"] for event in main.engine.store.events(10)])

    def test_it_explains_no_goodbye(self):
        """Two sign-ins of the Laptop's own, shown here as `adopted`, and a goodbye that names both `kept` (an honest
        one never names its own): no give explains them, two of one app, so neither is believed."""
        rig, main, laptop, work = self.two_macs()
        mine = [self.own(rig, main, laptop), self.own(rig, main, laptop, "kappa@example.test")]
        kept = [self.says("claude_cli", one.identity, self.link_of(main, one)["epoch"], "kept") for one in mine]
        self.assertEqual([self.link_of(main, one)["status"] for one in mine], ["adopted", "adopted"])
        with mock.patch.object(laptop.link.moves, "holdings", return_value=kept):
            GoodbyeTests.says_goodbye(laptop)
            rig.run()
            main.tick()
            rig.run()
        self.assertIsNotNone(main.link.store.peer(laptop.id)["removed"])
        self.assertNotIn("kept", [(self.link_of(main, one) or {}).get("status") for one in mine])



class HereAgainTests(EpochTestCase):
    """§0A A45 point 1, added 00:43 (the second re-check's N-B): the owner removes the Laptop here while it has Work,
    and links it again later. It brings Work as its own (`adopted`), above a row that names nobody. This Mac does have
    a record of lending it, the removal's `info.had`: no line, no notice, and the merge plan gives Work to the Main
    Mac. What stays the claim it is: an account the removed Laptop didn't have, here; the rest in StillAClaimTests."""
    service = LinkService
    says = staticmethod(UnexplainedHoldingTests.says)

    @staticmethod
    def told(main, mac, since=0):
        """What the Main Mac says of `mac` as a claim: its history lines after the first `since`, its `claimed`
        notices, and that Mac's `claimed`."""
        events = main.engine.store.events(400)
        return ([event["message"] for event in events[:len(events) - since] if f"{mac.name} says it has" in (
            event["message"])], [one for one in main.engine.snapshot()["link"]["notice"] if one["kind"] == "claimed"],
            main.link.store.peer(mac.id)["info"].get("claimed") or {})

    def go_on(self, rig, main, laptop, times=3):
        for _ in range(times):
            self.settle(rig, main, laptop, rounds=2)
            rig.live(protocol.OWN_SETTLE / 4 + 30)

    def test_a_mac_linked_again_after_its_removal(self):
        """While a session there uses Work, the plan's step waits for it, and nothing is told; then Work goes to the
        Main Mac. Before, the Main Mac told a claim and advised removing the Laptop again."""
        for provider, kind in (("claude_cli", "terminal"), ("codex", "codex")):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                main.link.moves.remove(laptop.id)
                self.settle(rig, main, laptop, rounds=4)
                session = laptop.session(kind)
                since = len(main.engine.store.events(400))
                rig.live(3600, step=600)
                rig.link(main, laptop)
                self.go_on(rig, main, laptop)
                self.assertEqual(self.told(main, laptop, since), ([], [], {}))
                session.end()
                self.go_on(rig, main, laptop, 4)
                self.assertEqual((self.told(main, laptop, since), rig.where(work)["on"]), (([], [], {}), ["Main"]))
                rig.check()
                rig.nothing_lost()
                spare = main.add(provider, LAMBDA)              # one it didn't have, at a row that names nobody
                rig.lend(spare, laptop)
                rig.run()
                laptop.tick()
                epoch = self.link_of(main, spare, provider)["epoch"]
                main.link.moves.on_holdings(laptop.id, [dict(self.says(provider, spare.identity, epoch),
                                                             health="needs_signin")])
                main.link.moves.on_holdings(laptop.id, [self.says(provider, spare.identity, epoch + 5, "adopted")])
                self.assertEqual(list(self.told(main, laptop, since)[2]), [protocol.account_ref(provider,
                                                                                               spare.identity)])


class StillAClaimTests(EpochTestCase):
    """§0A A45 point 1, added 00:43: beside the Laptop, removed here with Work, Work stays a claim from a Mac linked
    before the removal, also one that calls itself Laptop now; in a `held` holding; and from a Mac linked after it under
    another name."""
    says = staticmethod(UnexplainedHoldingTests.says)
    three = UnexplainedHoldingTests.three

    def test_what_stays_a_claim(self):
        for provider in ("claude_cli", "codex"):
            for case in ("linked before, as Laptop", "held", "another name"):
                with self.subTest(provider=provider, case=case):
                    rig, main, laptop, hostile, work = self.three(provider)
                    rig.lend(work, laptop)
                    rig.run()
                    laptop.tick()
                    main.link.moves.remove(laptop.id)
                    self.assertEqual(self.link_of(main, work, provider)["holder"], None)
                    if case == "linked before, as Laptop":
                        main.link.store.note_peer(hostile.id, own_name="Laptop")
                    if case == "another name":
                        rig.live(60)
                        hostile = rig.mac("Desk")
                        rig.link(main, hostile)
                    epoch = self.link_of(main, work, provider)["epoch"]
                    main.link.moves.on_holdings(hostile.id, [self.says(provider, work.identity, epoch + 4,
                                                                       "held" if case == "held" else "adopted")])
                    self.assertIn(protocol.account_ref(provider, work.identity),
                                  main.link.store.peer(hostile.id)["info"].get("claimed") or {})


class ExpireTests(EpochTestCase):
    """T5 of §6.14: a put-away sign-in goes after 7 days only when somebody has a working one of the account that was
    renewed since (§0A A14); never by the clock alone (§0A A13), never on a refused look (§0A A29 point 1); after a claim
    at the earliest 7 days after its notice went (N64); after DECIDED_DAYS in any case."""

    own = OfferBackTests.own
    deck_says = staticmethod(OfferBackTests.deck_says)
    offers = staticmethod(OfferBackTests.offers)

    @staticmethod
    def kept(mac):
        """{move id: record} of what the Mac has put away."""
        moves = mac.link.moves
        return {name: moves._record("link-retired-" + name) for name in moves._ids("link-retired-")}

    @staticmethod
    def aged(mac, days, **more):
        """Each put-away record of the Mac says it was put away `days` ago (and what `more` says)."""
        moves = mac.link.moves
        for name in moves._ids("link-retired-"):
            one = moves._record("link-retired-" + name)
            moves.vault.put("link-retired-" + name, {**one, "at": one["at"] - days * 86400, **more})

    @staticmethod
    def deck_ends(mac, who, ends):
        """The account's access token ends then, as the Linked Mac's deck says."""
        ref, deck = protocol.account_ref(who.provider, who.identity), mac.link.deck
        mac.link.deck = {**deck, "accounts": [{**one, "credential": {**one["credential"], "expires_at": ends}} if (
            one.get("link") or {}).get("ref") == ref else one for one in deck["accounts"]]}

    @staticmethod
    def read_now(mac, who):
        """The Mac reads the account now, as it does every few minutes: its row says when its access token ends."""
        key = mac.account(who, who.provider)["id"]
        if who.provider == "codex":
            mac.engine.accounts.read(key, active_identity={})
        else:
            mac.engine.cli.read(key)

    def renewed(self, rig, main, work):
        """The Main Mac renews Work an hour on, reads it, and the Laptop's deck says so; no pass on the Laptop yet."""
        rig.live(3600)
        main.renew(work, work.provider)
        self.read_now(main, work)
        main.link.send_soon()
        rig.run()

    def test_it_goes_once_a_working_one_was_renewed_since(self):
        """T3 notes when Work's access token on the Main Mac ends. A week on, nothing renewed it: the clock alone deletes
        nothing. Renewed on the Main Mac, the put-away one goes."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, mine = self.own(provider)
                ((name, one),) = self.kept(laptop).items()
                self.assertEqual(one["seen"], main.account(work, provider)["expires_at"])
                rig.live(3600)
                self.read_now(main, work)
                self.settle(rig, main, laptop)
                seen = self.kept(laptop)[name]["seen"]
                self.assertIsNotNone(seen)
                self.aged(laptop, 8)
                laptop.tick()
                self.assertEqual(list(self.kept(laptop)), [name])      # the clock alone deletes nothing
                main.renew(work, provider)
                self.read_now(main, work)
                self.assertGreater(abs(main.account(work, provider)["expires_at"] - seen), 60)
                self.settle(rig, main, laptop)
                self.assertEqual(self.kept(laptop), {})
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()

    def test_not_before_7_days(self):
        rig, main, laptop, work, mine = self.own()
        self.renewed(rig, main, work)
        self.aged(laptop, 6)
        laptop.tick()
        self.assertEqual(len(self.kept(laptop)), 1)
        self.aged(laptop, 1)
        laptop.tick()
        self.assertEqual(self.kept(laptop), {})

    def test_never_on_a_deck_that_can_t_tell(self):
        """Renewed on the Main Mac, but the deck says the look was refused there, or that nobody has heard of the
        account's move for a while, or it is no longer the current one: nothing goes."""
        for said in ({"refused": True}, {"status": "unknown"}, {"status": "moving"}, None):
            with self.subTest(said=said):
                rig, main, laptop, work, mine = self.own()
                self.renewed(rig, main, work)
                self.aged(laptop, 8)
                deck, number = laptop.link.deck, laptop.link.deck_number
                if said is None:
                    laptop.link.deck_number = number - 1       # an older deck than the newest ctl names
                else:
                    self.deck_says(laptop, work, **said)
                laptop.tick()
                self.assertEqual(len(self.kept(laptop)), 1)
                laptop.link.deck, laptop.link.deck_number = deck, number
                laptop.tick()
                self.assertEqual(self.kept(laptop), {})

    def test_seen_is_filled_in_by_the_first_pass_that_can(self):
        """A put-away one without `seen` gets it from the first pass whose deck shows a working one; it goes only once
        that one was renewed after."""
        rig, main, laptop, work, mine = self.own()
        self.aged(laptop, 8, seen=None)
        self.deck_says(laptop, work, refused=True)
        laptop.tick()
        self.assertIsNone(next(iter(self.kept(laptop).values()))["seen"])
        self.settle(rig, main, laptop)
        self.assertEqual(next(iter(self.kept(laptop).values()))["seen"], main.account(work)["expires_at"])
        self.renewed(rig, main, work)
        laptop.tick()
        self.assertEqual(self.kept(laptop), {})
        rig.nothing_lost()

    def test_after_decided_days_it_goes_in_any_case(self):
        """By the wall clock (R2-5): in a link that began more than DECIDED_DAYS ago, the first pass that finds the
        record that old only notes it (`aged`); it goes at a pass 7 days after that one."""
        rig, main, laptop, work, mine = self.own()
        store = laptop.link.store
        store.set_meta(created=store.meta("created") - (protocol.DECIDED_DAYS + 1) * 86400)
        self.aged(laptop, protocol.DECIDED_DAYS - 1)
        self.deck_says(laptop, work, refused=True)
        laptop.tick()
        self.assertEqual(len(self.kept(laptop)), 1)
        self.aged(laptop, 1)
        laptop.tick()
        (one,) = self.kept(laptop).values()
        self.assertIsNotNone(one.get("aged"))
        for days, stays in ((6, True), (7, False)):
            self.aged(laptop, 0, aged=one["aged"] - days * 86400)
            laptop.tick()
            self.assertEqual(len(self.kept(laptop)), 1 if stays else 0)
        rig.nothing_lost()

    def test_by_age_only_what_was_put_away_after_the_link_began(self):
        """R2-5: a record whose time lies before the link began was written by a clock far behind, as on a Mac that
        started with its date reset; its age says nothing, so it stays however long ago it says it was put away."""
        rig, main, laptop, work, mine = self.own()
        self.aged(laptop, protocol.DECIDED_DAYS + 30)
        self.deck_says(laptop, work, refused=True)
        laptop.tick()
        (one,) = self.kept(laptop).values()
        self.assertIsNone(one.get("aged"))
        self.aged(laptop, 0, aged=laptop.engine.clock() - 30 * 86400)
        laptop.tick()
        self.assertEqual(len(self.kept(laptop)), 1)
        rig.nothing_lost()

    def test_a_claim_holds_it_until_7_days_after_its_notice_went(self):
        """On a Linked Mac by the deck's `link.claimed` (N64): while the notice stands, and for 7 days after."""
        rig, main, laptop, work, mine = self.own()
        self.renewed(rig, main, work)
        self.aged(laptop, 8)
        now = laptop.engine.clock()
        for gone, stays in ((None, True), (now - 6 * 86400, True), (now - 8 * 86400, False)):
            self.deck_says(laptop, work, claimed={"gone": gone})
            laptop.tick()
            self.assertEqual(len(self.kept(laptop)), int(stays), gone)

    def test_on_the_main_mac_by_the_reading_of_the_mac_that_has_it(self):
        """The Main Mac is put back from before a lend: the Laptop's holding is a claim, and the Main Mac's own sign-in
        is put away. `seen` comes from the Laptop's reading. Renewed there, it still waits while the notice `claimed`
        stands and for 7 days after it went (§6.11), while the Laptop is silent, and while its look is refused (§0A A29
        point 1); then it goes."""
        rig, main, laptop, work = self.two_macs()
        ref = protocol.account_ref("claude_cli", work.identity)
        main.use(work)
        saved = main.copy()
        main.use(HOME)
        home = next(line for line in rig.authority.sign_ins
                    if line.account == ("claude_cli", main.account(HOME)["identity"]))
        rig.may_lose(home)
        rig.lend(work, laptop)
        rig.run()
        laptop.tick()
        main.stop()
        main.put_back(saved, "whole")
        main.start()
        self.settle(rig, main, laptop)
        ((name, one),) = self.kept(main).items()
        reading = main.link.reading(self.link_of(main, work)["main_id"])
        self.assertEqual(one["seen"], reading["credential"]["expires_at"])
        lam = laptop.add("claude_cli", LAMBDA)
        laptop.use(lam)                         # Work stays the Laptop's, out of Claude Code: AccountDeck renews it
        rig.pass_time(3600)
        self.aged(main, 8)
        laptop.renew(work)
        self.read_now(laptop, work)
        self.settle(rig, laptop, main)
        self.assertEqual(list(self.kept(main)), [name])     # the notice `claimed` stands
        now = main.engine.clock()
        main.link.store.note_peer(laptop.id, claimed={ref: now - 6 * 86400})
        main.tick()
        self.assertEqual(list(self.kept(main)), [name])
        main.link.store.note_peer(laptop.id, claimed={ref: now - 8 * 86400})
        with mock.patch.object(main.link, "there", return_value=None):
            main.tick()
        self.assertEqual(list(self.kept(main)), [name])
        held = main.link.moves._held_there[laptop.id]
        said = held[("claude_cli", work.identity)]
        held[("claude_cli", work.identity)] = {**said, "health": "refused"}
        main.tick()
        self.assertEqual(list(self.kept(main)), [name])
        held[("claude_cli", work.identity)] = said
        main.tick()
        self.assertEqual(self.kept(main), {})
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        rig.nothing_lost(home)

    def test_one_that_a_delivery_carries_waits_for_its_answer(self):
        """T6 sends it while the deck says Work died on the Main Mac; then the deck shows a working one renewed since. It
        stays put away until the answer (`_goes_with`): the delivery may still be declined."""
        rig, main, laptop, work, mine = self.own()
        self.deck_says(laptop, work, holder=None, status="signin", dead=True)
        laptop.tick()
        (offer,) = self.offers(laptop)
        self.assertIsNone(offer["closed"])
        self.deck_says(laptop, work, holder=main.id, status="held", dead=False)
        self.deck_ends(laptop, work, main.account(work)["expires_at"] + 3600)
        self.aged(laptop, 8)
        laptop.tick()
        self.assertEqual(len(self.kept(laptop)), 1)
        rig.nothing_lost()

    def test_one_whose_switch_is_under_way_waits_for_it(self):
        """A switch away from a login typed by hand puts it away first, in `freezing`: until the switch is over its move
        is open, and nothing deletes the only copy of that login, however old it looks and whatever was renewed."""
        rig, main, laptop, work = self.lent()
        self.settle(rig, laptop, main)
        typed = main.type_login("claude_cli", WORK)
        main.tick()
        moves = main.link.moves
        ends = moves._working_end("claude_cli", work.identity)
        self.assertIsNotNone(ends)
        write = CLITransaction.write_login

        def meanwhile(tx, *args, **kwargs):
            self.aged(main, 8, seen=ends - 3600)        # renewed since, as far as T5 can tell
            moves._expire()
            return write(tx, *args, **kwargs)
        with mock.patch.object(CLITransaction, "write_login", meanwhile):
            main.use(HOME, "claude_cli")
        self.assertEqual(TypedAwayTests.put_away(rig, typed), ["Main"])

    def test_a_refused_look_at_its_own_counts_for_nobody(self):
        """§0A A29 point 1: this Mac's own Codex sign-in, whose look was refused, is no working one for T5."""
        rig, main, laptop, work = self.two_macs("codex")
        moves, name = main.link.moves, "f" * 32
        self.read_now(main, work)
        moves._put_away(name, "codex", work.identity, main.record(work, "codex"))
        self.aged(main, 8, seen=1.0)
        key = main.account(work, "codex")["id"]
        flags = main.account(work, "codex")["flags"]
        main.engine.store.update(key, flags={**flags, "refused": main.engine.clock()})
        moves._expire()
        self.assertEqual(list(self.kept(main)), [name])
        main.engine.store.update(key, flags=flags)
        moves._expire()
        self.assertEqual(self.kept(main), {})
        rig.nothing_lost()

    def test_a_deletion_cut_short(self):
        def make():
            rig, main, laptop, work, mine = self.own()
            self.renewed(rig, main, work)
            self.aged(laptop, 8)
            return rig

        def then(rig, last):
            laptop = rig["Laptop"]
            laptop.tick()
            self.assertEqual(self.kept(laptop), {})
            rig.nothing_lost()
        self.assertGreater(crash_everywhere(make, lambda rig: rig["Laptop"].tick(), then, on="Laptop"), 0)


class CopiedSeamTests(RigTestCase):
    """What the copied Mac asks of the moves (reports/P3-copied.md, asks 1, 2, 4 and 6), with the real Moves: a copy's
    pass runs once F1 and F2 are done, and it is `copied.tick` alone; a start that finds Use Them Here decided finishes
    it; a login that turns up there is judged on the move thread when Claude Code's mutex is held."""

    def copy(self, provider="claude_cli"):
        """A copy of the Laptop, which uses Work that the Main Mac lent it: (rig, Main, Laptop, Work, Air)."""
        rig = self.rig(moves=Moves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        work = main.add(provider, WORK)
        self.assertIn("move", rig.lend(work, laptop))
        rig.run()
        laptop.tick()
        self.assertTrue(laptop.engine.runner.wait(30))
        air = rig.mac("Air", copy_of=laptop.copy())
        return rig, main, laptop, work, air

    def test_a_copy_signs_claude_code_out_and_says_nothing_in_the_link(self):
        rig, main, laptop, work, air = self.copy()
        ledger = air.link.keyring.load_ledger()
        air.tick()
        self.assertTrue(air.link.moves.started)
        self.assertIsNone(air.live("claude_cli"))
        rig.live(120)
        self.assertEqual(air.link.keyring.load_ledger(), ledger)
        self.assertEqual([note for note in rig.notes if note.mac == "Air"], [])
        self.assertEqual(rig.where(work)["on"], ["Laptop"])
        rig.nothing_lost()

    def test_a_start_that_finds_use_them_here_decided_finishes_it(self):
        """C4's Keyring.forget writes the ledger item before the database: a start in between comes to
        `finish_leaving`, which ends it, and the pass of a Mac without a link runs from then on."""
        rig, main, laptop, work, air = self.copy()
        air.tick()
        moves = air.link.moves
        moves.store.set_meta(copied={**moves.store.meta("copied"), "decided": True})
        moves.started = False
        moves.finish_leaving()
        self.assertEqual((moves.store.role(), moves.started, moves.store.meta("copied")), ("standalone", True, None))

    def test_a_login_that_turns_up_is_judged_off_claude_code_s_mutex(self):
        rig, main, laptop, work, air = self.copy()
        air.tick()
        moves, judged = air.link.moves, []
        with mock.patch("accountdeck.link.copied.turned_up",
                        side_effect=lambda _moves, *args, **kwargs: judged.append(args) or True):
            self.assertTrue(moves.turned_up("codex", {"tokens": {}}))
            with moves.cli.mutex:
                self.assertIsNone(moves.turned_up("claude_cli", {"credentials": {}}, signed_in=True))
            self.assertTrue(air.engine.runner.wait(30))
            moves.queue.ask(lambda tell: tell(True), None)          # the job queued before it has run
        self.assertEqual(judged, [("codex", {"tokens": {}}), ("claude_cli", {"credentials": {}})])

    def test_use_them_here_runs_on_the_move_thread(self):
        """Ask 3 (§0A A32 point 4): Use Them Here is a job of the move queue, so it never runs beside F3 and F4."""
        rig, main, laptop, work, air = self.copy()
        air.tick()
        moves, ran = air.link.moves, []
        with mock.patch("accountdeck.link.copied.copy_use",
                        side_effect=lambda one: ran.append(one.queue.runs_on is not None)):
            moves.copy_use()
        self.assertEqual(ran, [True])

    def test_a_switch_waits_while_a_copy_signs_out(self):
        """Ask 7 (§6.11): until F3 or F4 has taken the copied login out of the app, a switch there is refused; then it
        goes. Nothing of it is put away as a login typed by hand: a copy writes nothing in the link it came with."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, air = self.copy()
                with mock.patch("accountdeck.link.copied.tick"):
                    air.tick()                  # F1 and F2 at the start, F3 and F4 not yet
                home = air.add(provider, HOME)
                report = air.confirm("switch", id=air.account(home, provider)["id"])
                app = "Claude Code" if provider == "claude_cli" else "Codex"
                self.assertEqual((report["outcome"], report["error"]["message"]),
                                 ("failed", f"AccountDeck is still signing {app} out. Try again in a minute."))
                self.assertNotEqual(air.live(provider), home.identity)
                air.tick()
                air.use(home, provider)
                rig.nothing_lost()
        self.assertFalse(air.link.moves.leaves_typed("claude_cli", air.account(work)))

    def test_an_add_on_a_copy_is_its_own(self):
        """Ask 10 (§6.11): Add on a copy for an account that came with it is this Mac's own sign-in, saved into its row,
        which loses the mark. The Laptop goes on with its own."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, air = self.copy(provider)
                air.tick()
                mine = air.sign_in(WORK, provider=provider)
                for _ in range(3):
                    air.tick()
                row = air.account(work, provider)
                self.assertEqual((row["owner"], row["flags"].get("copied")), ("v2", None))
                self.assertEqual((rig.where(mine)["on"], rig.where(work)["on"]), (["Air"], ["Laptop"]))
                rig.nothing_lost()

    def test_a_save_on_a_copy_knows_at_once(self):
        """Ask 10: a window's sign-in on a copy is judged before the save answers, as a switch asks Claude under the
        mutex: once it answers, the login is in its row, and the window may let its own copy go."""
        rig, main, laptop, work, air = self.copy()
        air.tick()
        mine, login = rig.authority.sign_in("claude_cli", WORK)
        rig.stored(login[0])
        key = air.engine.cli.save(profile(*login, air.clock()), source="enrollment")
        self.assertEqual((key, air.account(work)["owner"]), (air.account(work)["id"], "v2"))
        self.assertEqual((rig.where(mine)["on"], rig.where(work)["on"]), (["Air"], ["Laptop"]))
        rig.nothing_lost()


class ForgetTests(EpochTestCase):
    """Forget This Move (§6.9): the giver gives up on an answer that hasn't come for a day. The account asks for a sign-in
    here, the other Mac keeps what it may have, and the ledger item names nobody for it (§0A A8, A11, A16)."""

    own = OfferBackTests.own
    deck_says = staticmethod(OfferBackTests.deck_says)

    def unanswered(self, provider="claude_cli", *, taken=False):
        """(rig, Main, Laptop, Work, the lend): no note of the Laptop gets to the Main Mac for a day after Work was lent
        to it. With `taken` the Laptop took it first."""
        rig, main, laptop, work = self.two_macs(provider)
        if not taken:
            rig.partition(main, laptop)
        rig.lend(work, laptop)
        main.turn()
        laptop.turn()
        rig.partition(main, laptop)
        laptop.tick()
        rig.run()
        self.assertEqual((main.move_state(work), laptop.move_state(work)), ("sent", "took" if taken else None))
        (move,) = [one for one in main.tables().moves if one["state"] == "sent"]
        return rig, main, laptop, work, move

    @staticmethod
    def forget(mac, move):
        moves = mac.link.moves
        plan = moves.forget_plan(move["id"])
        moves.forget(move["id"])
        return plan

    def test_a_lend_nobody_took_asks_for_a_sign_in_here(self):
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, move = self.unanswered(provider)
                rig.pass_time(protocol.FORGET_AFTER - 60)
                with self.assertRaises(DeckError) as early:
                    main.link.moves.forget_plan(move["id"])
                self.assertEqual(early.exception.code, "invalid")
                rig.pass_time(60)
                plan = self.forget(main, move)
                self.assertEqual(plan, {"move": protocol.short_ref("mv", move["id"]), "account": main.account(work)["id"],
                                        "label": "work", "mac": "Laptop", "since": move["updated"]})
                link, ref = self.link_of(main, work, provider), protocol.account_ref(provider, work.identity)
                self.assertEqual((main.move_state(work), link["holder"], link["status"], link["epoch"]),
                                 ("forgotten", None, "signin", move["epoch"]))
                mark = main.link.keyring.load_ledger().out[ref]
                self.assertEqual((mark.to, mark.epoch), (None, move["epoch"]))
                moves = main.link.moves
                self.assertEqual((main.record(work), moves._ids("link-out-"), moves._ids("link-retired-")),
                                 (None, [], []))
                with self.assertRaises(DeckError) as again:
                    main.link.moves.forget(move["id"])
                self.assertEqual(again.exception.code, "not_found")
                rig.may_lose(work)
                rig.partition(main, laptop, on=False)
                rig.live(120)
                self.assertEqual((laptop.move_state(work), rig.where(work)["on"]), (None, []))
                again = main.sign_in(WORK, provider=provider)
                for _ in range(3):
                    main.tick()
                self.assertEqual(rig.where(again)["on"], ["Main"])
                self.assertNotIn(ref, main.link.keyring.load_ledger().out)
                rig.nothing_lost(work)

    def test_one_the_other_mac_took_is_shown_there_again(self):
        """§6.9's last line: the Laptop's fresh holdings name Work at the lend's epoch, and the Main Mac shows it there."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, move = self.unanswered(provider, taken=True)
                rig.pass_time(protocol.FORGET_AFTER)
                self.forget(main, move)
                self.assertEqual((self.link_of(main, work, provider)["holder"], rig.where(work)["on"]),
                                 (None, ["Laptop"]))
                with self.assertRaises(DeckError) as theirs:          # the Mac that took it has nothing to forget
                    laptop.link.moves.forget_plan(move["id"])
                self.assertEqual(theirs.exception.code, "not_found")
                rig.partition(main, laptop, on=False)
                rig.live(120)
                link = self.link_of(main, work, provider)
                self.assertEqual((link["holder"], link["status"], link["epoch"]), (laptop.id, "lent", move["epoch"]))
                self.assertEqual((main.move_state(work), rig.where(work)["on"]), ("forgotten", ["Laptop"]))
                rig.nothing_lost()

    def test_a_return_nobody_confirmed_asks_for_a_sign_in_there_too(self):
        """On a Linked Mac: the Laptop gave Work back and never heard whether the Main Mac took it. Once forgotten nobody
        holds it on either Mac, and the login that left the app doesn't go back into it later (`resume`). When the
        Main Mac reads the old note after all (`late`), it has Work, and nothing is lost."""
        for provider, late in (("claude_cli", False), ("codex", False), ("claude_cli", True), ("codex", True)):
            with self.subTest(provider=provider, late=late):
                rig, main, laptop, work = self.lent(provider)
                rig.partition(main, laptop)
                self.assertIn("move", rig.give_back(work))
                rig.run()
                (move,) = [one for one in laptop.tables().moves if one["state"] == "sent"]
                self.assertTrue(self.link_of(laptop, work, provider)["resume"])
                rig.pass_time(protocol.FORGET_AFTER)
                rig.may_lose(work)              # a note on its way is no copy: until it is read, nobody has Work
                self.forget(laptop, move)
                link = self.link_of(laptop, work, provider)
                self.assertEqual((link["holder"], link["status"], link["epoch"], link["resume"]),
                                 (None, "signin", move["epoch"], False))
                self.assertEqual((laptop.record(work), laptop.link.moves._ids("link-out-")), (None, []))
                if not late:
                    laptop.turn()               # its newer ctl, which no longer offers the move, goes first
                rig.partition(main, laptop, on=False)
                rig.live(120)
                self.assertEqual((self.link_of(main, work, provider)["holder"], rig.where(work)["on"]),
                                 (main.id, ["Main"]) if late else (None, []))
                link = self.link_of(laptop, work, provider)         # the Main Mac's `accounts` say it took the move
                self.assertEqual((link["holder"], link["status"]), (main.id, "held") if late else (None, "signin"))
                rig.nothing_lost(*[work] * (not late))

    def test_only_the_move_closes_once_something_newer_was_decided(self):
        """§0A A11: a row that is usable again, or at a higher epoch, keeps what it has; the `link-out` goes all the
        same."""
        for case in ("usable", "higher"):
            with self.subTest(case=case):
                rig, main, laptop, work, move = self.unanswered()
                rig.pass_time(protocol.FORGET_AFTER)
                key = main.account(work)["id"]
                if case == "usable":
                    newer, login = rig.authority.sign_in("claude_cli", WORK)
                    rig.stored(login[0])
                    record = profile(*login, main.clock())
                    main.engine.vault.put(key, {**record, "verified": record["fingerprint"]}, generation=False)
                    main.engine.store.update(key, owner="v2")
                else:
                    main.link.store.set_account("claude_cli", work.identity, holder=laptop.id, status="lent",
                                                epoch=move["epoch"] + 1)
                before = self.link_of(main, work)
                self.forget(main, move)
                self.assertEqual((main.move_state(work), main.link.moves._ids("link-out-")), ("forgotten", []))
                self.assertEqual({**self.link_of(main, work), "updated": None}, {**before, "updated": None})
                self.assertEqual(is_frozen(main.account(work)), case == "higher")
                if case == "usable":
                    self.assertEqual(rig.where(newer)["on"], ["Main"])
                rig.may_lose(work)
                rig.nothing_lost(work)

    def test_a_delivery_of_a_put_away_codex_sign_in_takes_it_along(self):
        """§0A A16: the Main Mac may have taken that very Codex sign-in. A Claude Code one stays put away: it may be the
        only one that works, and taking it has used up what was sent. A delivery changes no account here."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, mine = self.own(provider)
                moves = laptop.link.moves
                (name,) = moves._ids("link-retired-")
                rig.partition(main, laptop)
                self.deck_says(laptop, work, holder=None, status="conflict", dead=True)
                laptop.tick()
                (offer,) = [one for one in laptop.tables().moves if one["kind"] == "deliver"]
                self.assertEqual(offer["state"], "sent")
                before = self.link_of(laptop, mine, provider)
                rig.pass_time(protocol.FORGET_AFTER)
                plan = self.forget(laptop, offer)
                self.assertEqual((plan["account"], plan["label"], plan["mac"]),
                                 (laptop.account(mine, provider)["id"], "work", "Main"))
                self.assertEqual((laptop.move_state(mine), moves._ids("link-out-")), ("forgotten", []))
                self.assertEqual(moves._ids("link-retired-"), [] if provider == "codex" else [name])
                self.assertEqual({**(self.link_of(laptop, mine, provider) or {}), "updated": None},
                                 {**(before or {}), "updated": None})
                if provider == "codex":
                    rig.may_lose(mine)
                rig.nothing_lost(*[mine] * (provider == "codex"))

    def test_a_forget_cut_short_anywhere(self):
        """The crash column: the move is still `sent`, and the owner forgets it again; or it is `forgotten`, and the
        start deletes what is left of it."""
        def make():
            rig, *_rest, self.work, self.move = self.unanswered()
            rig.pass_time(protocol.FORGET_AFTER)
            rig.may_lose(self.work)             # nobody took it: the owner gives it up
            return rig

        def act(rig):
            rig["Main"].link.moves.forget(self.move["id"])

        def then(rig, last):
            main = rig["Main"]
            main.tick()                         # the first pass deletes what a crash left
            if main.move_state(self.work) == "sent":
                main.link.moves.forget(self.move["id"])
            link = self.link_of(main, self.work)
            self.assertEqual((main.move_state(self.work), link["holder"], link["status"], main.record(self.work),
                              main.link.moves._ids("link-out-")), ("forgotten", None, "signin", None, []))
            rig.nothing_lost(self.work)
        self.assertGreater(crash_everywhere(make, act, then, on="Main"), 3)


class CopiedInsideThePutBackTests(RestoreTestCase):
    """REVIEW-CODE-2 R2-1, its walk (`rt/test_source_c_windows.py`): §0A A31 point 5's case (c), a declined offer that a
    restore made again, with a copy of the Main Mac's folder made at a moment of the decline's put-back and put back
    later. The move's epoch goes beside the sign-in before it (Codex) or in the same write (Claude Code), so the second
    restore finds no record, or the record at that epoch, never one at the old epoch that it would drop as `old`."""

    # Where the copy is made: before or after the vault writes the record of the account, or for Codex its epoch file.
    WINDOWS = {"claude_cli": (("before", ""), ("after", "")),
               "codex": (("before", "link-epoch-"), ("before", ""), ("after", ""))}

    def walk(self, provider, when, record=""):
        """(rig, Main, Work, the lend): the Laptop declines a lend that a put-back offered again, a copy of the Main Mac
        is made at that moment of the put-back, and after more steps it is put back."""
        rig, main, laptop, work = self.two_macs(provider)
        other = main.add(provider, "other@example.test")
        spare = main.add("claude_cli" if provider == "codex" else "codex", "other@example.test")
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
        self.put_back(main, saved)                  # it offers the lend again
        copies = []
        main.at(**{when: f"vault:{record}{main.account(work)['id']}"}, do=lambda: copies.append(main.copy()))
        laptop.wake()
        rig.run()
        move = next(one for one in main.tables().moves if one["id"] == offered)
        link = main.link.store.account(provider, work.identity)
        self.assertEqual((move["state"], link["holder"], link["epoch"]), ("returned", main.id, move["epoch"]))
        rig.lend(spare, air)
        rig.run()
        self.put_back(main, copies[0])              # a loss fails here, in the rig's check
        rig.live(600)
        return rig, main, work, move

    def test_a_copy_from_any_moment_of_the_put_back_loses_nothing(self):
        """The sign-in ends on the Main Mac, with the move's epoch beside it. Before, a copy with the record back but at
        its old epoch lost it, and for Codex a copy from any moment did."""
        for provider, windows in self.WINDOWS.items():
            for when, record in windows:
                with self.subTest(provider=provider, when=when, record=record or "the sign-in"):
                    rig, main, work, move = self.walk(provider, when, record)
                    self.assertEqual((rig.where(work)["on"], rig.where(work)["lost"]), (["Main"], False))
                    self.assertEqual(main.link.moves.epoch_of(main.account(work)), move["epoch"])

    def test_and_the_account_is_the_main_mac_s(self):
        """Nothing asks for a sign-in afterwards, and the ledger item says the Main Mac holds Work at the move's epoch:
        the restore writes a folder's link row from the item where it names another holder at the item's epoch (R2-1's
        other half, `restore._link_rows`, `0864b94`)."""
        for provider in self.WINDOWS:
            with self.subTest(provider=provider):
                rig, main, work, move = self.walk(provider, "after")
                ref = protocol.account_ref(provider, work.identity)
                item = main.link.keyring.load_ledger()
                self.assertEqual((main.asks(), ref in item.held and item.held[ref].epoch, ref in item.out),
                                 (set(), move["epoch"], False))


class DeclinedAgainTests(TwoMacsTestCase):
    """What a "declined" leaves where a restore had a hand in the move (reports/P3-restore.md, asks 2 and 3; §6.11)."""

    def offered(self, provider):
        """(rig, Main, Laptop, Work, the lend): Work is lent to the Laptop, which hasn't read the offer yet, and will
        decline it as one that isn't linked any more."""
        rig, main, laptop, work = self.two_macs(provider)
        rig.partition(main, laptop)
        rig.lend(work, laptop)
        rig.run()
        (move,) = [one for one in main.tables().moves if one["state"] == "sent"]
        laptop.link.store.set_meta(status="unlinking")
        return rig, main, laptop, work, move

    def test_one_whose_link_row_names_the_receiver_is_held_here_at_its_epoch(self):
        """Ask 3: a restore wrote the link row from the item, naming the Laptop at the move's epoch. The decline makes
        the account the Main Mac's at that epoch, beside the sign-in first, and nothing is lost."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, move = self.offered(provider)
                main.link.store.set_account(provider, work.identity, holder=laptop.id, status="lent",
                                            epoch=move["epoch"])
                rig.partition(main, laptop, on=False)
                rig.run()
                link = main.link.store.account(provider, work.identity)
                self.assertEqual((main.move_state(work), link["holder"], link["status"], link["epoch"]),
                                 ("returned", main.id, "held", move["epoch"]))
                self.assertEqual(main.link.moves.epoch_of(main.account(work)), move["epoch"])
                main.tick()
                rig.run()
                self.assertEqual(main.link.store.account(provider, work.identity)["holder"], main.id)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()

    def test_one_that_a_restore_rebuilt_is_put_away(self):
        """Ask 2: a `link-out` that a restore wrote from the row's record doesn't go back into the row: it is put away
        and the account is nobody's. T7 brings a Claude Code one back; a Codex one has the mark and stays away."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, move = self.offered(provider)
                moves = main.link.moves
                out = moves._record("link-out-" + move["id"])
                moves.vault.put("link-out-" + move["id"], {**out, "rebuilt": True})
                rig.partition(main, laptop, on=False)
                rig.run()
                link, kept = main.link.store.account(provider, work.identity), moves._record("link-retired-" + move["id"])
                self.assertEqual((main.move_state(work), link["holder"], link["status"]), ("returned", None, "signin"))
                self.assertEqual((kept["copied"], is_frozen(main.account(work)), main.record(work)),
                                 (True if provider == "codex" else None, True, None))
                self.assertEqual(moves._ids("link-out-"), [])
                main.tick()
                rig.run()
                if provider == "codex":
                    self.assertEqual((rig.where(work)["on"], len(rig.where(work)["put away"])), ([], 1))
                    rig.nothing_lost(work)
                else:
                    self.assertEqual((rig.where(work)["on"], moves._ids("link-retired-")), (["Main"], []))
                    rig.nothing_lost()


class LyingGoodbyeTests(EpochTestCase):
    """§0A A41 point 1 (REVIEW-END-SECURITY E1, its walks walk_c3.py and walk_rules.py): a goodbye may claim one account
    of each app, not all of them. A Mac in the wrong hands says as it leaves that it keeps accounts it never borrowed."""

    says = staticmethod(UnexplainedHoldingTests.says)

    def four(self):
        """Main has Claude Code Home (live) and Work, Codex Home (live) and Work; the Laptop is linked and holds none."""
        rig = self.rig(moves=Moves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        signs = {(provider, who): main.add(provider, email, live=who == "home")
                 for provider in ("claude_cli", "codex") for who, email in (("home", HOME), ("work", WORK))}
        rig.link(main, laptop)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        return rig, main, laptop, signs

    def goodbye(self, rig, main, laptop, names, epoch):
        """The Laptop's last word names `names` (provider, sign-in) `kept` at `epoch`; then the Main Mac's passes."""
        holdings = [self.says(provider, one.identity, epoch, status="kept") for provider, one in names]
        with mock.patch.object(laptop.link.moves, "holdings", return_value=holdings):
            GoodbyeTests.says_goodbye(laptop)
            rig.run()
            self.settle(rig, main)

    @staticmethod
    def lines(main):
        return [event["message"] for event in main.engine.store.events(20) if event["message"].startswith("Laptop")]

    def test_a_goodbye_that_names_every_account_changes_nothing(self):
        """Two or more of one app that no give explains: none of that app's is believed. Each is passed over, and one
        line for each app says so."""
        rig, main, laptop, signs = self.four()
        laptop_id = laptop.id
        self.goodbye(rig, main, laptop, [(provider, one) for (provider, _who), one in signs.items()], 9)
        self.assertEqual({key: rig.where(one)["on"] for key, one in signs.items()}, dict.fromkeys(signs, ["Main"]))
        self.assertEqual((main.link.moves._ids("link-retired-"), main.link.store.peer(laptop_id)["info"].get("claimed")),
                         ([], None))
        self.assertEqual(sorted(self.lines(main)), [
            f"Laptop said as it left that it has home and work ({app}). This Mac has no record of lending them, so "
            "nothing was put away." for app in ("Claude Code", "Codex")])
        self.assertEqual(sorted(main.asks()), [])
        rig.nothing_lost()

    def test_one_of_each_app_is_believed_and_told(self):
        """The only one of its app in the note is a claim, as A36 has it: this Mac's own is put away and the claim is
        told. What a thief can do: one Sign In Again for each app."""
        rig, main, laptop, signs = self.four()
        homes = [signs[provider, "home"] for provider in ("claude_cli", "codex")]
        self.goodbye(rig, main, laptop, list(zip(("claude_cli", "codex"), homes)), 9)
        self.assertEqual([[place.partition(":")[0] for place in rig.where(one)["put away"]] for one in homes],
                         [["Main"], ["Main"]])
        self.assertEqual([rig.where(signs[provider, "work"])["on"] for provider in ("claude_cli", "codex")],
                         [["Main"], ["Main"]])
        self.assertEqual(self.lines(main).count("Laptop says it has home. This Mac put its own sign-in for it away."), 2)
        rig.nothing_lost(*homes)

    def test_claims_then_a_goodbye_end_as_remove_this_mac_would(self):
        """The attack in two steps: fresh claims of all four in an ordinary ctl, believed (§0A A38), then at once a
        goodbye that names them `kept`. Not believed, so the claims end as M2 ends them: Claude Code's come back by T7,
        Codex's ask for a sign-in."""
        rig, main, laptop, signs = self.four()
        main.link.moves.on_holdings(laptop.id, [self.says(provider, one.identity, 6)
                                                for (provider, _who), one in signs.items()])
        main.tick()
        rig.run()
        self.goodbye(rig, main, laptop, [(provider, one) for (provider, _who), one in signs.items()], 6)
        rig.live(600)
        self.settle(rig, main)
        codex_ones = [signs["codex", who] for who in ("home", "work")]
        self.assertEqual([rig.where(signs["claude_cli", who])["on"] for who in ("home", "work")], [["Main"], ["Main"]])
        self.assertEqual(sorted(main.asks()), sorted(("codex", one.identity) for one in codex_ones))
        self.assertEqual({self.link_of(main, one, provider)["status"] for (provider, _who), one in signs.items()},
                         {"held", "signin"})
        rig.nothing_lost(*codex_ones)

    def test_an_honest_goodbye_after_the_main_mac_was_put_back_whole(self):
        """The honest cases the rule must keep safe, both apps: the Main Mac was put back whole from before a lend, so
        no give explains the Laptop's `kept`; its goodbye is the first word the Main Mac reads (H2), or a fresh ctl
        comes first (H1). The only one of its app: believed, and the Laptop keeps Work."""
        for provider in ("claude_cli", "codex"):
            for first in ("goodbye", "ctl"):
                with self.subTest(provider=provider, first=first):
                    rig, main, laptop, work = self.two_macs(provider)
                    saved = main.copy()
                    rig.lend(work, laptop)
                    rig.run()
                    laptop.tick()
                    main.stop()
                    main.put_back(saved, "whole")
                    if first == "ctl":
                        main.start()
                        self.settle(rig, main, laptop)
                        GoodbyeTests.says_goodbye(laptop)
                        self.settle(rig, main, laptop)
                    else:
                        GoodbyeTests.says_goodbye(laptop)
                        main.start()
                        rig.run()
                        self.settle(rig, main)
                    rig.live(2 * 3600, step=1800)
                    rig.check()
                    self.assertEqual(rig.where(work)["on"], ["Laptop"])


class GoodbyeTests(EpochTestCase):
    """§6.8, the Main Mac after a Linked Mac's last word: it keeps that note's `holdings` and `answers` as
    `info.goodbye`, and then, on the move thread, takes the answers, finishes or declines each take from that Mac, closes
    each lend still `sent` to it by what the note says, makes each account it keeps `kept` and each other one it held
    nobody's, and last marks it removed and deletes its relay member. The Laptop's U1 and U5 are set by hand here."""

    unanswered = ForgetTests.unanswered

    @staticmethod
    def says_goodbye(laptop):
        """The Laptop's U1 and U5: it declines every lend from now on, and each ctl it sends is its last word."""
        laptop.link.store.set_meta(status="unlinking")
        laptop.link.unlinked = True
        laptop.link.send_soon()

    def assertGone(self, main, laptop):
        peer = main.link.store.peer(laptop.id)
        self.assertIsNotNone(peer["removed"])
        self.assertNotIn("goodbye", peer["info"])
        self.assertIn("gone", peer["info"])             # the memory carrier deletes a member at once

    def test_what_it_borrowed_and_keeps_is_kept_there(self):
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                epoch = self.link_of(main, work, provider)["epoch"]
                self.says_goodbye(laptop)
                self.assertEqual([(one["status"], one["epoch"]) for one in laptop.link.moves.holdings()],
                                 [("kept", epoch)])
                rig.run()
                link = self.link_of(main, work, provider)
                self.assertEqual((link["holder"], link["status"], link["epoch"]), (laptop.id, "kept", epoch))
                self.assertGone(main, laptop)
                main.tick()
                rig.run()
                self.assertEqual((rig.where(work)["on"], main.link.store.peers()), (["Laptop"], []))
                rig.nothing_lost()

    def test_a_lend_still_sent_is_took_only_where_the_note_names_its_epoch(self):
        """Step 3: the Laptop took it, and its answer never got to the Main Mac before its last word, which names Work
        `kept` at the lend's epoch: `took`. It never read the offer, and now it never will: `declined`, `not_linked`,
        and the sign-in is back."""
        for provider, taken in (("claude_cli", True), ("codex", True), ("claude_cli", False), ("codex", False)):
            with self.subTest(provider=provider, taken=taken):
                rig, main, laptop, work, move = self.unanswered(provider, taken=taken)
                self.says_goodbye(laptop)
                laptop.turn()
                laptop.stop()                   # it has left: nothing more of the link runs there
                rig.partition(main, laptop, on=False)
                rig.run()
                link = self.link_of(main, work, provider)
                if taken:
                    self.assertEqual((main.move_state(work), link["holder"], link["status"], link["epoch"]),
                                     ("took", laptop.id, "kept", move["epoch"]))
                    self.assertEqual(rig.where(work)["on"], ["Laptop"])
                else:
                    moved = main.link.store.move(move["id"])
                    self.assertEqual((moved["state"], moved["reason"], link["holder"], link["status"]),
                                     ("returned", "not_linked", main.id, "held"))
                    self.assertEqual((rig.where(work)["on"], laptop.move_state(work)), (["Main"], None))
                self.assertEqual(main.link.moves._ids("link-out-"), [])
                self.assertGone(main, laptop)
                rig.nothing_lost()

    def test_its_answers_come_first(self):
        """Step 1: the Laptop declined the lend for a reason of its own (an epoch it knows to be higher), and that answer
        reached the Main Mac only with its last word: the lend closes for that reason, not as `not_linked`."""
        rig, main, laptop, work = self.two_macs()
        laptop.link.store.set_account("claude_cli", work.identity, holder=None, status="retired", epoch=10 ** 6)
        rig.lend(work, laptop)
        main.turn()
        laptop.turn()
        self.assertEqual(laptop.move_state(work), "declined")
        rig.partition(main, laptop)
        self.says_goodbye(laptop)
        laptop.turn()
        laptop.stop()
        rig.partition(main, laptop, on=False)
        rig.run()
        (move,) = [one for one in main.tables().moves if one["kind"] == "lend"]
        self.assertEqual((move["state"], move["reason"], rig.where(work)["on"]), ("returned", "stale_epoch", ["Main"]))
        self.assertGone(main, laptop)
        rig.nothing_lost()

    def test_a_lend_named_at_another_epoch_comes_back(self):
        """Step 3: the note names Work `kept`, but not at the epoch of the lend still `sent`, so the Laptop has it from
        an earlier lend that was forgotten here (§0A A14), and this one counts as declined. (The goodbye is the one the
        service would have kept.)"""
        rig, main, laptop, work, move = self.unanswered()
        laptop.stop()
        holding = {"provider": "claude_cli", "identity": work.identity, "main_id": main.account(work)["id"], "epoch": 0,
                   "status": "kept", "keep": False, "idle_s": 0.0, "login_ends_at": None, "health": "ok"}
        main.link.store.note_peer(laptop.id, goodbye={"answers": [], "holdings": [holding]})
        main.link.moves.left(laptop.id, [holding], [])
        moved = main.link.store.move(move["id"])
        self.assertEqual((moved["state"], moved["reason"], rig.where(work)["on"]), ("returned", "not_linked", ["Main"]))
        self.assertEqual(self.link_of(main, work)["holder"], main.id)
        self.assertGone(main, laptop)
        rig.nothing_lost()

    def test_a_step_that_can_t_be_done_now_is_done_at_the_next_pass(self):
        """The lend can't be closed while the note is read (a lock, say): the Laptop stays a Mac of the link, with its
        `info.goodbye`, until the next pass has closed it. Marked removed first, the lend would stay `sent` for ever."""
        rig, main, laptop, work, move = self.unanswered()
        self.says_goodbye(laptop)
        laptop.turn()
        laptop.stop()
        rig.partition(main, laptop, on=False)
        def _close(*_args):
            raise OSError("held up")
        with mock.patch.object(main.link.moves, "_close", _close):
            rig.run()
        peer = main.link.store.peer(laptop.id)
        self.assertEqual((peer["removed"], "goodbye" in peer["info"], main.move_state(work)), (None, True, "sent"))
        main.tick()
        self.assertEqual(main.move_state(work), "returned")
        self.assertGone(main, laptop)
        self.assertEqual(rig.where(work)["on"], ["Main"])
        rig.nothing_lost()

    def test_one_it_held_and_no_longer_names_asks_for_a_sign_in(self):
        """Step 4: Work was lent to the Laptop, which has lost it since (removed there): its last word doesn't name it, so
        nobody has it."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                rig.may_lose(work)
                laptop.engine.store.remove(laptop.account(work)["id"])
                self.says_goodbye(laptop)
                rig.run()
                link = self.link_of(main, work, provider)
                self.assertEqual((link["holder"], link["status"]), (None, "signin"))
                self.assertGone(main, laptop)

    def test_its_own_accounts_go_with_it(self):
        """Its own sign-in (`adopted`) isn't in its last word: the row that only showed it on the Main Mac goes, and the
        Laptop keeps its account."""
        rig, main, laptop, work = self.two_macs()
        lam = ShownTests.own(self, rig, main, laptop)
        self.assertEqual(self.link_of(main, lam)["status"], "adopted")
        self.says_goodbye(laptop)
        self.assertEqual(laptop.link.moves.holdings(), [])
        rig.run()
        self.assertIsNone(self.link_of(main, lam))
        self.assertEqual([one for one in main.engine.store.accounts() if one["identity"] == lam.identity], [])
        self.assertEqual((rig.where(lam)["on"], rig.where(work)["on"]), (["Laptop"], ["Main"]))
        rig.nothing_lost()

    def test_a_take_from_it_is_finished(self):
        """Step 2: the Laptop's return of Work is on the Main Mac with its sign-in, which couldn't be put in its place
        yet, and the Laptop has given up on it (Unlink Anyway). No note will ever withdraw it: the Main Mac finishes it."""
        rig, main, laptop, work = self.lent()
        self.assertIn("move", rig.give_back(work))
        laptop.turn()
        with mock.patch.object(main.link.moves, "_place", side_effect=OSError("held up")):
            main.turn()
        (take,) = [one for one in main.tables().moves if one["state"] == "taking"]
        self.assertTrue(main.link.moves.vault.path("link-in-" + take["id"]).exists())
        laptop.link.moves._forget(laptop.link.store.move(take["id"]))
        self.says_goodbye(laptop)
        rig.run()
        self.assertEqual((main.link.store.move(take["id"])["state"], rig.where(work)["on"]), ("took", ["Main"]))
        self.assertGone(main, laptop)
        rig.check()                     # the Laptop asks for Work until its own Unlink ends there (U6)

    def test_a_sign_in_of_its_own_here_goes_by_the_epoch(self):
        """Step 4: the Main Mac has a usable sign-in of Work of its own, at a lower epoch than the lend's (a folder put
        back whole from before it; here a sign-in of its own, so that the rig's check allows it). The note names Work
        above that row's epoch, so the Laptop keeps it. A Codex one here is put away first, as it can be the very same
        one; a Claude Code one stays with its row, as a real lend has used it up (Seal)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                key, epoch = main.account(work)["id"], self.link_of(main, work, provider)["epoch"]
                mine, login = rig.authority.sign_in(provider, WORK)
                if provider == "codex":
                    record = login
                    rig.stored(login)
                else:
                    record = profile(*login, main.clock())
                    record["verified"] = record["fingerprint"]
                    rig.stored(login[0])
                main.engine.vault.put(key, record, generation=False)
                main.engine.store.update(key, owner="v2")
                main.link.store.drop_account(provider, work.identity)
                main.link.store.set_account(provider, work.identity, main_id=key, holder=main.id, status="held",
                                            epoch=epoch - 1)
                self.says_goodbye(laptop)
                rig.run()
                link = self.link_of(main, work, provider)
                self.assertEqual((link["holder"], link["status"], link["epoch"]), (laptop.id, "kept", epoch))
                self.assertEqual(is_frozen(main.account(work)), provider == "codex")
                self.assertEqual((rig.where(work)["on"], rig.where(mine)["on"]),
                                 (["Laptop"], [] if provider == "codex" else ["Main"]))
                self.assertEqual(len(rig.where(mine)["put away"]), provider == "codex")
                rig.nothing_lost()

    @staticmethod
    def last_word(main, laptop, *kept):
        """The Laptop's last word as the service keeps it (`info.goodbye`), naming `kept` what it likes."""
        main.link.store.note_peer(laptop.id, goodbye={"holdings": list(kept), "answers": []})
        main.link.moves.left(laptop.id, [], [])

    def test_a_kept_that_no_give_explains(self):
        """§0A A34 point 3 for a goodbye: a Laptop in the wrong hands names in its last word what it likes. Above the
        row's epoch, the Main Mac's own usable sign-in (Codex or Claude Code) is a claim: put away and kept, told, and
        the notice stays with the removed Mac. A frozen row that another Mac holds below the named epoch stays that
        Mac's, and the claim is told all the same, with nothing put away for it (§0A A38)."""
        says = UnexplainedHoldingTests.says
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider, row="usable"):
                rig, main, laptop, work = self.two_macs(provider)
                ref = protocol.account_ref(provider, work.identity)
                self.last_word(main, laptop, says(provider, work.identity, 5, status="kept"))
                link = self.link_of(main, work, provider)
                self.assertEqual((link["holder"], link["status"], link["epoch"]), (laptop.id, "kept", 5))
                self.assertGone(main, laptop)
                self.assertEqual(main.link.store.peer(laptop.id)["info"]["claimed"], {ref: None})
                self.assertEqual(main.engine.store.events(1)[0]["message"], f"Laptop says it has "
                                 f"{main.account(work)['label']}. This Mac put its own sign-in for it away.")
                self.assertEqual(main.link.moves._claimed_until(provider, work.identity), float("inf"))
                self.assertEqual((rig.where(work)["on"], [place.partition(":")[0] for place in rig.where(work)[
                    "put away"]]), ([], ["Main"]))
            with self.subTest(provider=provider, row="another Mac's"):
                rig, main, laptop, work = self.two_macs(provider)
                air = rig.mac("Air")
                rig.link(main, air)
                for mac in (main, air):
                    mac.tick()
                rig.run()
                rig.lend(work, air)
                rig.run()
                air.tick()
                link = self.link_of(main, work, provider)
                self.last_word(main, laptop, says(provider, work.identity, link["epoch"] + 1, status="kept"))
                after = self.link_of(main, work, provider)
                self.assertEqual((after["holder"], after["status"], after["epoch"]), (air.id, "lent", link["epoch"]))
                self.assertGone(main, laptop)
                ref = protocol.account_ref(provider, work.identity)
                self.assertEqual((main.link.store.peer(laptop.id)["info"]["claimed"], main.link.moves.back_from(
                    laptop.id)), ({ref: None}, []))
                self.assertEqual(rig.where(work)["on"], ["Air"])
                rig.nothing_lost()

    def test_a_main_mac_put_back_whole_ends_in_the_claim(self):
        """A14's honest case: the Main Mac's folder and keychain are put back from before the lend, so nothing there
        explains the Laptop's `kept` in its last word. It is a claim, told, not silence; the Laptop keeps Work."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                ref = protocol.account_ref(provider, work.identity)
                saved = main.copy()
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                epoch = self.link_of(laptop, work, provider)["epoch"]
                main.stop()
                main.put_back(saved, "whole")
                self.says_goodbye(laptop)
                main.start()
                rig.run()
                link = self.link_of(main, work, provider)
                self.assertEqual((link["holder"], link["status"], link["epoch"]), (laptop.id, "kept", epoch))
                self.assertEqual(main.link.store.peer(laptop.id)["info"]["claimed"], {ref: None})
                self.assertEqual(rig.where(work)["on"], ["Laptop"])
                rig.nothing_lost()

    def test_a_goodbye_cut_short_anywhere(self):
        """A crash anywhere in the five steps: what the note said is in `info.goodbye`, and a pass does the rest."""
        def make():
            rig, main, laptop, work, move = self.unanswered(taken=True)
            self.says_goodbye(laptop)
            laptop.turn()
            laptop.stop()
            rig.partition(main, laptop, on=False)
            self.work, self.move = work, move
            return rig

        def then(rig, _last):
            main, laptop = rig["Main"], rig["Laptop"]
            main.tick()
            rig.run()
            link = self.link_of(main, self.work)
            self.assertEqual((main.link.store.move(self.move["id"])["state"], link["holder"], link["status"]),
                             ("took", laptop.id, "kept"))
            self.assertGone(main, laptop)
            rig.nothing_lost()
        self.assertGreater(crash_everywhere(make, lambda rig: rig["Main"].turn(), then, on="Main"), 3)


class LinkedAgainTests(EpochTestCase):
    """P8-14 (reports/P8-scenarios.md): after Stop Linking, the same two Macs linked again. With the real LinkService,
    whose tick runs the merge plan."""
    service = LinkService

    def test_a_row_the_end_leaves_without_a_record_asks_and_the_plan_gives_what_works(self):
        """The Laptop borrowed Work and unlinked while a session used it, so it keeps Work, and the Main Mac's row
        says `kept`; then Stop Linking. X3 makes that row `v2` without a record, and now its own state asks for a
        sign-in, as no link row is left to say it. Before, it said what it said before the lend and asked nothing, and
        once the two Macs were linked again the Laptop's plan said that the Main Mac had Work and put the Laptop's only
        working sign-in of it away. Now the plan says that Work goes to the Main Mac: it stays in use on the Laptop
        while the session lasts, and goes once it has ended."""
        for provider, kind in (("claude_cli", "terminal"), ("codex", "codex")):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                session = laptop.session(kind)
                UnlinkTests.unlink(rig, laptop)
                self.assertEqual((main.link.store.peers(), self.link_of(main, work, provider)["status"]), ([], "kept"))
                main.link.moves.stop()
                StopTests.assertStopped(self, main)
                row = main.account(work, provider)
                self.assertEqual((row["owner"], row["credential_state"], (provider, work.identity) in main.asks()),
                                 ("v2", "reauth_required", True))
                rig.link(main, laptop)
                for _ in range(3):
                    self.settle(rig, main, laptop)
                (row,) = laptop.engine.snapshot()["link"]["merge"]["rows"]
                self.assertEqual((rig.where(work)["on"], rig.where(work)["put away"], row["text"]), (
                    ["Laptop"], [], f"Only this Mac has a working sign-in for {row['label']}. It goes to Main when that session ends."))
                session.end()
                rig.live(protocol.OWN_SETTLE + 60)
                self.settle(rig, main, laptop)
                self.assertEqual((rig.where(work)["on"], rig.where(work)["put away"]), (["Main"], []))
                rig.nothing_lost()


class UnlinkTests(EpochTestCase):
    """§6.8 U1 to U6, on the Linked Mac: Unlink gives back what no session uses, keeps the rest as this Mac's own, waits
    for every move, brings back what lay put away where nothing works, says its last word and leaves the link."""

    own = OfferBackTests.own
    unanswered = ForgetTests.unanswered

    @staticmethod
    def unlink(rig, laptop, *, rounds=3, **options):
        """Unlink on the Laptop, and a pass on each Mac after each round of notes."""
        laptop.link.moves.unlink(**options)
        for _ in range(rounds):
            for mac in rig.macs:
                mac.tick()
            rig.run()

    def assertLeft(self, main, laptop, laptop_id, why="unlinked"):
        """The Laptop has no link any more, says why, has no one-time key left and no row of an account it doesn't have;
        the Main Mac took its last word and marked it removed."""
        store = laptop.link.store
        self.assertEqual((store.role(), store.meta("left")["why"]), ("standalone", why))
        self.assertEqual(laptop.link.moves._ids("link-otk-"), [])
        self.assertEqual([row["email"] for row in laptop.engine.store.accounts() if is_frozen(row)], [])
        if why == "unlinked":
            self.assertIsNotNone(main.link.store.peer(laptop_id)["removed"])

    def test_what_no_session_uses_goes_back(self):
        """U2: Work goes back to the Main Mac; the rows the link froze on the Laptop go with the link (U6)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                laptop_id = laptop.id
                self.unlink(rig, laptop)
                self.assertEqual((rig.where(work)["on"], laptop.engine.store.accounts()), (["Main"], []))
                self.assertEqual([(move["kind"], move["state"]) for move in main.tables().moves],
                                 [("lend", "took"), ("return", "took")])
                self.assertLeft(main, laptop, laptop_id)
                self.assertEqual(self.link_of(main, work, provider)["holder"], main.id)
                rig.nothing_lost()

    def test_what_a_session_uses_stays_there(self):
        """U2: a session on the Laptop may use Work's login, so Work stays there as that Mac's own; the Main Mac's last
        look says `kept`."""
        for provider, kind in (("claude_cli", "terminal"), ("codex", "codex")):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                laptop_id, epoch = laptop.id, self.link_of(main, work, provider)["epoch"]
                laptop.session(kind)
                self.unlink(rig, laptop)
                self.assertEqual((rig.where(work)["on"], laptop.live(provider)), (["Laptop"], work.identity))
                row = laptop.engine.store.find(provider, work.identity)
                self.assertEqual((row["owner"], is_frozen(row)), ("v2", False))
                link = self.link_of(main, work, provider)
                self.assertEqual((link["holder"], link["status"], link["epoch"]), (laptop_id, "kept", epoch))
                self.assertLeft(main, laptop, laptop_id)
                rig.nothing_lost()

    def test_a_lend_that_comes_meanwhile_is_declined(self):
        """U1: from the first step on, a lend is declined `not_linked`, and its sign-in is back on the Main Mac."""
        rig, main, laptop, work = self.two_macs()
        laptop_id = laptop.id
        rig.lend(work, laptop)
        main.turn()
        laptop.link.moves.unlink()
        rig.run()
        (move,) = main.tables().moves
        self.assertEqual((move["state"], move["reason"], rig.where(work)["on"]), ("returned", "not_linked", ["Main"]))
        self.unlink(rig, laptop)
        self.assertLeft(main, laptop, laptop_id)
        rig.nothing_lost()

    def test_a_mac_the_main_mac_removed_keeps_what_it_holds(self):
        """§6.9: `removed` in a fresh note. U2 gives nothing back, and `left` says why."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                laptop_id = laptop.id
                laptop.link.moves.was_removed()
                self.unlink(rig, laptop)
                self.assertEqual((rig.where(work)["on"], laptop.live(provider)), (["Laptop"], work.identity))
                self.assertLeft(main, laptop, laptop_id, why="removed")
                self.assertEqual(laptop.link.store.meta("left")["main"], "Main")
                rig.nothing_lost()

    def test_unlink_anyway_forgets_a_give_nobody_answered(self):
        """U3: the Main Mac is off, and the Laptop's return of Work waits for its answer. Unlink waits for it, after
        UNLINK_WAIT too, until the owner chooses Unlink Anyway: the return is forgotten as Forget This Move forgets one,
        with what it carried. The Main Mac, once on, reads only the last word: Work, which the Laptop held and doesn't
        keep, asks for a sign-in there."""
        rig, main, laptop, work = self.lent()
        laptop_id = laptop.id
        main.stop()
        self.assertIn("move", rig.give_back(work))
        self.unlink(rig, laptop)
        rig.live(protocol.UNLINK_WAIT + 60)
        self.assertEqual((laptop.link.store.role(), laptop.link.store.meta("status")), ("linked", "unlinking"))
        rig.may_lose(work)
        self.unlink(rig, laptop, anyway=True)
        self.assertEqual([(move["kind"], move["state"]) for move in laptop.tables().moves],
                         [("lend", "took"), ("return", "forgotten")])
        self.assertEqual(laptop.link.store.role(), "standalone")
        main.start()
        rig.run()
        main.tick()
        rig.run()
        self.assertIsNotNone(main.link.store.peer(laptop_id)["removed"])
        self.assertIn(work.account, main.asks())
        rig.nothing_lost(work)

    def test_a_put_away_sign_in_comes_back_where_none_works(self):
        """U4: the Laptop's own sign-in of Work lay put away, as the Main Mac had one that works. With the link it goes
        back into its row: both Macs have a login of Work that works, each its own."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, mine = self.own(provider)
                laptop_id = laptop.id
                self.assertEqual((len(laptop.link.moves._ids("link-retired-")), laptop.link.moves.coming_back()), (1, 1))
                self.unlink(rig, laptop)
                self.assertEqual((rig.where(work)["on"], rig.where(mine)["on"]), (["Main"], ["Laptop"]))
                self.assertEqual(laptop.link.moves._ids("link-retired-"), [])
                row = laptop.engine.store.find(provider, mine.identity)
                self.assertEqual((row["owner"], is_frozen(row)), ("v2", False))
                self.assertLeft(main, laptop, laptop_id)
                rig.nothing_lost()

    def test_a_sign_in_made_meanwhile_stays_here(self):
        """U2: a sign-in made on the Laptop once Unlink began isn't sent to the Main Mac: it is the Laptop's own, and
        its delivery `aborted` (§0A A10)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, _work = self.two_macs(provider)
                laptop_id = laptop.id
                rig.partition(main, laptop)
                laptop.link.moves.unlink()
                lam = laptop.sign_in(LAMBDA, provider=provider)
                laptop.tick()
                laptop.engine.runner.wait(30)
                self.assertEqual([(move["kind"], move["state"]) for move in laptop.tables().moves],
                                 [("deliver", "aborted")])
                rig.partition(main, laptop, on=False)
                self.unlink(rig, laptop)
                self.assertEqual((rig.where(lam)["on"], main.engine.store.find(provider, lam.identity)),
                                 (["Laptop"], None))
                self.assertEqual(laptop.engine.store.find(provider, lam.identity)["owner"], "v2")
                self.assertLeft(main, laptop, laptop_id)
                rig.nothing_lost()

    def test_it_waits_while_a_leftover_is_there(self):
        """U4 (§0A A29 point 2): a record of a move that the database doesn't know keeps Unlink at this step, with a log
        line that names it, and nothing after it runs. Once it is gone, Unlink goes on."""
        rig, main, laptop, work = self.lent()
        laptop_id, name = laptop.id, "b" * 32
        laptop.engine.vault.put("link-out-" + name, {"v": 1, "move": name}, generation=False)
        logged = []
        with mock.patch.object(diagnostics, "log", lambda event, **fields: logged.append((event, fields))):
            self.unlink(rig, laptop)
        self.assertEqual((laptop.link.store.role(), laptop.link.store.meta("status"), laptop.link.unlinked),
                         ("linked", "unlinking", False))
        self.assertEqual([fields["records"] for event, fields in logged if event == "link.leftovers_wait"],
                         [["link-out-" + protocol.short_ref("mv", name)]])
        self.assertEqual(rig.where(work)["on"], ["Main"])          # U2 and U3 are over
        laptop.engine.vault.remove("link-out-" + name)
        self.unlink(rig, laptop)
        self.assertLeft(main, laptop, laptop_id)
        rig.nothing_lost()

    def test_a_delivery_that_waits_is_kept_before_a_join(self):
        """Pairing._before_link (§6.11): the old link can't be used any more, and a new sign-in of Work waits on the
        Laptop beside its return to the Main Mac (§0A A10). It is saved as the Laptop's own, and its delivery is
        `aborted`; the return goes on."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                main.stop()
                self.assertIn("move", rig.give_back(work))
                again = laptop.sign_in(WORK, provider=provider)
                laptop.tick()
                laptop.engine.runner.wait(30)
                self.assertEqual([(move["kind"], move["state"]) for move in laptop.tables().moves],
                                 [("lend", "took"), ("return", "sent"), ("deliver", "freezing")])
                laptop.link.moves.keep_deliveries()
                self.assertEqual([(move["kind"], move["state"]) for move in laptop.tables().moves],
                                 [("lend", "took"), ("return", "sent"), ("deliver", "aborted")])
                row = laptop.engine.store.find(provider, work.identity)
                self.assertEqual((rig.where(again)["on"], row["owner"], is_frozen(row)), (["Laptop"], "v2", False))
                self.assertEqual(len(laptop.link.moves._ids("link-out-")), 1)
                rig.nothing_lost()

    def test_the_rows_a_link_froze_as_it_ends(self):
        """`end_rows` (U6, X3, and Pairing._start_link when a new link replaces one whose keys were lost, §6.11): on
        the Main Mac each row the link froze becomes `v2` without a record, so it asks for a sign-in; on a Linked Mac
        each such row goes, and the one it holds stays. With `copied`, one that came with a copied Mac stays for its
        owner to decide (ask 5 of reports/P3-copied.md)."""
        rig, main, laptop, work = self.lent()
        rig.give_back(work)
        rig.run()
        frozen = laptop.engine.store.find("claude_cli", work.identity)
        self.assertTrue(is_frozen(frozen))
        laptop.link.store.update_account(frozen["id"], flags={**(frozen["flags"] or {}), "copied": {"at": 1.0}})
        with laptop.link.store.transaction():
            laptop.link.moves.end_rows(copied=True)
        self.assertIsNotNone(laptop.engine.store.find("claude_cli", work.identity))
        laptop.link.store.update_account(frozen["id"], flags={})
        with laptop.link.store.transaction():
            laptop.link.moves.end_rows()
        self.assertIsNone(laptop.engine.store.find("claude_cli", work.identity))
        rig.lend(work, laptop)
        rig.run()
        self.assertTrue(is_frozen(main.engine.store.find("claude_cli", work.identity)))
        with main.link.store.transaction():
            main.link.moves.end_rows()
        row = main.engine.store.find("claude_cli", work.identity)
        self.assertEqual((row["owner"], main.engine.vault.path(row["id"]).exists()), ("v2", False))

    def test_unlink_cut_short_anywhere(self):
        """The crash column of U1 to U6: the Laptop ends anywhere in Unlink and starts again; Unlink goes on from there
        and ends, and Work is on one Mac."""
        def make():
            rig, _main, laptop, self.work = self.lent()
            self.laptop_id = laptop.id
            return rig

        def act(rig):
            self.unlink(rig, rig["Laptop"])

        def then(rig, last):
            main, laptop = rig["Main"], rig["Laptop"]
            rig.live(protocol.UNLINK_WAIT + 60)         # a give that can't go now is waited for so long at most (U2)
            self.assertEqual(laptop.link.store.role(), "standalone")
            self.assertEqual([(mac.name, move["kind"], move["state"]) for mac in rig.macs
                              for move in mac.tables().moves if move["closed"] is None], [])
            self.assertIsNotNone(main.link.store.peer(self.laptop_id)["removed"])
            # §6.13: what a renewal was told died with AccountDeck, or nobody can say whether it was asked.
            asked = last in ("provider:ask", "provider:answer") or last.startswith("vault:cli-stash-")
            self.assertEqual(len(rig.where(self.work)["on"]), 1 - (asked and rig.where(self.work)["lost"]))
            rig.nothing_lost(*[self.work] * asked)
        self.assertGreater(crash_everywhere(make, act, then, on="Laptop"), 8)


class RemoveTests(EpochTestCase):
    """§6.9 Remove This Mac on the Main Mac, M1 to M4, and what the removed Mac does with it; §0A A34 point 7 and V9."""

    unanswered = ForgetTests.unanswered
    signed_in = DeliverTestCase.signed_in

    @staticmethod
    def settle_all(rig, rounds=3):
        for _ in range(rounds):
            for mac in rig.macs:
                mac.tick()
            rig.run()

    def test_what_it_holds_is_nobody_s_and_it_leaves_with_it(self):
        """M2: Work, which the Laptop holds, is nobody's at its epoch, and its ref is in `info.had`, so M3's accounts
        leave it out. The Laptop, told `removed`, leaves the link as Unlink does and keeps Work (§6.9); its last word
        lets the Main Mac delete its relay member (M4)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.lent(provider)
                laptop_id, epoch = laptop.id, self.link_of(main, work, provider)["epoch"]
                row = main.engine.store.find(provider, work.identity)
                entry = {"account": row["id"], "label": row["label"], "provider": provider}
                self.assertEqual(main.link.moves.remove_plan(laptop_id), {
                    "mac": protocol.short_ref("mac", laptop_id), "holds": [entry], "back": [], "lately": [],
                    "brought": [], "moves": []})
                main.link.moves.remove(laptop_id)
                link, ref = self.link_of(main, work, provider), protocol.account_ref(provider, work.identity)
                self.assertEqual((link["holder"], link["status"], link["epoch"]), (None, "signin", epoch))
                self.assertEqual(main.link.store.peer(laptop_id)["info"]["had"], [ref])
                self.assertNotIn(ref, [one["ref"] for one in main.link.moves.accounts_for(laptop_id)])
                self.settle_all(rig)
                self.assertEqual((laptop.link.store.role(), laptop.link.store.meta("left")["why"]),
                                 ("standalone", "removed"))
                self.assertEqual((rig.where(work)["on"], laptop.live(provider)), (["Laptop"], work.identity))
                self.assertIn("gone", main.link.store.peer(laptop_id)["info"])
                self.assertIn(work.account, main.asks())
                rig.nothing_lost(work)

    def test_lately_names_what_it_had(self):
        """The plan's `lately`: Work went there and came back within LATELY_DAYS, so a session there may still remember
        it; `until` is when it came back."""
        rig, main, laptop, work = self.lent()
        rig.give_back(work)
        rig.run()
        (back,) = [move for move in main.tables().moves if move["kind"] == "return"]
        plan = main.link.moves.remove_plan(laptop.id)
        row = main.engine.store.find("claude_cli", work.identity)
        self.assertEqual((plan["holds"], plan["lately"]), ([], [{"account": row["id"], "label": row["label"],
                                                                 "provider": "claude_cli", "until": back["closed"]}]))
        rig.nothing_lost()

    def test_a_lend_still_sent_is_forgotten(self):
        """M2: a lend the Laptop never answered is `forgotten`, Work is nobody's at the lend's epoch, and its `link-out`
        goes: the Laptop may have it."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, move = self.unanswered(provider)
                laptop_id = laptop.id
                rig.may_lose(work)
                main.link.moves.remove(laptop_id)
                moved, link = main.link.store.move(move["id"]), self.link_of(main, work, provider)
                self.assertEqual((moved["state"], link["holder"], link["status"], link["epoch"]),
                                 ("forgotten", None, "signin", move["epoch"]))
                self.assertEqual(main.link.moves._ids("link-out-"), [])
                rig.nothing_lost(work)

    def test_what_it_only_claimed_comes_back(self):
        """M2: the Laptop named itself the holder of Work above its epoch with no lend on record, and the Main Mac put its
        own sign-in away (a claim, §0A A34 point 3). Removed, a Claude Code one comes back here; a Codex one is deleted,
        as that Mac may go on using the very same one, and Work asks for a sign-in."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                laptop_id = laptop.id
                main.link.moves.on_holdings(laptop_id, [UnexplainedHoldingTests.says(provider, work.identity, 6)])
                main.tick()
                self.assertEqual((self.link_of(main, work, provider)["holder"],
                                  len(main.link.moves._ids("link-retired-"))), (laptop_id, 1))
                row = main.engine.store.find(provider, work.identity)
                entry = {"account": row["id"], "label": row["label"], "provider": provider}
                plan = main.link.moves.remove_plan(laptop_id)
                self.assertEqual((plan["holds"], plan["back"]),
                                 ([], [entry]) if provider == "claude_cli" else ([entry], []))
                if provider == "codex":
                    rig.may_lose(work)
                main.link.moves.remove(laptop_id)
                link = self.link_of(main, work, provider)
                self.assertEqual(main.link.moves._ids("link-retired-"), [])
                if provider == "claude_cli":
                    self.assertEqual((link["holder"], link["status"], rig.where(work)["on"]), (main.id, "held", ["Main"]))
                    rig.nothing_lost()
                else:
                    self.assertEqual((link["holder"], link["status"]), (None, "signin"))
                    rig.nothing_lost(work)

    def test_its_claims_end_with_it(self):
        """§0A A36 point 3: Remove This Mac writes the time into each claim of that Mac that still stands, in the
        transaction that removes it, so the notice goes with the Mac and what was put away for it is kept 7 more days,
        not for ever. A goodbye does so for each account its last word doesn't name `kept` (A36 point 1)."""
        for way in ("removed", "goodbye"):
            with self.subTest(way=way):
                rig, main, laptop, work = self.two_macs()
                laptop_id, ref = laptop.id, protocol.account_ref("claude_cli", work.identity)
                main.link.moves.on_holdings(laptop_id, [UnexplainedHoldingTests.says("claude_cli", work.identity, 6)])
                main.tick()
                self.assertEqual(main.link.store.peer(laptop_id)["info"]["claimed"], {ref: None})
                before = main.engine.clock()
                if way == "removed":
                    main.link.moves.remove(laptop_id)
                else:
                    GoodbyeTests.last_word(main, laptop)
                    main.tick()
                peer = main.link.store.peer(laptop_id)
                self.assertIsNotNone(peer["removed"])
                at = peer["info"]["claimed"][ref]
                self.assertTrue(before <= at <= main.engine.clock())
                self.assertEqual(main.link.moves._claimed_until("claude_cli", work.identity), at + 7 * 86400)
                rig.nothing_lost()

    def test_what_it_brought_and_nobody_accepted_goes_with_it(self):
        """M2, first (§0A A18, A21): Lambda, which the Laptop brought and the owner never accepted, goes with it."""
        rig, main, laptop, _work = self.two_macs()
        laptop_id = laptop.id
        lam = self.signed_in(laptop, LAMBDA)
        rig.run()
        laptop.tick()
        rig.run()
        row = main.engine.store.find("claude_cli", lam.identity)
        self.assertEqual(main.link.moves.remove_plan(laptop_id)["brought"], [
            {"account": row["id"], "label": row["label"], "provider": "claude_cli", "accepted": False}])
        rig.may_lose(lam)
        main.link.moves.remove(laptop_id)
        self.assertIsNone(main.engine.store.find("claude_cli", lam.identity))
        rig.nothing_lost(lam)

    def test_a_goodbye_read_twice_changes_nothing_more(self):
        """V9 (§0A A34 point 6): `Moves.left` again, after the goodbye is through, changes nothing."""
        rig, main, laptop, work = self.lent()
        laptop_id = laptop.id
        GoodbyeTests.says_goodbye(laptop)
        holdings = laptop.link.moves.holdings()
        rig.run()
        main.tick()
        before = (main.tables().moves, main.link.store.accounts(), main.link.store.peer(laptop_id))
        self.assertIsNotNone(before[2]["removed"])
        main.link.moves.left(laptop_id, holdings, [])
        main.tick()
        self.assertEqual((main.tables().moves, main.link.store.accounts(), main.link.store.peer(laptop_id)), before)
        rig.nothing_lost()

    def test_a_removal_cut_short_anywhere(self):
        """The crash column of M1 and M2: before its transaction the owner removes the Mac again; after it a pass does
        the rest. Work, which the Laptop only claimed, is back here."""
        def make():
            rig, main, laptop, self.work = self.two_macs()
            self.laptop_id = laptop.id
            main.link.moves.on_holdings(self.laptop_id, [UnexplainedHoldingTests.says("claude_cli", self.work.identity,
                                                                                         6)])
            main.tick()
            return rig

        def then(rig, _last):
            main = rig["Main"]
            if main.link.store.peer(self.laptop_id)["removed"] is None:
                main.link.moves.remove(self.laptop_id)
            main.tick()
            rig.run()
            link = self.link_of(main, self.work)
            self.assertEqual((link["holder"], link["status"], rig.where(self.work)["on"]), (main.id, "held", ["Main"]))
            self.assertEqual(main.link.moves._ids("link-retired-"), [])
            rig.nothing_lost()
        self.assertGreater(crash_everywhere(make, lambda rig: rig["Main"].link.moves.remove(self.laptop_id), then,
                                            on="Main"), 3)


class AllBackTests(EpochTestCase):
    """U4 (§6.8) as §0A A40 points 2, 4 and 5 have it (REVIEW-END-CODE F2, F4, F6, its walks `AllBackTests` and
    `RenewedSinceTests`): Unlink brings one put-away sign-in back and deletes none of the others."""

    own = OfferBackTests.own

    def two_put_away(self, provider):
        """The Laptop's own sign-in of Work (S1) was put away at linking; later the owner signed in to Work by hand on
        the Laptop (S2), which was put away too, as the Main Mac has a working one. S2 is the newer put-away one."""
        rig, main, laptop, work, s1 = self.own(provider)
        rig.live(60)
        s2 = laptop.type_login(provider, WORK)
        for _ in range(2):
            for _ in range(3):
                laptop.tick()
                laptop.engine.runner.wait(30)
                rig.run()
            rig.live(protocol.OWN_SETTLE + 60)
        if not is_frozen(laptop.engine.store.find(provider, work.identity)):
            self.assertIn("move", laptop.link.moves.retire(provider, work.identity))
            rig.run()
        self.assertEqual(len(laptop.link.moves._put_aways()[(provider, work.identity)]), 2)
        return rig, main, laptop, work, s1, s2

    @staticmethod
    def where(rig, *sign_ins):
        """Each sign-in: the Macs that can use it, and those where it lies put away."""
        return [(rig.where(one)["on"], [place.partition(":")[0] for place in rig.where(one)["put away"]])
                for one in sign_ins]

    def test_the_newest_comes_back_and_the_older_stays_put_away(self):
        """F2: S2, the newest, died while put away; U4 brings it back all the same, as it can't know. S1, which works,
        is no longer deleted: it stays put away on the Laptop."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, s1, s2 = self.two_put_away(provider)
                s2.ended = "by its owner"
                UnlinkTests.unlink(rig, laptop)
                self.assertEqual(laptop.link.store.role(), "standalone")
                self.assertEqual(self.where(rig, work, s1), [(["Main"], []), ([], ["Laptop"])])
                self.assertEqual(laptop.engine.vault.get(laptop.account(s2, provider)["id"]) is not None, True)
                rig.nothing_lost(s2)

    def test_where_the_main_mac_s_own_is_dead_too_nothing_is_lost(self):
        """F2's worst case: S1 is the only working sign-in of Work anywhere. It stays put away (§0A A40 point 3: the
        owner signs in once, nothing is lost for good)."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work, s1, s2 = self.two_put_away(provider)
                s2.ended = work.ended = "by its owner"
                rig.may_lose(work, s2)
                UnlinkTests.unlink(rig, laptop)
                self.assertEqual((self.where(rig, s1), rig.where(s1)["lost"]), ([([], ["Laptop"])], False))

    def test_a_session_keeps_the_borrowed_one_and_its_own_stays_put_away(self):
        """F6: the Laptop's own S1 was put away at linking, and it borrowed the Main Mac's Work since, which a session
        uses when the owner unlinks. U2 keeps Work, so nothing comes back, and the sheet says so; S1 stays put away."""
        for provider, kind in (("claude_cli", "terminal"), ("codex", "codex")):
            with self.subTest(provider=provider):
                rig, main, laptop, work, s1 = self.own(provider)
                rig.run()
                rig.lend(work, laptop)
                for _ in range(3):
                    rig.run()
                    laptop.tick()
                    laptop.engine.runner.wait(30)
                self.assertEqual((rig.where(work)["on"], laptop.link.moves.coming_back()), (["Laptop"], 1))
                session = laptop.session(kind)
                self.assertEqual(laptop.link.moves.coming_back(), 0)
                UnlinkTests.unlink(rig, laptop)
                self.assertEqual(self.where(rig, work, s1), [(["Laptop"], []), ([], ["Laptop"])])
                session.end()

    def test_a_delivery_that_was_forgotten_never_comes_back(self):
        """F4: T6 sent the Laptop's put-away Work to the Main Mac, which took it and renewed it, and its answer never
        came; then Unlink Anyway. The put-away one stays, marked with the Mac it went to, and U4 doesn't bring it back:
        the Laptop doesn't go on with a used-up login."""
        rig, main, laptop, work, mine = self.own("claude_cli")
        OfferBackTests.dies(rig, main, work)
        rig.may_lose(work)
        main.tick()
        OfferBackTests.deck_says(laptop, work, dead=True)
        laptop.tick()
        for _ in range(8):
            laptop.turn()
            main.turn()
            main.tick()
            if "took" in [move["state"] for move in main.tables().moves if move["kind"] == "deliver"]:
                break
        rig.partition(main, laptop)
        main_id = main.id
        laptop.link.moves.unlink()
        for _ in range(3):
            rig.live(protocol.UNLINK_WAIT / 2 + 10)
            laptop.tick()
            rig.run()
        laptop.link.moves.unlink(anyway=True)
        self.assertEqual(laptop.link.moves.coming_back(), 0)
        for _ in range(4):
            rig.live(60)
            laptop.tick()
            rig.run()
        rig.check()
        (kept,) = laptop.link.moves._put_aways()[("claude_cli", mine.identity)]
        self.assertEqual((laptop.link.store.role(), rig.where(mine)["on"], kept[1].get("sent_to")),
                         ("standalone", ["Main"], main_id))


class RemoveBesideAGoodbyeTests(EpochTestCase):
    """§0A A40 point 7 (REVIEW-END-CODE F7): Remove This Mac, and X1 after `gone`, while that Mac's goodbye is still
    being worked off: the goodbye's steps for the open moves go first, so a lend it says it never took comes back and is
    never forgotten; while one of them can't be done, the removal is refused as busy."""

    @staticmethod
    def held(mac):
        """The lend can't be closed now: in real life `_account`'s lock, which a Codex switch that waits for its
        sessions holds for every Codex account (§0A A35 point 3)."""
        def _close(*_args):
            raise OSError("held up")
        return mock.patch.object(mac.link.moves, "_close", _close)

    def half(self, provider):
        """(rig, Main, the Laptop's id, Work, the lend): Work was lent to the Laptop, which never saw it; the Laptop
        unlinked, and its goodbye, which doesn't name Work, is in, but its step 3 can't close the lend now."""
        rig, main, laptop, work, move = ForgetTests.unanswered(self, provider)
        laptop_id = laptop.id
        laptop.stop()
        main.link.store.note_peer(laptop_id, goodbye={"answers": [], "holdings": []})
        with self.held(main):
            main.link.moves.left(laptop_id, [], [])
        self.assertEqual((main.move_state(work), main.link.store.peer(laptop_id)["removed"]), ("sent", None))
        return rig, main, laptop_id, work, move

    def test_remove_this_mac_lets_the_goodbye_bring_the_lend_back(self):
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop_id, work, move = self.half(provider)
                with self.held(main), self.assertRaises(DeckError) as caught:
                    main.link.moves.remove(laptop_id)
                self.assertEqual((caught.exception.code, str(caught.exception)),
                                 ("busy", "Main is busy with another sign-in. Try again in a minute."))
                self.assertEqual((main.move_state(work), main.link.store.peer(laptop_id)["removed"]), ("sent", None))
                main.link.moves.remove(laptop_id)
                peer, lend = main.link.store.peer(laptop_id), main.link.store.move(move["id"])
                self.assertEqual(((lend["state"], lend["reason"]), peer["removed"] is not None,
                                  "goodbye" in peer["info"], "unlinked" in peer["info"]),
                                 (("returned", "not_linked"), True, False, True))
                self.assertEqual((rig.where(work)["on"], (provider, work.identity) in main.asks()), (["Main"], False))
                rig.check()

    def test_stop_linking_after_gone_waits_for_it_too(self):
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, _laptop_id, work, _move = self.half(provider)
                main.link.last_error = "gone"
                with self.held(main), self.assertRaises(DeckError) as caught:
                    main.link.moves.stop()
                self.assertEqual(caught.exception.code, "busy")
                self.assertEqual((main.link.store.meta("status"), main.move_state(work)), ("active", "sent"))
                main.link.moves.stop()
                main.tick()
                StopTests.assertStopped(self, main)
                self.assertEqual((rig.where(work)["on"], (provider, work.identity) in main.asks()), (["Main"], False))
                rig.check()


class StopTests(EpochTestCase):
    """§6.8 Stop Linking on the Main Mac, X1 to X4."""

    signed_in = DeliverTestCase.signed_in

    def alone(self, provider="claude_cli"):
        """(rig, Main, Laptop, Work): the Laptop borrowed Work and unlinked, and no Linked Mac is left."""
        rig, main, laptop, work = self.lent(provider)
        UnlinkTests.unlink(rig, laptop)
        self.assertEqual(main.link.store.peers(), [])
        return rig, main, laptop, work

    def assertStopped(self, main):
        """No link any more, no one-time key or put-away sign-in left, and no row the link froze."""
        store = main.link.store
        self.assertEqual((store.role(), store.meta("status")), ("standalone", None))
        self.assertEqual((main.link.moves._ids("link-otk-"), main.link.moves._ids("link-retired-")), ([], []))
        self.assertEqual([row["email"] for row in main.engine.store.accounts() if is_frozen(row)], [])

    def test_without_a_linked_mac_left_the_link_ends(self):
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, _laptop, work = self.alone(provider)
                self.assertEqual(main.link.moves.stop_plan(), {"macs": [], "moves": [], "waiting": []})
                main.link.moves.stop()
                self.assertStopped(main)
                self.assertEqual(rig.where(work)["on"], ["Main"])
                rig.nothing_lost()

    def test_refused_while_a_linked_mac_is_left(self):
        rig, main, _laptop, _work = self.lent()
        for ask in (main.link.moves.stop_plan, main.link.moves.stop):
            with self.assertRaises(DeckError) as caught:
                ask()
            self.assertEqual(caught.exception.code, "invalid")
        self.assertEqual((main.link.store.role(), main.link.store.meta("status")), ("main", "active"))
        rig.nothing_lost()

    def test_a_row_frozen_any_way_asks_after_the_end(self):
        """§0A A40 point 1 (REVIEW-END-CODE F1, P8-14's family): however the link froze the row (the Laptop kept Work
        at Unlink, Remove This Mac while it held Work, Forget This Move of a lend nobody took), Stop Linking leaves it
        `v2` without a record, and it asks for a sign-in by its own state."""
        for provider, kind in (("claude_cli", "terminal"), ("codex", "codex")):
            for how in ("kept", "removed", "forgotten"):
                with self.subTest(provider=provider, how=how):
                    if how == "forgotten":
                        rig, main, laptop, work, move = ForgetTests.unanswered(self, provider)
                        rig.pass_time(protocol.FORGET_AFTER)
                        rig.may_lose(work)
                        ForgetTests.forget(main, move)
                        rig.partition(main, laptop, on=False)
                        UnlinkTests.unlink(rig, laptop)
                    else:
                        rig, main, laptop, work = self.lent(provider)
                        if how == "kept":
                            laptop.session(kind)
                            UnlinkTests.unlink(rig, laptop)
                        else:
                            main.link.moves.remove(laptop.id)
                            self.settle(rig, main, laptop)
                    self.assertEqual(main.link.store.peers(), [])
                    main.link.moves.stop()
                    self.assertStopped(main)
                    row = main.account(work, provider)
                    self.assertEqual((row["owner"], main.engine.vault.path(row["id"]).exists(), row["credential_state"],
                                      (provider, work.identity) in main.asks()), ("v2", False, "reauth_required", True))

    def test_what_another_mac_kept_doesnt_come_back(self):
        """§0A A40 point 6 (REVIEW-END-CODE F3, its walk `StopBringsBackTests`): the Main Mac was put back whole from
        before a lend, so the Laptop's goodbye `kept` is a claim, and the Main Mac's own copy is put away. Stop Linking
        brings it back only where T7 would: never into a row another Mac kept. X4 deletes it, and the row asks for a
        sign-in; the Laptop goes on with Work alone."""
        for provider in ("claude_cli", "codex"):
            with self.subTest(provider=provider):
                rig, main, laptop, work = self.two_macs(provider)
                saved = main.copy()
                rig.lend(work, laptop)
                rig.run()
                laptop.tick()
                main.stop()
                main.put_back(saved, "whole")
                GoodbyeTests.says_goodbye(laptop)
                main.start()
                rig.run()
                for _ in range(2):
                    main.tick()
                    rig.run()
                self.assertEqual(self.link_of(main, work, provider)["status"], "kept")
                main.link.moves.stop()
                main.tick()
                self.assertStopped(main)
                rig.check()
                self.assertEqual((rig.where(work)["on"], (provider, work.identity) in main.asks()), (["Laptop"], True))

    def test_after_the_relay_deleted_the_link_every_mac_is_removed(self):
        """X1 after `gone`: the Laptop can't be told any more. It is removed here as M2 removes one, so Work, which it
        holds, asks for a sign-in here and stays there; Lambda, which it brought and nobody accepted, goes on waiting
        here (§0A A21, A23 point 4)."""
        rig, main, laptop, work = self.lent()
        laptop_id = laptop.id
        lam = self.signed_in(laptop, LAMBDA)
        rig.run()
        laptop.tick()
        rig.run()
        main.link.last_error = "gone"
        row, waits = (main.engine.store.find("claude_cli", who.identity) for who in (work, lam))
        self.assertEqual(main.link.moves.stop_plan(), {
            "macs": [{"mac": protocol.short_ref("mac", laptop_id), "holds": [
                {"account": row["id"], "label": row["label"], "provider": "claude_cli"}]}],
            "moves": [], "waiting": [{"account": waits["id"], "label": waits["label"], "provider": "claude_cli",
                                      "mac": protocol.short_ref("mac", laptop_id)}]})
        main.link.moves.stop()
        self.assertStopped(main)
        row = main.engine.store.find("claude_cli", work.identity)
        self.assertEqual((row["owner"], main.engine.vault.path(row["id"]).exists(), ("claude_cli", work.identity) in (
            main.asks())), ("v2", False, True))
        self.assertIsNone(main.engine.store.find("claude_cli", lam.identity)["flags"]["brought"]["accepted"])
        self.assertEqual((rig.where(work)["on"], rig.where(lam)["on"]), (["Laptop"], ["Main"]))
        rig.nothing_lost(work)

    def test_it_waits_while_a_leftover_is_there(self):
        """X3 (§0A A29 point 2): a record of a move that the database doesn't know keeps Stop Linking at this step, and
        each pass tries again."""
        rig, main, _laptop, _work = self.alone()
        name = "c" * 32
        main.engine.vault.put("link-out-" + name, {"v": 1, "move": name}, generation=False)
        main.link.moves.stop()
        main.tick()
        self.assertEqual((main.link.store.role(), main.link.store.meta("status")), ("main", "leaving"))
        main.engine.vault.remove("link-out-" + name)
        main.tick()
        self.assertStopped(main)
        rig.nothing_lost()

    def test_stop_linking_cut_short_anywhere(self):
        """The crash column of X1 to X4: before `leaving` the owner stops the link again; after it, the start goes on."""
        def make():
            rig, _main, _laptop, self.work = self.alone()
            return rig

        def then(rig, _last):
            main = rig["Main"]
            if main.link.store.role() == "main" and main.link.store.meta("status") != "leaving":
                main.link.moves.stop()
            main.tick()
            self.assertStopped(main)
            self.assertEqual(rig.where(self.work)["on"], ["Main"])
            rig.nothing_lost()
        self.assertGreater(crash_everywhere(make, lambda rig: rig["Main"].link.moves.stop(), then, on="Main"), 3)
