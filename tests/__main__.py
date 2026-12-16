"""Every test file in a process of its own, several at once: `python -E -s -m tests` in the repository's folder.

tools/check.sh runs this when it is given no unittest arguments; with them it runs `unittest discover` in one process,
as before. It finds the files `unittest discover -s tests -t .` finds (tests/test*.py, and the same in any package
below tests/), so a new test file runs without being listed anywhere. Each runs as `python -m unittest tests.test_x`
with this Python and its flags (-E, -s, -B), this process's environment, and a TMPDIR of its own inside this process's
TMPDIR. As many run at once as the Mac has cores, at most 6, the slowest first. Nothing but the standard library.

It prints a line for each file when it is done (seconds, ok or FAIL, how many tests), then the whole output of each file
that did not pass, then one line with the sums (tests, skipped, expected failures, unexpected successes). What a file
prints when it passes is not shown. It exits 1 when there is no test file or any file did not pass: a failure, an error,
an unexpected success, no test at all, a file that does not import, a process that ended before unittest's summary or
was killed.

Ctrl-C (or a TERM or HUP) goes on to every file still running, each in a process group of its own; what is left of them
10 seconds later is killed, at once on a second Ctrl-C. Then the run's temporary folder goes and this process ends by
the same signal.
"""
import fnmatch
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent                     # the files run from here, as `-m unittest tests.test_x` needs
AT_ONCE = min(6, os.cpu_count() or 1)
# Only the order: these take longest, so they start first and none of them runs alone at the end.
SLOWEST = ("test_link_moves", "test_link_scenarios", "test_link_merge", "test_link_copied", "test_link_recover")
GRACE = 10.0                            # seconds a file that was told to stop has before it is killed
FLAGS = [flag for flag, on in (("-E", sys.flags.ignore_environment), ("-s", sys.flags.no_user_site),
                               ("-B", sys.flags.dont_write_bytecode)) if on]
COLOR = re.compile(r"\x1b\[[0-9;]*m")   # FORCE_COLOR colors unittest's lines even in a file
RAN = re.compile(r"Ran (\d+) tests? in \d+\.\d+s")
STATUS = re.compile(r"(OK|FAILED|NO TESTS RAN)(?: \((.*)\))?")
COUNTS = ("failures", "errors", "skipped", "expected failures", "unexpected successes")
signals = []                            # the signals that came: the first stops the run, a second ends the wait


def short(module):
    return module.removeprefix("tests.")


def test_files():
    """The modules `unittest discover -s tests -t .` loads, by name: test*.py here and in the packages below."""
    found = []
    for folder, subfolders, files in os.walk(TESTS):
        subfolders[:] = sorted(name for name in subfolders if os.path.isfile(os.path.join(folder, name, "__init__.py")))
        package = ".".join(Path(folder).relative_to(ROOT).parts)
        found += [f"{package}.{name[:-3]}" for name in sorted(files)
                  if fnmatch.fnmatchcase(name, "test*.py") and re.fullmatch(r"[_a-z]\w*\.py", name, re.IGNORECASE)]
    order = {name: at for at, name in enumerate(SLOWEST)}
    return sorted(found, key=lambda module: order.get(short(module), len(SLOWEST)))


def summary(text):
    """unittest's closing lines as counts, or None when they are not there: the process ended before them."""
    lines = COLOR.sub("", text).splitlines()
    for at in range(len(lines) - 3, 0, -1):
        ran, status = RAN.fullmatch(lines[at]), STATUS.fullmatch(lines[at + 2])
        if ran and status and lines[at - 1] == "-" * 70 and not lines[at + 1]:
            counts = dict.fromkeys(COUNTS, 0)
            try:
                for item in filter(None, (status[2] or "").split(", ")):
                    key, _, value = item.partition("=")
                    counts[key] = int(value)
            except ValueError:
                return None
            return {"tests": int(ran[1]), "status": status[1], **counts}
    return None


def passed(code, counts):
    return (code == 0 and counts is not None and counts["status"] == "OK"
            and not (counts["failures"] or counts["errors"] or counts["unexpected successes"]))


def signame(number):
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def what(code, counts):
    """How a file ended, in a few words."""
    if counts is None:
        words = ["no unittest summary"]
    else:
        words = [f"{counts['tests']} test{'' if counts['tests'] == 1 else 's'}"]
        words += [f"{key}={counts[key]}" for key in ("failures", "errors", "unexpected successes") if counts[key]]
        words += ["no tests ran"] if counts["status"] == "NO TESTS RAN" else []
    if code < 0:
        words.append(f"killed by {signame(-code)}")
    elif code:
        words.append(f"exit {code}")
    return ", ".join(words)


def start(module, work):
    """A file's process: `python -m unittest tests.test_x` in a session of its own, its output in a log."""
    folder = work / short(module)
    folder.mkdir()
    with open(work / f"{short(module)}.log", "wb") as log:
        return subprocess.Popen([sys.executable, *FLAGS, "-m", "unittest", module], cwd=ROOT, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, env=dict(os.environ, TMPDIR=str(folder)),
                                start_new_session=True)


def tell(process, signum):
    """A signal for a file's process group. Only while its process is not yet collected: until then its number, which is
    also its group's, cannot pass to another process."""
    if process.returncode is None:
        try:
            os.killpg(process.pid, signum)
        except (ProcessLookupError, PermissionError):
            pass


def ended(process):
    """Whether a file's process has ended, without collecting it: what is left of its group can still be told."""
    if process.returncode is not None:
        return True
    if hasattr(os, "waitid"):
        return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    return process.poll() is not None


def stop(running):
    """The first signal goes on to the group of each file still running; what is left GRACE seconds later, or at a
    second signal, is killed."""
    names = ", ".join(short(module) for module, _ in running.values())
    print(f"stopping on {signame(signals[0])}: {len(running)} still running ({names}) get it too; what is left "
          f"{GRACE:.0f} s from now is killed, at once on a second Ctrl-C", file=sys.stderr, flush=True)
    for process in running:
        tell(process, signals[0])
    deadline = time.monotonic() + GRACE
    while len(signals) == 1 and time.monotonic() < deadline and not all(map(ended, running)):
        time.sleep(0.1)
    for process in running:
        tell(process, signal.SIGKILL)
    for process in running:
        process.wait()


def report(files, done, seconds):
    """The whole output of each file that did not pass, then the sums. 1 if a file did not pass."""
    failed = [module for module in files if not passed(*done[module][:2])]
    for module in sorted(failed):
        code, counts, text = done[module]
        print("=" * 70)
        print(f"{short(module)} did not pass ({what(code, counts)}). Its whole output:")
        print(text, end="" if text.endswith("\n") else "\n")
    sums = {key: sum(counts[key] for _, counts, _ in done.values() if counts) for key in ("tests", *COUNTS)}
    shown = ("failures", "errors", *COUNTS[2:]) if failed else COUNTS[2:]
    counted = ", ".join(f"{key}={sums[key]}" for key in shown)
    verdict = f"FAILED ({counted}); did not pass: {', '.join(map(short, failed))}" if failed else f"OK ({counted})"
    print(f"Ran {sums['tests']} tests in {len(files)} files, {seconds:.0f} s with {AT_ONCE} at once: {verdict}",
          flush=True)
    return 1 if failed else 0


def main():
    sys.stdout.reconfigure(errors="backslashreplace")
    files = test_files()
    if not files:
        print(f"FAIL: no test files ({TESTS}/test*.py)", file=sys.stderr)
        return 1
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda signum, frame: signals.append(signum))
    work = Path(tempfile.mkdtemp(prefix="tests-"))
    waiting, running, done = list(files), {}, {}
    print(f"{len(files)} test files, {AT_ONCE} at once", flush=True)
    began = time.monotonic()
    try:
        while (waiting or running) and not signals:
            while waiting and len(running) < AT_ONCE and not signals:
                module = waiting.pop(0)
                running[start(module, work)] = (module, time.monotonic())
            for process in [process for process in running if process.poll() is not None]:
                module, started = running.pop(process)
                text = (work / f"{short(module)}.log").read_bytes().decode("utf-8", "replace")
                done[module] = (process.returncode, summary(text), text)
                print(f"{time.monotonic() - started:7.1f} s  {'ok  ' if passed(*done[module][:2]) else 'FAIL'}  "
                      f"{short(module)}: {what(*done[module][:2])}", flush=True)
            time.sleep(0.1)
        if signals:
            stop(running)
            return 1
        return report(files, done, time.monotonic() - began)
    finally:
        for process in running:
            tell(process, signal.SIGKILL)
            process.wait()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    code = main()
    if signals:                         # end as the signal would have ended it, so that the caller knows
        sys.stdout.flush()
        sys.stderr.flush()
        signal.signal(signals[0], signal.SIG_DFL)
        os.kill(os.getpid(), signals[0])
    sys.exit(code)
