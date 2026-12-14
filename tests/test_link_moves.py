"""What moves a sign-in from one Mac to another (SPEC §6), on the made-up Macs of tests/link_rig.py: their check runs
all along, and fails as soon as two Macs could use one sign-in or an older login is used once there is a newer one."""
from tests.link_rig import RigTestCase, crash_everywhere    # first: it turns safe mode on

import copy
import unittest
from unittest import mock

from accountdeck import cli_accounts
from accountdeck.cli_locks import credential_locks
from accountdeck.core import DeckError, json_bytes, read_json
from accountdeck.platform.credstore import SERVICE
from accountdeck.providers.claude_cli import profile
from accountdeck.switch_cli import CLITransaction

HOME, WORK = "home@example.test", "work@example.test"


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
