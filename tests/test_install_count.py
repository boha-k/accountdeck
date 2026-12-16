"""install.sh's count of the saved accounts, before an update and after it (SPEC §3.7): every row and every saved
sign-in must still be there, or the previous version goes back. Linked Macs move sign-ins while the new version starts,
so two changes are no loss: a row whose sign-in another computer has, and that had no record here, may leave the list
(the end of a link takes such rows away), and a record may go when its row changed hands (a sign-in left for another
Mac). The count runs here as install.sh runs it: its own Python, on a data folder, with nothing else of AccountDeck.

Python alone reads that Python out of install.sh, and no shell ever runs any of install.sh's text: a piece of the
installer handed to a shell runs whatever the piece turns out to hold, and on this machine that is the real install."""
import ast
import json
from pathlib import Path
import subprocess
import sys
import unittest

from tests.helpers import SyntheticTestCase

from accountdeck.core import Store, Vault, agy_key
from accountdeck.providers.fake import test_cipher

INSTALL = Path(__file__).resolve().parent.parent / "install.sh"
QUOTE = "'\"'\"'"       # how a single-quoted shell word holds a ': close the quotes, a quoted ', open them again


def single_quoted(text, name):
    """The value of `NAME='…'` in TEXT, a line of its own: the text up to the closing quote, each '"'"' read back as
    one '. Anything else, such as a word that goes on after its closing quote, is an error here, never a guess."""
    head = "\n" + name + "='"
    at = text.index(head) + len(head)
    parts = []
    while True:
        end = text.index("'", at)
        parts.append(text[at:end])
        if text.startswith(QUOTE, end):
            parts.append("'")
            at = end + len(QUOTE)
        elif text.startswith("'\n", end):
            return "".join(parts)
        else:
            raise ValueError(f"{name} goes on after its closing quote: {text[end:end + 40]!r}")


def db_tool():
    """install.sh's DB_TOOL, the Python its census, check and snapshot run."""
    return single_quoted(INSTALL.read_text(encoding="utf-8"), "DB_TOOL")


class ReadingTheToolTests(unittest.TestCase):
    def test_the_quotes_of_the_assignment(self):
        self.assertEqual(single_quoted("x=1\nTOOL='print(1)\nit'\"'\"'s'\ny=2\n", "TOOL"), "print(1)\nit's")
        for broken in ("\nTOOL='print(1)\n", "\nTOOL='print(1)'more\n", "\nTOOL='a'\\''b'\n", "\nOTHER='a'\n"):
            with self.subTest(broken), self.assertRaises(ValueError):
                single_quoted(broken, "TOOL")

    def test_db_tool_is_whole_python_with_its_commands(self):
        source = db_tool()
        compile(source, "install.sh DB_TOOL", "exec")
        strings = {node.value for node in ast.walk(ast.parse(source))
                   if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        self.assertLessEqual({"census", "check", "snapshot"}, strings)
        self.assertTrue(source.rstrip().endswith('raise SystemExit("unknown command " + command)'), source[-200:])


class CountTests(SyntheticTestCase):
    def setUp(self):
        super().setUp()
        self.tool = db_tool()

    def folder(self, name):
        """A data folder with five accounts, counted: two used here, one whose sign-in is on another Mac (no record),
        one that came with a copied Mac (frozen, with its record) and one of Antigravity."""
        self.data, self.work = self.paths.temp_root / name / "data", self.paths.temp_root / name / "work"
        self.work.mkdir(parents=True)
        self.store = Store(self.data)
        self.addCleanup(self.store.close)
        self.vault = Vault(self.data / "vault", protect=test_cipher)
        save = self.store.save_account
        self.lent = save("claude_cli", "c-1", "Lent", "lent@example.test")
        self.kept = save("codex", "x-1", "Kept", "kept@example.test")
        self.elsewhere = save("claude_cli", "c-2", "Elsewhere", "away@example.test", owner="moved")
        self.copied = save("codex", "x-2", "Copied", "copied@example.test", owner="moved")
        self.agy = self.store.agy_add("ada@example.test", saved_at=1.0)
        for key in (self.lent, self.kept, self.copied):
            self.vault.put(key, {"v": 1})
        self.vault.put(agy_key(self.agy), {"v": 1})
        return self.run_tool("census", str(self.work / "before.json"))

    def run_tool(self, *args):
        # The tool works on the folder it is given: only ever this test's own.
        self.assertTrue(self.data.resolve().is_relative_to(self.paths.temp_root.resolve()), self.data)
        done = subprocess.run([sys.executable, "-I", "-B", "-c", self.tool, str(self.data), str(self.work), *args],
                              capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return done.stdout.strip()

    def check(self):
        return self.run_tool("check", str(self.work / "before.json"))

    def test_a_move_inside_the_window_is_no_loss(self):
        self.assertEqual(self.folder("move"),
                         "5 saved accounts (2 Claude Code, 2 Codex, 1 Antigravity, with 4 saved sign-ins)")
        self.assertEqual(json.loads((self.work / "before.json").read_text())["owners"][self.lent], ["claude_cli", "v2"])
        self.assertEqual(self.check(), "ok All 5 saved accounts are still here: 2 Claude Code, 2 Codex, 1 Antigravity, "
                                       "with 4 saved sign-ins.")
        # A lend, as the giver leaves it (§6.3 G2-G5): the row frozen, its record gone to link-out-<move>. And a row
        # that another Mac had and that the end of a link took away (§6.8 U6).
        self.store.update(self.lent, owner="moved")
        self.vault.put("link-out-" + "ab" * 16, self.vault.get(self.lent))
        self.vault.remove(self.lent)
        self.store.remove(self.elsewhere)
        self.assertEqual(self.check(), "ok All 4 saved accounts are still here (1 more, whose sign-in is on another "
                                       "Mac, is no longer listed here): 1 Claude Code, 2 Codex, 1 Antigravity, with 3 "
                                       "saved sign-ins.")

    def test_anything_else_that_goes_is_a_loss(self):
        for what, change, lost in (
                ("a row that was used here", lambda: self.store.remove(self.kept), "lost 1 of 2 Codex accounts"),
                ("a frozen row with its record", lambda: self.store.remove(self.copied), "lost 1 of 2 Codex accounts"),
                ("a record whose row kept its owner", lambda: self.vault.remove(self.kept),
                 "lost 1 saved sign-in record in vault/ ({kept}.dpapi)"),
                ("an Antigravity account", lambda: self.store.agy_remove(self.agy), "lost 1 of 1 Antigravity account")):
            with self.subTest(what):
                self.folder(what.replace(" ", "-"))
                change()
                self.assertEqual(self.check(), lost.format(kept=self.kept))
