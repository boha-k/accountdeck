"""What moves a sign-in from one Mac to another (SPEC §6), on the made-up Macs of tests/link_rig.py: their check runs
all along, and fails as soon as two Macs could use one sign-in or an older login is used once there is a newer one."""
from tests.link_rig import RigTestCase, crash_everywhere    # first: it turns safe mode on

import copy
import unittest
from unittest import mock

from accountdeck import cli_accounts
from accountdeck.cli_locks import credential_locks
from accountdeck.core import DeckError, json_bytes, read_json, recover_transactions
from accountdeck.link.moves import Moves
from accountdeck.platform.credstore import SERVICE
from accountdeck.providers import codex
from accountdeck.providers.claude_cli import profile
from accountdeck.providers.fake import unsigned_jwt
from accountdeck.switch_cli import CLITransaction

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

