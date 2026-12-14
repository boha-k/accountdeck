"""install.sh and uninstall.sh stop by themselves when only a part of them runs. Each sets LABEL at its top, and the
first statement of each main stops the script with exit status 2 unless LABEL holds the name the top assigns. A piece
of the file that starts below its top, such as a range of its lines piped into a shell (on 2026-12-14 one ran
install.sh's main against a real install), stops there, before any trap, read or write.

Python reads both scripts as text here, and nothing here starts a shell. This test and the guard as it reads show that
a part stops; tools/upgrade_test.sh, which runs both scripts whole, shows that the whole goes on."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent
MAIN = "\nmain() {\n"
ASSIGNMENT = re.compile(r"LABEL=([A-Za-z0-9._-]+)(?:[ \t]+#.*)?")        # `LABEL=name`, with a comment or without
# One statement of builtins only: LABEL against a name, or else the script's own name and why on stderr, and exit 2.
# The message is single-quoted, so nothing in it is expanded.
GUARD = re.compile(r"    \[ \"\$\{LABEL:-\}\" = (?P<name>[A-Za-z0-9._-]+) \] \|\| "
                   r"\{ printf '%s\\n' '(?P<script>[a-z]+\.sh): [^']+' >&2; exit 2; \}")


def top_label(text):
    """The name a script assigns to LABEL above its main: its one line `LABEL=name` there."""
    names = [found[1] for found in map(ASSIGNMENT.fullmatch, text.partition(MAIN)[0].split("\n")) if found]
    if len(names) != 1:
        raise ValueError(f"LABEL is assigned {len(names)} times above main, not once")
    return names[0]


def guard(text):
    """The name and the script's name in the guard that is main's first statement (its first line that is neither
    empty nor a comment), or None when that statement is no such guard."""
    if text.count(MAIN) != 1:
        raise ValueError("the script has no line `main() {`, or more than one")
    first = next(line for line in text.partition(MAIN)[2].split("\n")
                 if line.strip() and not line.lstrip().startswith("#"))
    found = GUARD.fullmatch(first)
    return (found["name"], found["script"]) if found else None


class TheGuardTests(unittest.TestCase):
    def test_main_begins_with_the_guard_on_the_name_the_top_assigns(self):
        for script in ("install.sh", "uninstall.sh"):
            with self.subTest(script):
                text = (ROOT / script).read_text(encoding="utf-8")
                label = top_label(text)
                self.assertEqual(guard(text), (label, script))
                # What would make it no guard: another statement first, another name, another way out.
                first, second, _ = text.partition(MAIN)[2].split("\n", 2)
                for broken in (text.replace(MAIN + first + "\n" + second, MAIN + second + "\n" + first),
                               text.replace(f" = {label} ]", " = local.accountdeck ]"),
                               text.replace("; exit 2; }", "; exit 1; }")):
                    self.assertNotEqual(broken, text)
                    self.assertNotEqual(guard(broken), (top_label(broken), script))


if __name__ == "__main__":
    unittest.main()
