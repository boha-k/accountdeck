"""The health report (accountdeck/doctor.py). What it says about Claude Code where AccountDeck itself took the login out:
calling that a broken Claude Code puts a wrong red item in the Needs-you list of every Linked Mac that gave its account
back, and raises a false alert after each update of Claude Code. Missing a real change of Claude Code's format lets
terminal switches write what Claude Code no longer reads.
"""
import os
import unittest

from tests.helpers import SyntheticTestCase, new_uuid, terminal_login

from accountdeck import alerts, doctor, needs
from accountdeck.core import atomic_write, json_bytes, read_json
from accountdeck.switch_cli import CLITransaction

MCP = {"mcpOAuth": {"server": "a sign-in to an MCP server"}}


class ClaudeCodeTests(SyntheticTestCase):
    def setUp(self):
        super().setUp()
        credentials, account = terminal_login(new_uuid(), "work@example.test", token="work")
        self.engine = self.make_engine(owners={"refresh-work": account["accountUuid"]})
        self.sign_in_terminal(credentials, account, shared=MCP)
        self.work = self.save_terminal(self.engine, credentials, account)
        self.paths.claude_projects.mkdir(parents=True, exist_ok=True)
        self.update_to("2.1.300")
        self.engine.sense_active()

    def update_to(self, version):
        """Claude Code as its own updater leaves it, almost daily."""
        link = self.paths.home / ".local" / "bin" / "claude"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        os.symlink(self.paths.home / ".local" / "share" / "claude" / "versions" / version, link)

    def give_away(self):
        """The account leaves this Mac as a return takes it (SPEC §6.4, B3 to B8): its name and its login go out of
        Claude Code, where the sign-ins to MCP servers stay, and then its row is frozen."""
        cli = self.engine.cli
        tx = CLITransaction(cli)
        tx.clear_account()
        cli.adapter.store.clear(tx)
        tx.commit()
        self.assertEqual(read_json(self.paths.claude_cli_credentials), MCP)
        self.engine.store.update(self.work, owner="moved")
        self.engine.sense_active()

    def report(self, *, by_hand=False):
        return doctor.run(self.paths, engine=None if by_hand else self.engine)

    def login(self, **how):
        """What a report says about Claude Code's login and account: {id: level}."""
        return {check["id"]: check["level"] for check in self.report(**how)["checks"]
                if check["id"] in ("cc.config", "cc.login", "cc.signed_out")}

    def mismatches(self, cycles=doctor.STRIKES):
        """The alerts about Claude Code's format, after this many slow cycles of the service."""
        for _ in range(cycles):
            self.engine._doctor_cycle()
        return [alert["title"] for alert in self.engine.store.alerts() if alert["window"] == alerts.CLAUDE_CODE_WINDOW]

    def listed(self, **link):
        """The failed checks that the Needs-you list shows."""
        state = {"now": self.engine.clock(), "health": self.engine._doctor_report, "link": link}
        items = needs.build(state, now=state["now"])["items"]
        return [check["id"] for item in items if item["kind"] == "health" for check in item["args"]["checks"]]

    def test_a_login_the_link_took_out_is_no_broken_claude_code(self):
        link = self.engine.link.store
        link.set_meta(role="linked", mac="b" * 32, main="a" * 32)
        self.assertEqual(self.login(), {"cc.config": "warn", "cc.login": "ok"})     # the made-up account names no plan
        self.mismatches(1)
        self.give_away()
        # As a Linked Mac that has no account now, which is its everyday state; as a copy of another Mac; and once the
        # link has ended. By hand the report can't look into the login's item, and says the same: at first before the
        # service has looked again.
        for number, (level, role, change) in enumerate((("ok", {"role": "linked"}, None),
                                                        ("warn", {"connection": {"state": "copied"}}, "copied"),
                                                        ("warn", {"role": "standalone"}, "ended"))):
            with self.subTest(role=role):
                if change == "copied":
                    link.set_meta(copied={"mac": "MacBook Pro"})
                elif change == "ended":
                    link.forget_link()
                self.update_to(f"9.9.{number}")
                self.assertEqual(self.login(), {"cc.signed_out": level})
                self.assertEqual(self.mismatches(), [])
                self.assertEqual(self.listed(**role), [])
                self.assertEqual(self.login(by_hand=True), {"cc.signed_out": level})

    def test_by_hand_before_the_service_has_looked_again(self):
        self.engine.link.store.set_meta(role="linked", mac="b" * 32, main="a" * 32)
        self.mismatches(1)
        self.give_away()
        self.assertEqual(self.login(by_hand=True), {"cc.signed_out": "ok"})

    def test_a_login_without_an_account_is_still_a_mismatch(self):
        login, config = (read_json(path) for path in (self.paths.claude_cli_credentials, self.paths.claude_user_config))
        told = 0
        for linked in (False, True):            # also on a Linked Mac that gave its account back and was signed in by hand
            if linked:
                self.engine.link.store.set_meta(role="linked", mac="b" * 32, main="a" * 32)
                self.engine.store.update(self.work, owner="moved")
            for key in ("claudeAiOauth", "claudeLogin"):        # only the account has a new name, or the login has too
                with self.subTest(linked=linked, key=key):
                    self.update_to(f"9.9.{told}")
                    atomic_write(self.paths.claude_user_config, json_bytes({"account": config["oauthAccount"]}))
                    atomic_write(self.paths.claude_cli_credentials, json_bytes({**MCP, key: login["claudeAiOauth"]}))
                    self.engine.sense_active()
                    self.assertEqual(self.login(), {"cc.config": "fail", "cc.login": "ok"})
                    told += 1
                    self.assertEqual(len(self.mismatches()), told)
                    self.assertIn("cc.config", self.listed(role="linked" if linked else "standalone"))

    def test_signed_out_with_an_account_to_use_asks_for_a_sign_in(self):
        self.give_away()
        self.engine.store.update(self.work, owner="v2")
        check = next(check for check in self.report()["checks"] if check["id"] == "cc.signed_out")
        self.assertEqual((check["level"], check["action"]),
                         ("fail", "Choose Sign In Again on a terminal account in AccountDeck."))


if __name__ == "__main__":
    unittest.main()
