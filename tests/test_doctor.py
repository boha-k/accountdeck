"""The health report (accountdeck/doctor.py). What it says about Claude Code where AccountDeck itself took the login out:
calling that a broken Claude Code puts a wrong red item in the Needs-you list of every Linked Mac that gave its account
back, and raises a false alert after each update of Claude Code. Missing a real change of Claude Code's format lets
terminal switches write what Claude Code no longer reads.
"""
import json
import os
from types import SimpleNamespace
import unittest

from tests.helpers import SyntheticTestCase, new_uuid, terminal_login

from accountdeck import alerts, doctor, needs
from accountdeck.core import atomic_write, json_bytes, read_json
from accountdeck.link.keyring import NewerItem
from accountdeck.platform.keychain import KeychainError
from accountdeck.switch_cli import CLITransaction

MCP = {"mcpOAuth": {"server": "a sign-in to an MCP server"}}
STUDIO, BOOK, AIR, GROUP = "a" * 32, "b" * 32, "c" * 32, "f" * 32
HOUR, DAY = 3600.0, 86400.0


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
        link.set_meta(role="linked", mac=BOOK, main=STUDIO)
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
        self.engine.link.store.set_meta(role="linked", mac=BOOK, main=STUDIO)
        self.mismatches(1)
        self.give_away()
        self.assertEqual(self.login(by_hand=True), {"cc.signed_out": "ok"})

    def test_a_login_that_a_session_wrote_back_is_no_broken_claude_code(self):
        """A session remembered the login and writes it back after the account went to another Mac (a ghost,
        CLIAccounts.ghost). The link replaces it at its next tick; until then it is no new format of Claude Code."""
        link = self.engine.link.store
        link.set_meta(role="linked", mac=BOOK, main=STUDIO)
        remembered = read_json(self.paths.claude_cli_credentials)
        fp, identity = self.engine.cli.live_fingerprint(), self.engine.store.account(self.work)["identity"]
        self.mismatches(1)
        self.give_away()
        link.add_move("ab" * 16, kind="return", provider="claude_cli", identity=identity, giver=BOOK, receiver=STUDIO,
                      epoch=2, side="giver", state="freezing", fingerprint=fp)
        link.set_move("ab" * 16, "sent")
        atomic_write(self.paths.claude_cli_credentials, json_bytes(remembered))
        self.assertTrue(self.engine.cli.ghost(fp))
        self.update_to("9.9.9")
        self.assertEqual(self.login(), {"cc.signed_out": "ok"})
        self.assertEqual(self.mismatches(), [])
        self.assertEqual(self.listed(role="linked"), [])
        self.assertEqual(self.login(by_hand=True), {"cc.signed_out": "ok"})

    def test_a_login_without_an_account_is_still_a_mismatch(self):
        login, config = (read_json(path) for path in (self.paths.claude_cli_credentials, self.paths.claude_user_config))
        told = 0
        for linked in (False, True):            # also on a Linked Mac that gave its account back and was signed in by hand
            if linked:
                self.engine.link.store.set_meta(role="linked", mac=BOOK, main=STUDIO)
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


class LinkTests(SyntheticTestCase):
    """The section `link` (SPEC §7.1). The service's keys, carrier and state stand in for P4's."""

    def setUp(self):
        super().setUp()
        self.engine = self.make_engine()
        self.link = self.engine.link.store

    def linked(self, role="main", **block):
        """This Mac in a link: a Mac Studio with two Linked Macs, or the MacBook Pro linked to it."""
        mac, others = (STUDIO, ((BOOK, "MacBook Pro"), (AIR, "MacBook Air"))) if role == "main" else (
            BOOK, ((STUDIO, "Mac Studio"),))
        self.link.set_meta(role=role, mac=mac, main=STUDIO, group=GROUP, status="active",
                           carrier={"kind": "relay", "url": "https://link.owner.example"})
        for other, name in others:
            self.link.add_peer(other, name=name, role="main" if other == STUDIO else "linked", x25519=bytes(32),
                               ed25519=bytes(32), pv_min=1, pv_max=1, app="2.4.0")
            self.link.update_peer(other, heard=self.engine.clock() - 60)
        doc = SimpleNamespace(mac=mac, group=GROUP)
        service = self.engine.link
        service.keyring = SimpleNamespace(load=lambda: doc, load_ledger=lambda: doc, settled=lambda store: True)
        service.carrier = SimpleNamespace(kind="relay", health=lambda: {"ok": True, "ms": 84, "detail": ""})
        service.state = lambda now, *, main=False: {"connection": {"state": "ok"}, "macs": [], "slowed_until": None, **block}

    def checks(self, *, by_hand=False):
        """{id: (level, text)} of the link's part of a report, which never shows the relay's address."""
        report = doctor.run(self.paths, engine=None if by_hand else self.engine)
        self.assertNotIn("owner.example", json.dumps(report))
        return {check["id"].removeprefix("link."): (check["level"], check["text"]) for check in report["checks"]
                if check["id"].startswith("link.")}

    def sent(self, hours, receiver=BOOK):
        """An account on its way to another Mac for this long."""
        move = new_uuid().replace("-", "")
        self.link.add_move(move, kind="lend", provider="claude_cli", identity=move, giver=STUDIO, receiver=receiver,
                           epoch=1, side="giver", state="freezing")
        self.link.set_move(move, "sent")
        self.link.db.execute("UPDATE link_moves SET updated=updated-? WHERE id=?", (hours * HOUR, move))
        self.link.db.commit()
        return move

    def test_a_mac_that_is_not_linked_hears_nothing_about_linking(self):
        self.assertEqual((self.checks(), self.checks(by_hand=True)), ({}, {}))

    def test_a_link_that_works(self):
        for role in ("main", "linked"):
            with self.subTest(role=role):
                self.linked(role)
                found = self.checks()
                self.assertEqual({level for level, _text in found.values()}, {"ok"})
                self.assertEqual(set(found), {"keys", "ledger", "carrier", "peers", "moves", "versions", "budget"})
                self.assertIn("84 ms", found["carrier"][1])
                # By hand it says only what the database knows, and asks neither the keychain nor the relay.
                found = self.checks(by_hand=True)
                self.assertEqual({level for level, _text in found.values()}, {"ok"})
                self.assertEqual(set(found), {"keys", "carrier", "peers", "moves", "versions"})
                self.engine.link.store.forget_link()

    def test_keys_that_are_not_there(self):
        self.linked()
        keyring = self.engine.link.keyring

        def refuse(error):
            raise error
        for load, words in ((lambda: None, "link keys are missing"),
                            (lambda: SimpleNamespace(mac=AIR, group=GROUP), "link keys are missing"),
                            (lambda: refuse(KeychainError("locked", "locked")), "The keychain can't be read"),
                            (lambda: refuse(NewerItem()), "newer AccountDeck")):
            with self.subTest(words=words):
                keyring.load = load
                found = self.checks()
                self.assertEqual(found["keys"][0], "fail")
                self.assertIn(words, found["keys"][1])
                self.assertEqual(set(found), {"keys", "peers", "moves", "versions"})      # the rest follows from it

    def test_a_move_that_is_not_confirmed(self):
        self.linked()
        for hours, level in ((0.5, "ok"), (2, "warn"), (23, "warn"), (25, "fail")):
            with self.subTest(hours=hours):
                move = self.sent(hours)
                for by_hand in (False, True):
                    self.assertEqual(self.checks(by_hand=by_hand)["moves"][0], level)
                self.link.set_move(move, "took")
        self.sent(25)
        self.engine._doctor_cycle()
        state = {"now": self.engine.clock(), "health": self.engine._doctor_report, "link": {"role": "main"}}
        self.assertFalse(state["health"]["ok"])         # the link's own item says it, so the report's does not
        self.assertEqual([item["kind"] for item in needs.build(state, now=state["now"])["items"]], [])

    def test_a_mac_that_is_silent(self):
        self.linked()
        now = self.engine.clock()
        self.link.update_peer(BOOK, heard=now - 4 * DAY)
        self.assertEqual(self.checks()["peers"][0], "ok")           # it may sleep: it has nothing of this Mac's
        self.link.set_account("claude_cli", new_uuid(), holder=BOOK, status="lent", epoch=1)
        level, text = self.checks()["peers"]
        self.assertEqual((level, "MacBook Pro" in text, "MacBook Air" in text), ("warn", True, False))
        self.link.forget_link()
        self.linked("linked")
        for days, level in ((0.9, "ok"), (1.1, "warn")):
            self.link.update_peer(STUDIO, heard=now - days * DAY)
            self.assertEqual(self.checks()["peers"][0], level)

    def test_what_passes_by_itself_is_a_warning(self):
        self.linked(slowed_until=self.engine.clock() + HOUR, macs=[{"name": "MacBook Air", "state": "update_needed"}])
        self.engine.link.keyring.settled = lambda store: False
        self.engine.link.carrier.health = lambda: {"ok": False, "ms": 9, "detail": "unreachable"}
        self.link.update_peer(BOOK, pv_min=7, pv_max=7, app="3.0.0")
        found = self.checks()
        self.assertEqual({key: level for key, (level, _text) in found.items()},
                         {"keys": "ok", "ledger": "warn", "carrier": "warn", "peers": "ok", "moves": "ok",
                          "versions": "warn", "budget": "warn"})
        self.assertIn("MacBook Pro 3.0.0, MacBook Air 2.4.0", found["versions"][1])

    def test_a_copied_mac_says_only_that(self):
        self.linked()
        self.link.set_meta(copied={"mac": "Mac Studio", "at": 0, "live": {}})
        self.sent(25)
        for by_hand in (False, True):
            self.assertEqual(self.checks(by_hand=by_hand), {"keys": (
                "fail", "This AccountDeck was copied from Mac Studio. Its sign-ins work on one Mac at a time.")})

    def test_who_comes_next_on_a_linked_mac(self):
        credentials, account = terminal_login(new_uuid(), "work@example.test", token="work")
        self.linked("linked")
        self.sign_in_terminal(credentials, account)
        self.save_terminal(self.engine, credentials, account)
        self.link.set_account("claude_cli", account["accountUuid"], holder=BOOK, status="held", epoch=1)
        self.engine.sense_active()

        def line(by_hand):
            checks = doctor.run(self.paths, engine=None if by_hand else self.engine)["checks"]
            return next(check for check in checks if check["id"] == "accounts.autoswitch")
        self.assertEqual((line(False)["level"], line(False)["action"]), ("ok", None))
        self.assertIn("the next account comes from Mac Studio", line(False)["text"])
        self.assertIn("the next account comes from Mac Studio", line(True)["text"])


if __name__ == "__main__":
    unittest.main()
