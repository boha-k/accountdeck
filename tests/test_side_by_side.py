"""tests/__main__.py, which tools/check.sh and install.sh run: a false "OK" there would hide every other failure. A copy
of it runs in a temporary folder beside one tiny test file: a file that passes gives 0; a file that fails, one whose
process is killed and one without tests each give 1."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

RUNNER = Path(__file__).resolve().parent / "__main__.py"
PASSES = "import unittest\n\n\nclass Tiny(unittest.TestCase):\n    def test_passes(self):\n        pass\n"
FAILS = {
    "a failure": ("import unittest\n\n\nclass Tiny(unittest.TestCase):\n"
                  "    def test_fails(self):\n        self.fail('here')\n"),
    "killed": ("import os\nimport signal\nimport unittest\n\n\nclass Tiny(unittest.TestCase):\n"
               "    def test_killed(self):\n        os.kill(os.getpid(), signal.SIGKILL)\n"),
    "no tests": "import unittest\n",
}


class SideBySideTests(unittest.TestCase):
    def run_on(self, text):
        """The exit code of a copy of the runner beside one test file with this text, and what it printed."""
        with tempfile.TemporaryDirectory() as folder:
            tests = Path(folder) / "tests"
            tests.mkdir()
            shutil.copyfile(RUNNER, tests / "__main__.py")
            (tests / "__init__.py").write_text("")
            (tests / "test_tiny.py").write_text(text)
            done = subprocess.run([sys.executable, "-E", "-s", "-B", "-m", "tests"], cwd=folder, text=True,
                                  env=dict(os.environ, TMPDIR=folder), stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=60)
            return done.returncode, done.stdout + done.stderr

    def test_a_file_that_passes_gives_0(self):
        code, said = self.run_on(PASSES)
        self.assertEqual(code, 0, said)

    def test_a_file_that_fails_is_killed_or_has_no_tests_gives_1(self):
        for case, text in FAILS.items():
            with self.subTest(case):
                code, said = self.run_on(text)
                self.assertEqual(code, 1, said)
