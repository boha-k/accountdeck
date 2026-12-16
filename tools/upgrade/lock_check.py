"""Exercise the installer's real lock functions with synthetic files and processes only.

This file is the one place where a shell runs text taken out of install.sh: the eight contenders, the probe of who
holds the kernel lock and the older-macOS fallback are tested nowhere else. A piece of install.sh that ran past its end
once ran the installer's main against a real install (2026-12-14), so this file checks three things itself and stops,
with nothing run, when one does not hold:

1. It runs under tools/upgrade_test.sh's hermetic wrapper: HOME, TMPDIR, the stub pid folder and the logging fakes
   first on PATH all lie in one test folder, and HOME is not this user's home (not_hermetic). Checked before it reads
   install.sh.
2. The text it takes, from the line `take_lock() {` to the line `plan() {` after it, holds function definitions and
   nothing else (function_definitions_only). Checked before a script is written.
3. The processes it starts have a HOME and a TMPDIR of their own in its temporary folder, whatever the caller's are.
"""
import fcntl
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import tempfile

FIRST_LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\(\) \{(?:[ \t]+#.*)?")   # install.sh's `name() {   # what it does`
LOCKF = "/usr/bin/lockf -s -t 0 9"   # lockf's fd form; the older-macOS case takes it away


def not_hermetic(environ, real_home: Path) -> str | None:
    """Why ENVIRON is not one that tools/upgrade_test.sh's hermetic wrapper made, or None when it is: HOME, TMPDIR and
    UPGRADE_STUB_PIDS are home, tmp and pids of one test folder, its fakes come first on PATH, safe mode is on, and
    HOME is not REAL_HOME."""
    pids = environ.get("UPGRADE_STUB_PIDS", "")
    if not pids or not Path(pids).is_absolute():
        return "UPGRADE_STUB_PIDS is not set to a full path"
    test = Path(pids).parent
    for name, place in (("HOME", "home"), ("TMPDIR", "tmp")):
        if Path(environ.get(name) or ".") != test / place:
            return f"{name} is not {test / place}"
    if Path(environ.get("PATH", "").split(":")[0] or ".") != test / "fakes":
        return f"{test / 'fakes'} is not first on PATH"
    if environ.get("ACCOUNTDECK_SAFE_MODE") != "1":
        return "ACCOUNTDECK_SAFE_MODE is not 1"
    if Path(environ["HOME"]).resolve() == real_home.resolve():
        return "HOME is this user's own home"
    return None


def function_definitions_only(excerpt: str) -> list[str]:
    """The names of the functions EXCERPT defines, in order; ValueError for any line that would run as a statement of
    its own when a script holding the excerpt starts.

    The lines are read the way install.sh writes its functions: the first line `name() {` at column 0, the body
    indented, the closing `}` alone at column 0. Outside a function only empty lines and comments may stand; inside
    one, a line is empty, indented, a comment, or that closing brace. This catches a statement put between the
    functions and a piece that runs past its end. It is no shell parser: what is not written that way is refused, never
    guessed at."""
    names: list[str] = []
    inside = None
    for number, line in enumerate(excerpt.split("\n"), 1):
        if inside is not None:
            if line == "}":
                inside = None
            elif line[:1] not in ("", " ", "\t", "#"):
                raise ValueError(f"line {number} of the lock functions stands at column 0 inside {inside}(): "
                                 f"{line[:60]!r}")
        elif not line.strip() or line.lstrip().startswith("#"):
            continue
        elif first := FIRST_LINE.fullmatch(line):
            inside = first.group(1)
            names.append(inside)
        else:
            raise ValueError(f"line {number} of the lock functions is no function, and would run when the script "
                             f"starts: {line[:60]!r}")
    if inside is not None:
        raise ValueError(f"{inside}() has no closing brace before plan() {{")
    if not names:
        raise ValueError("there are no lock functions between take_lock() { and plan() {")
    return names


def lock_functions(source: str) -> str:
    """install.sh's lock functions: its lines from `take_lock() {` up to `plan() {`, once they are found to be function
    definitions only. ValueError when either line is missing or anything else stands between them."""
    start = source.find("\ntake_lock() {")
    end = source.find("\nplan() {", start + 1) if start >= 0 else -1
    if end < 0:
        raise ValueError("install.sh has no line `take_lock() {`, or no line `plan() {` after it")
    excerpt = source[start + 1:end + 1]
    function_definitions_only(excerpt)
    return excerpt


def lock_script(source: str, *, fallback: bool = False) -> str:
    """The script check() runs: a die of its own, the lock functions (lock_functions) and one call of take_lock on the
    lock file named as its argument. FALLBACK takes lockf's fd form away, as on a macOS release without it."""
    functions = lock_functions(source)
    if fallback:
        if LOCKF not in functions:
            raise ValueError(f"the lock functions no longer call `{LOCKF}`, so the older-macOS case would test nothing")
        functions = functions.replace(LOCKF, "(exit 64)")
    return ('set -euo pipefail\n'
            'die() { printf "%s\\n" "$*" >&2; exit 1; }\n'
            + functions + '\nLOCK=$1\ntake_lock\nprintf "acquired\\n"\nread -r done\n')


def check(text: str, folder: Path) -> None:
    folder.mkdir()
    home = folder / "home"
    home.mkdir()
    script = folder / "install.sh"
    script.write_text(text)
    lock = folder / ".install.lock"
    guard = folder / ".install.lock.guard"
    env = {**os.environ, "HOME": str(home), "TMPDIR": str(folder), "ACCOUNTDECK_SAFE_MODE": "1"}

    def start():
        return subprocess.Popen(["/bin/bash", str(script), str(lock)], env=env, cwd=folder,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def refused(process):
        out, err = process.communicate("done\n", timeout=10)
        assert process.returncode == 1 and "another install or update" in err, (out, err)

    # A process can be paused after acquiring the kernel lock but before writing its pid. Stale/empty
    # metadata must never let a contender move that lock away and enter the same update's staging.
    with guard.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for metadata in ("", "99999999\n"):
            lock.write_text(metadata)
            inode = guard.stat().st_ino
            refused(start())
            assert guard.stat().st_ino == inode and lock.read_text() == metadata

    holder = start()
    try:
        assert holder.stdout.readline().strip() == "acquired"
        # Independent kernel user agrees that the bash parent still owns the lock after its helper exits.
        with guard.open("a") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("the helper released the lock before the installer finished")
        contenders = [start() for _ in range(8)]
        try:
            for contender in contenders:
                refused(contender)
        finally:
            for contender in contenders:
                if contender.poll() is None:
                    contender.kill()
                contender.communicate()
    finally:
        holder.kill()   # no EXIT trap: a crashed installer leaves its pid file behind
        holder.communicate(timeout=10)

    successor = start()
    out, err = successor.communicate("done\n", timeout=10)
    assert successor.returncode == 0 and out == "acquired\n", (out, err)


def main(argv: list[str], environ=os.environ) -> None:
    refusal = not_hermetic(environ, Path(pwd.getpwuid(os.getuid()).pw_dir))
    if refusal:
        raise SystemExit(f"lock_check.py runs only under tools/upgrade_test.sh's hermetic wrapper: {refusal}. "
                         "Nothing was run.")
    source = Path(argv[0]).read_text()
    try:
        scripts = {name: lock_script(source, fallback=name == "older-macos") for name in ("native", "older-macos")}
    except ValueError as error:
        raise SystemExit(f"lock_check.py: {error}. Nothing was run.") from None
    with tempfile.TemporaryDirectory(prefix="install-lock-") as temp:
        for name, text in scripts.items():
            check(text, Path(temp) / name)
    print("install lock: contention, empty/stale metadata, crash recovery and older macOS fallback passed")


if __name__ == "__main__":
    main(sys.argv[1:])
