"""The rig of made-up Macs (tests/link_rig.py), proven against itself: each thing it is there to catch is planted,
caught and named, and a run in which nothing is wrong stays quiet. The plants go past AccountDeck's own guards."""
from tests.link_rig import RigTestCase          # first: it turns safe mode on

import json
import unittest

from accountdeck import core
from accountdeck.core import DeckError, FileTransaction, json_bytes
from accountdeck.platform import credstore, keychain
from accountdeck.providers.fake import AuthorityFault, TokenAuthority

WORK, HOME, CODEX = "work@example.test", "home@example.test", "codex@example.test"
ITEM = credstore.SERVICE


class AuthorityTests(RigTestCase):
    """The provider every Mac shares."""

    def test_a_login_works_once(self):
        for reuse, works in (("refuse", True), ("end", False)):
            with self.subTest(reuse=reuse):
                rig = self.rig(reuse=reuse)
                main = rig.mac("Main")
                work, home = main.add("claude_cli", WORK), main.add("claude_cli", HOME)
                main.use(work)
                session = main.session()
                main.use(home)
                main.renew(work)
                self.assertEqual(session.renew(), "refused")        # it still remembers the login that is used up
                rig.check()                                         # a session's doing, not AccountDeck's
                self.assertEqual(rig.where(work), {"on": ["Main"] if works else [], "under way": [], "lost": not works})
                rig.close()

    def test_a_login_used_while_another_mac_holds_it(self):
        """A read finds the fault, and the scheduler swallows every exception of a read: the check still knows."""
        rig = self.rig()
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        work = main.add("claude_cli", WORK)
        laptop.plant("ab" * 16, main.record(work))
        rig.pass_time(9 * 3600)                                     # its access token has run out: the next read renews
        with self.assertRaises(AssertionError) as caught:
            main.tick()
        self.assertIsInstance(rig.authority.faults[0], AuthorityFault)
        for words in ("AccountDeck on Main used login 1 of work's Claude Code sign-in 1, which another Mac holds too",
                      "Laptop: a saved record without an account", "the last steps:", "Main: provider:ask"):
            self.assertIn(words, str(caught.exception))
        (laptop.paths.data_dir / "vault" / ("ab" * 16 + ".dpapi")).unlink()

    def test_an_old_login_used_though_a_newer_one_is_kept(self):
        rig = self.rig()
        main = rig.mac("Main")
        for provider, email in (("claude_cli", WORK), ("codex", CODEX)):
            with self.subTest(provider=provider):
                sign_in = main.add(provider, email)
                old, key = main.record(sign_in), main.account(sign_in)["id"]
                main.renew(sign_in)
                main.plant("link-out-" + "cd" * 16, main.record(sign_in))
                main.plant(key, old)
                with self.assertRaises((AssertionError, DeckError)):
                    main.renew(sign_in)
                with self.assertRaisesRegex(AssertionError, "login 1 of .*, though a newer one is kept: .*login 2"):
                    rig.check()

    def test_an_older_login_stored_over_a_newer_one(self):
        rig = self.rig()
        main = rig.mac("Main")
        work, codex = main.add("claude_cli", WORK, live=True), main.add("codex", CODEX, live=True)
        old = {one: main.record(one) for one in (work, codex)}
        live, auth = main.item(), main.live_login("codex")
        auth_path = main.paths.codex_home / "auth.json"
        main.session().renew()
        main.session("codex").renew()
        main.tick()                                                 # and AccountDeck saves what they renewed
        stores = {
            "vault:": lambda: main.engine.vault.put(main.account(work)["id"], old[work]),
            "vault:link-out-": lambda: [main.engine.vault.put("link-out-" + "cd" * 16, {"record": record})
                                        for record in (main.record(work), old[work])],
            "keychain:Claude Code-credentials": lambda: keychain.set(ITEM, "casey", credstore.encode(live),
                                                                     keychain=main.keychain),
            "file:home/.codex/auth.json": lambda: core.atomic_write(auth_path, json_bytes(auth)),
        }
        for place, store in stores.items():
            with self.subTest(place=place):
                with self.assertRaisesRegex(AssertionError, f"login 1 of .* stored over login 2: {place}.* on Main"):
                    store()
                with self.assertRaisesRegex(AssertionError, "was stored over login 2"):
                    rig.check()                                     # also when the code swallows it
                rig.check()                                         # told once

    def test_what_the_provider_can_be_told_to_do(self):
        for provider, email in (("claude_cli", WORK), ("codex", CODEX)):
            for step in TokenAuthority.STEPS:
                with self.subTest(provider=provider, step=step):
                    rig = self.rig()
                    main, laptop = rig.mac("Main"), rig.mac("Laptop")
                    sign_in, other = main.add(provider, email), laptop.add(provider, HOME)
                    rig.authority.next(step, mac="Main")
                    laptop.renew(other)                             # not the Mac it was said for
                    try:
                        main.renew(sign_in)
                    except DeckError:
                        pass
                    self.assertEqual([use["result"] for use in rig.authority.uses], ["renewed", step])
                    # Only an answer lost on its way back has used the login up, and then nobody has the new one.
                    self.assertEqual((sign_in.newest, rig.where(sign_in)["lost"]),
                                     (2, True) if step == "timeout" else (1, False))
                    rig.close()

    def test_one_account_refused_on_one_mac(self):
        rig = self.rig()
        main = rig.mac("Main")
        work, home = main.add("claude_cli", WORK), main.add("claude_cli", HOME)
        rig.authority.refuse(work.identity, "Main")
        main.renew(home)
        with self.assertRaises(DeckError):
            main.renew(work)
        rig.authority.accept(work.identity, "Main")
        self.assertFalse(rig.where(work)["lost"])

    def test_an_answer_after_a_crash(self):
        rig = self.rig()
        main = rig.mac("Main")
        work = main.add("claude_cli", WORK)
        with main.crash(after="provider:answer"):
            main.renew(work)
        self.assertTrue(rig.where(work)["lost"])                    # the new login reached nobody
        main.start()
        main.tick()


class CheckTests(RigTestCase):
    """Every place of SPEC §6.12's table, planted on a second Mac while Main holds the account."""

    def setUp(self):
        self.two = self.rig()
        self.main, self.laptop = self.two.mac("Main"), self.two.mac("Laptop")
        self.work, self.codex = self.main.add("claude_cli", WORK), self.main.add("codex", CODEX)
        self.login = {"claudeAiOauth": self.main.record(self.work)["credentials"]["claudeAiOauth"]}
        self.auth = self.main.record(self.codex)
        self.two.check()

    def caught(self, *words):
        with self.assertRaises(AssertionError) as caught:
            self.two.check()
        for one in ("can be used on two Macs", "Main: ", "Laptop: ", *words):
            self.assertIn(one, str(caught.exception))
        return str(caught.exception)

    def test_a_saved_record_and_its_older_copies(self):
        record = self.main.record(self.work)
        key = self.laptop.engine.store.save_account("claude_cli", self.work.identity, "work")
        for name in (key, key + ".g1", key + ".g2", key + ".prev", "ee" * 16, "a-record-nobody-knows"):
            with self.subTest(record=name):
                self.laptop.plant(name, record)
                told = self.caught("work's Claude Code sign-in 1", "login 1")
                self.assertNotIn(record["credentials"]["claudeAiOauth"]["refreshToken"], told)
                (self.laptop.paths.data_dir / "vault" / (name + ".dpapi")).unlink()
        self.laptop.plant(key, record)
        self.laptop.engine.store.update(key, owner="moved")
        self.two.check()                                            # a frozen row's record is never used

    def test_the_live_logins(self):
        self.laptop.store_login("claude_cli", self.login)
        self.caught("Claude Code's keychain item")
        self.two.keychains.replace(self.laptop.keychain, {})
        self.laptop.paths.claude_cli_credentials.write_bytes(json_bytes(self.login))
        self.caught("Claude Code's .credentials.json")
        self.laptop.paths.claude_cli_credentials.unlink()
        self.laptop.store_login("codex", self.auth)
        self.caught("codex's Codex sign-in 2", "Codex's auth.json")

    def test_the_memory_of_a_session(self):
        self.laptop.store_login("claude_cli", self.login)
        session = self.laptop.session()
        self.two.keychains.replace(self.laptop.keychain, {})
        self.caught("the memory of a terminal session")
        session.end()
        self.two.check()

    def test_the_record_of_a_switch(self):
        doc = {"changes": [], "keychain_changes": [{"before": json.dumps(self.login)}]}
        for status, usable in (("prepared", True), ("conflict", True), ("verifying", True), ("complete", False),
                               ("rolled_back", False), ("kept", False)):
            with self.subTest(status=status):
                self.laptop.plant("transaction-" + "cd" * 16, {**doc, "status": status})
                self.caught(f"the record of a switch ({status})") if usable else self.two.check()

    def test_a_file_a_switch_replaced_is_found_inside_its_record(self):
        auth = self.laptop.paths.codex_home / "auth.json"
        self.laptop.store_login("codex", self.auth)
        FileTransaction(self.laptop.engine.vault, [auth.parent]).write(auth, None)
        self.assertFalse(auth.exists())
        self.caught("the record of a switch (prepared)")            # its bytes are in there as base64

    def test_sign_in_folders_and_stashes(self):
        data = self.laptop.paths.data_dir
        for path, words in (("work/login-ab/auth.json", "a Codex sign-in folder"),
                            ("work/probe-ab/auth.json", "a Codex helper's folder"),
                            ("cli-enroll/ab/.credentials.json", "a sign-in folder")):
            with self.subTest(path=path):
                (data / path).parent.mkdir(parents=True)
                (data / path).write_bytes(json_bytes(self.login if "cli" in path else self.auth))
                self.caught(words)
                (data / path).unlink()
        self.two.keychains.put_item(self.laptop.keychain, credstore.service_name(data / "cli-enroll" / "ab"), "casey",
                                    json_bytes(self.login))
        self.caught("a sign-in's own keychain item")
        self.two.keychains.replace(self.laptop.keychain, {})

    def test_stashes(self):
        for name in ("cli-stash-" + "ab" * 16, "codex-stash-" + "ab" * 16):
            with self.subTest(name=name):
                self.laptop.plant(name, {"before": None, "result": self.login if "cli" in name else self.auth})
                self.caught("Laptop: the record " + name[:20])
                (self.laptop.paths.data_dir / "vault" / (name + ".dpapi")).unlink()

    def test_what_is_under_way_or_put_away_is_not_usable(self):
        for name in ("link-out-", "link-in-", "link-retired-", "quarantine-"):
            self.laptop.plant(name + "cd" * 16, {"record": self.main.record(self.work)})
        self.two.check()

    def test_used_up_logins_do_not_count(self):
        self.laptop.store_login("claude_cli", self.login)
        (line, login), = self.two.authority.found(self.login)
        line.newest += 1
        self.two.check()


class MacTests(RigTestCase):
    """Crashes, restarts, the keychain, time, and folders put back."""

    def setUp(self):
        self.one = self.rig()
        self.main = self.one.mac("Main")
        self.work, self.home = self.main.add("claude_cli", WORK, live=True), self.main.add("claude_cli", HOME)
        self.main.tick()

    def test_a_crash_leaves_what_was_on_the_disk_at_that_step(self):
        with self.main.crash(after="keychain:" + ITEM) as crash:
            self.main.use(self.home)
        self.assertEqual((crash.fired, self.main.engine), ("keychain:" + ITEM, None))
        self.assertEqual(self.main.live(), self.home.identity)      # written, and its record says it is not finished
        self.assertIn("the record of a switch (prepared)", " ".join(map(str, self.main.copies())))
        self.main.start()
        self.assertEqual(len(self.main.engine.recovery), 1)
        self.main.tick()                                            # the real recovery puts the first account back
        self.assertEqual((self.main.live(), self.main.engine.recovery), (self.work.identity, []))

    def test_a_step_that_never_comes(self):
        with self.assertRaisesRegex(AssertionError, "never came to that step(?s:.*)Main: provider:ask"):
            with self.main.crash(after="vault:link-out-*"):
                self.main.renew(self.home)

    def test_before_a_step_and_a_condition(self):
        with self.main.crash(before="keychain:" + ITEM):
            self.main.use(self.home)
        self.assertEqual(self.main.live(), self.work.identity)
        self.main.start()
        self.main.tick()
        with self.main.crash(when=lambda: self.main.live() == self.home.identity) as crash:
            self.main.use(self.home)
        self.assertEqual(crash.fired, "keychain:" + ITEM)

    def test_something_else_happens_at_a_step(self):
        session = self.main.session()
        answers = []
        self.main.at(after="provider:answer", do=lambda: answers.append(session.renew()))
        self.main.use(self.home)
        self.assertEqual(answers, ["busy"])                         # AccountDeck held Claude Code's locks just then

    def test_a_locked_keychain(self):
        self.main.lock()
        self.assertIsNotNone(self.main.record(self.work))           # the vault key is already read
        with self.assertRaises(DeckError):
            self.main.engine.cli.adapter.current()
        self.main.restart()
        with self.assertRaises(DeckError):
            self.main.record(self.work)
        self.main.unlock()
        self.assertIsNotNone(self.main.record(self.work))

    def test_folders_put_back(self):
        self.main.engine.store.backup()
        before = self.main.copy()
        self.main.renew(self.home)
        self.main.session().renew()
        self.main.tick()
        item = self.main.item()
        self.main.stop()
        after = self.main.copy()
        self.main.put_back(before, "data")
        self.main.start()
        self.assertEqual(self.numbers(self.home), [1])
        self.assertEqual(self.main.item(), item)                    # the keychain and Claude Code's login stay
        self.main.stop()
        self.main.put_back(after, "whole")
        self.main.put_back(before, "database")
        self.main.start()
        self.assertEqual(self.numbers(self.home), [1, 2])
        self.main.stop()
        self.main.put_back(before, "whole")
        self.main.start()
        self.assertNotEqual(self.main.item(), item)
        self.main.stop()
        self.main.damage_database()
        self.main.start()                                           # AccountDeck's own code puts its backup back
        self.assertEqual(self.main.account(self.home)["label"], "home")
        self.assertTrue(list((self.main.paths.data_dir / "backups").glob("damaged-*")))

    def numbers(self, who):
        return sorted({one.login for one in self.main.copies() if one.sign_in is who and one.kind == "record"})

    def test_time_is_the_tests(self):
        laptop = self.one.mac("Laptop")
        laptop.sleep()
        laptop.skew = 30.0
        before = self.main.clock(), self.main.monotonic(), laptop.monotonic()
        self.one.pass_time(600)
        self.assertEqual((self.main.clock() - before[0], self.main.monotonic() - before[1]), (600, 600))
        self.assertEqual((laptop.monotonic() - before[2], laptop.clock() - self.main.clock()), (0, 30))
        self.assertFalse(laptop.tick())
        laptop.wake()
        self.assertTrue(laptop.tick())


class SessionTests(RigTestCase):
    """Running programs: what AccountDeck sees of them, and what they do with a login they remember."""

    def setUp(self):
        self.one = self.rig()
        self.main = self.one.mac("Main")
        self.work, self.home = self.main.add("claude_cli", WORK, live=True), self.main.add("claude_cli", HOME)

    def test_what_accountdeck_sees_of_each_kind(self):
        seen = {"terminal": "claude_foreign", "vscode": "claude_foreign", "unknown": "claude_unknown",
                "desktop": "claude_code", "codex": "codex_tui", "codex-daemon": "codex_daemon",
                "codex-server": "codex_app_server_child", "codex-app": "codex_desktop", "npm": None, "sdk": None}
        for kind, shown in seen.items():
            with self.subTest(kind=kind):
                session = self.main.session(kind)
                rows = [row.kind for row in self.main.processes.snapshot() if row.pid == session.process.pid]
                if shown is not None:
                    self.assertEqual(rows, [shown])
                register = self.main.paths.claude_sessions / f"{session.process.pid}.json"
                self.assertEqual(register.exists(), kind in ("terminal", "npm", "sdk", "vscode", "desktop"))
                self.assertEqual(session.login is None, kind == "desktop" or session.provider == "codex")
                session.end()
                self.assertFalse(register.exists())
                self.assertEqual([row for row in self.main.processes.snapshot() if row.pid == session.process.pid], [])
        session = self.main.session("npm")
        session.end(clean=False)
        self.assertTrue((self.main.paths.claude_sessions / f"{session.process.pid}.json").exists())

    def test_a_session_renews_with_what_it_remembers(self):
        session = self.main.session()
        self.assertEqual(session.renew(), "saved")
        self.main.tick()
        self.main.use(self.home)
        self.assertEqual(session.renew(), "kept")                   # another login is stored by now
        self.assertEqual(self.main.live(), self.home.identity)
        self.assertEqual([str(one) for one in self.main.copies() if one.sign_in is self.work and one.works],
                         [f"Main: the memory of {session} (login {self.work.newest})"])
        session.write_back()
        self.assertEqual(self.main.live(), self.work.identity)
        session.look()
        session.end()

    def test_a_session_that_writes_back_a_login_that_was_given_away(self):
        """The first review's way to two copies: Main gave the account away, and a session there still remembers it."""
        laptop = self.one.mac("Laptop")
        session = self.main.session()
        self.main.use(self.home)
        record, key = self.main.record(self.work), self.main.account(self.work)["id"]
        session_login, session.login = session.login, None          # passed over, as a check that can't see it would
        self.main.engine.store.update(key, owner="moved")
        self.main.engine.vault.remove(key)
        laptop.engine.cli.save(record, source="enrollment")
        self.one.check()
        session.login = session_login
        with self.assertRaisesRegex(AssertionError, "can be used on two Macs(?s:.*)the memory of a terminal session"):
            self.one.check()
        session.write_back()
        with self.assertRaisesRegex(AssertionError, "Main: Claude Code's keychain item"):
            self.one.check()
        with self.assertRaisesRegex(AssertionError, r"a terminal session \(pid \d+\) on Main used login \d of work's"):
            session.renew()
        self.one.authority.faults.clear()


if __name__ == "__main__":
    unittest.main()
