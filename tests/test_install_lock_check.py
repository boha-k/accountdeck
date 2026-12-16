"""tools/upgrade/lock_check.py, the one place where a shell runs text taken out of install.sh: the installer's lock
functions, under tools/upgrade_test.sh's hermetic wrapper only. Its guards are tested here, and nothing here starts a
shell: the text it takes must be function definitions only, a statement put between two of the functions stops it
before a script is written, and outside the hermetic wrapper it stops before it reads install.sh."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "install.sh"
_SPEC = importlib.util.spec_from_file_location("lock_check", ROOT / "tools" / "upgrade" / "lock_check.py")
lock_check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lock_check)


def hermetic_environ(test) -> dict:
    """What tools/upgrade_test.sh's hermetic wrapper sets, for a test folder TEST, written as the wrapper writes it."""
    return {"HOME": f"{test}/home", "TMPDIR": f"{test}/tmp", "UPGRADE_STUB_PIDS": f"{test}/pids",
            "PATH": f"{test}/fakes:/usr/bin:/bin", "ACCOUNTDECK_SAFE_MODE": "1"}


class TheTextItTakesTests(unittest.TestCase):
    def setUp(self):
        self.source = INSTALL.read_text(encoding="utf-8")

    def changed(self, old, new):
        """install.sh with OLD, which it holds once, made NEW."""
        self.assertEqual(self.source.count(old), 1, old)
        return self.source.replace(old, new)

    def test_the_lock_functions_are_function_definitions_only(self):
        excerpt = lock_check.lock_functions(self.source)
        self.assertEqual(lock_check.function_definitions_only(excerpt), ["take_lock", "lock_holder_runs"])
        self.assertTrue(excerpt.startswith("take_lock() {"))
        self.assertIn(lock_check.LOCKF, excerpt)
        for fallback in (False, True):
            script = lock_check.lock_script(self.source, fallback=fallback)
            self.assertTrue(script.startswith("set -euo pipefail\ndie() {"))
            self.assertEqual(lock_check.LOCKF in script, not fallback)

    def test_a_statement_between_two_functions_stops_it(self):
        for statement in ("touch planted", "    touch planted", "PLANTED=1", "touch planted   # a comment"):
            with self.subTest(statement=statement):
                source = self.changed("\nlock_holder_runs() {", f"\n{statement}\nlock_holder_runs() {{")
                with self.assertRaisesRegex(ValueError, "is no function, and would run when the script starts"):
                    lock_check.lock_script(source)
                with self.assertRaisesRegex(ValueError, statement.strip()[:13]):
                    lock_check.lock_functions(source)

    def test_comments_and_empty_lines_between_functions_are_no_statement(self):
        source = self.changed("\nlock_holder_runs() {", "\n# a comment\n    # an indented one\n\t\nlock_holder_runs() {")
        self.assertEqual(lock_check.function_definitions_only(lock_check.lock_functions(source)),
                         ["take_lock", "lock_holder_runs"])

    def test_a_statement_at_column_0_inside_a_function_stops_it(self):
        source = self.changed("    local status=64\n", "    local status=64\ntouch planted\n")
        with self.assertRaisesRegex(ValueError, r"stands at column 0 inside take_lock\(\)"):
            lock_check.lock_script(source)

    def test_a_piece_that_runs_past_its_end_stops_it(self):
        cases = {
            "no plan() line": (self.changed("\nplan() {", "\nplan () {"), "no line `plan\\(\\) \\{`"),
            "no take_lock() line": (self.changed("\ntake_lock() {", "\ntake_lock () {"), "no line `take_lock"),
            "an unclosed function": (self.changed("    return 1\n}\n\nplan() {", "    return 1\n\nplan() {"),
                                     r"lock_holder_runs\(\) has no closing brace"),
        }
        for name, (source, error) in cases.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, error):
                lock_check.lock_script(source)

    def test_the_older_macos_case_needs_lockf_to_take_away(self):
        source = self.changed(lock_check.LOCKF, "/usr/bin/lockf -s -t 1 9")
        lock_check.lock_script(source)
        with self.assertRaisesRegex(ValueError, "the older-macOS case would test nothing"):
            lock_check.lock_script(source, fallback=True)


class WhereItRunsTests(unittest.TestCase):
    def setUp(self):
        self.real_home = Path(os.path.expanduser("~"))
        temp = tempfile.TemporaryDirectory(prefix="lock-check-")
        self.addCleanup(temp.cleanup)
        self.test = Path(temp.name)

    def test_only_what_the_hermetic_wrapper_sets(self):
        environ = hermetic_environ(self.test)
        self.assertIsNone(lock_check.not_hermetic(environ, self.real_home))
        doubled = hermetic_environ(f"{self.test.parent}//{self.test.name}")    # mktemp under a TMPDIR that ends in /
        self.assertIsNone(lock_check.not_hermetic(doubled, self.real_home))
        for name, value in (("HOME", str(self.real_home)), ("TMPDIR", "/tmp"), ("UPGRADE_STUB_PIDS", ""),
                            ("UPGRADE_STUB_PIDS", "pids"), ("PATH", "/usr/bin:/bin"), ("ACCOUNTDECK_SAFE_MODE", "0")):
            with self.subTest(name=name, value=value):
                self.assertIsNotNone(lock_check.not_hermetic({**environ, name: value}, self.real_home))
        self.assertIsNotNone(lock_check.not_hermetic({k: v for k, v in environ.items() if k != "HOME"}, self.real_home))
        self.assertIn("own home", lock_check.not_hermetic(environ, self.test / "home"))

    def test_outside_the_wrapper_it_stops_before_it_reads_install_sh(self):
        missing = self.test / "no-install.sh"    # read, it would raise FileNotFoundError instead
        for environ in ({}, {"HOME": str(self.real_home), "PATH": "/usr/bin:/bin", "ACCOUNTDECK_SAFE_MODE": "1"},
                        {**hermetic_environ(self.test), "HOME": str(self.real_home)}):
            with mock.patch.object(lock_check, "check", side_effect=AssertionError("check() ran")), \
                    self.assertRaises(SystemExit) as stopped:
                lock_check.main([str(missing)], environ)
            self.assertIn("runs only under tools/upgrade_test.sh's hermetic wrapper", str(stopped.exception.code))
            self.assertIn("Nothing was run.", str(stopped.exception.code))

    def test_a_statement_between_two_functions_stops_it_before_anything_is_written(self):
        source = INSTALL.read_text(encoding="utf-8").replace("\nlock_holder_runs() {", "\ntouch planted\nlock_holder_runs() {")
        doctored = self.test / "install.sh"
        doctored.write_text(source)
        with mock.patch.object(lock_check, "check", side_effect=AssertionError("check() ran")), \
                self.assertRaises(SystemExit) as stopped:
            lock_check.main([str(doctored)], hermetic_environ(self.test))
        self.assertIn("'touch planted'", str(stopped.exception.code))
        self.assertTrue(str(stopped.exception.code).endswith("Nothing was run."))
        self.assertEqual(sorted(path.name for path in self.test.iterdir()), ["install.sh"])


if __name__ == "__main__":
    unittest.main()
