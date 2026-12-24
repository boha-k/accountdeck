"""Open AccountDeck 2, run its local service, or run the synthetic demo (PLAN §8.1).

    run.py [--app] [--no-browser]   the app (what AccountDeck 2.app and its LaunchAgent run): open the
                                    dashboard of the running service, or become the service with the
                                    menu bar item in this process
    run.py --serve                  the service without the menu bar (development, a terminal session)
    run.py --demo [SCENARIO]        synthetic accounts in a temporary folder (safe mode)
    run.py --set-autostart on|off   open AccountDeck 2 at login (a LaunchAgent)
    run.py --import-from-pc BUNDLE --passphrase-file FILE
    run.py --move-status            the PC-to-Mac import, through the running service
    run.py --doctor [--json]        is it healthy, and does it fit the Claude Code just installed? (read-only;
                                    exit 0 healthy, 1 problems)
    run.py --version                the version and the build install.sh stamped

Linked Macs, through the running service (a secret comes from stdin, never from the arguments):
    run.py --link-setup --relay URL | --folder DIR    make this Mac the Main Mac (the relay's setup token from stdin)
    run.py --link-invite            on the Main Mac: an invite for another Mac, printed here only
    run.py --link-confirm           on the Main Mac: the code the new Mac shows
    run.py --link-remove NAME       on the Main Mac: remove that Linked Mac, after its plan
    run.py --link-stop              on the Main Mac: stop linking, after its plan
    run.py --link-accept            on the Main Mac, also after Stop Linking: use the accounts another Mac added
    run.py --link-join [--folder DIR]   link this Mac to a Main Mac (the invite from stdin): shows the code to type
                                    there, then what linking does here, and asks
    run.py --link-merge             on a Linked Mac: that review again, when the terminal of --link-join was closed
    run.py --link-unlink            on a Linked Mac: unlink it
    run.py --link-status            the link as JSON, nothing secret
"""
from __future__ import annotations

import argparse
from datetime import datetime
import errno
import getpass
import http.cookiejar
import importlib
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent
STARTUP_WAIT = 30.0        # a starting copy may wait on a Keychain prompt before it serves
KILLED_EXIT = 128 + signal.SIGTERM     # after a SIGTERM, as a shell names it: launchd restarts on any exit but 0
PORT_WAIT = 20.0           # a busy port is tried this long: it may belong to a copy that is going away
# Loopback requests must never be routed through a system or environment proxy.
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="run.py", description="AccountDeck 2 local dashboard")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--app", action="store_true",
                      help="open the running app, or become it (menu bar + service); the default")
    mode.add_argument("--serve", action="store_true", help="run the service without the menu bar item")
    mode.add_argument("--demo", nargs="?", const="typical", metavar="SCENARIO",
                      help="run the demo with synthetic accounts only (default scenario: typical)")
    mode.add_argument("--set-autostart", choices=("on", "off"), help="open AccountDeck 2 when you log in")
    mode.add_argument("--import-from-pc", type=Path, metavar="BUNDLE",
                      help="preview and import a bundle from the PC through the running service")
    mode.add_argument("--move-status", action="store_true", help="print the import status from the running service")
    mode.add_argument("--doctor", action="store_true", help="the read-only health report; exit 0 healthy, 1 problems")
    mode.add_argument("--version", action="store_true", help="print the version and build")
    mode.add_argument("--link-setup", action="store_true",
                      help="make this Mac the Main Mac, with --relay URL (its setup token from stdin) or --folder DIR")
    mode.add_argument("--link-invite", action="store_true", help="on the Main Mac: an invite for another Mac")
    mode.add_argument("--link-confirm", action="store_true", help="on the Main Mac: the code the new Mac shows, from stdin")
    mode.add_argument("--link-remove", metavar="NAME", help="on the Main Mac: remove that Linked Mac, after its plan")
    mode.add_argument("--link-stop", action="store_true", help="on the Main Mac: stop linking, after its plan")
    mode.add_argument("--link-accept", action="store_true",
                      help="on the Main Mac, also after Stop Linking: use the accounts another Mac added, one by one")
    mode.add_argument("--link-join", action="store_true",
                      help="link this Mac to a Main Mac: the invite from stdin, then the code to type there")
    mode.add_argument("--link-merge", action="store_true", help="on a Linked Mac: review what linking does here")
    mode.add_argument("--link-unlink", action="store_true", help="on a Linked Mac: unlink it")
    mode.add_argument("--link-status", action="store_true", help="the link as JSON, nothing secret")
    parser.add_argument("--relay", metavar="URL", help="with --link-setup: your relay's address")
    parser.add_argument("--folder", type=Path, metavar="DIR",
                        help="with --link-setup or --link-join: the shared folder, where it is on this Mac")
    parser.add_argument("--json", action="store_true", help="with --doctor: the report as JSON")
    parser.add_argument("--synthetic-root", type=Path, metavar="DIR",
                        help="with --doctor, in safe mode only: report on this synthetic home (tools/check.sh)")
    parser.add_argument("--passphrase-file", type=Path, metavar="FILE",
                        help="read the bundle passphrase from this file (never printed)")
    parser.add_argument("--now", type=_iso_time, metavar="ISO", help="demo clock start, e.g. 2026-09-29T15:00:00")
    parser.add_argument("--no-browser", action="store_true", help="do not open the dashboard")
    parser.add_argument("--data", type=Path,
                        help="data folder (default: ~/Library/Application Support/AccountDeck2)")
    parser.add_argument("--port", type=_port, help="port (default 53157; the demo picks a free port)")
    args = parser.parse_args(argv)
    if args.now is not None and args.demo is None:
        parser.error("--now works only with --demo")
    if (args.import_from_pc is not None) != (args.passphrase_file is not None):
        parser.error("--import-from-pc and --passphrase-file go together")
    if (args.json or args.synthetic_root is not None) and not args.doctor:
        parser.error("--json and --synthetic-root work only with --doctor")
    if args.relay is not None and not args.link_setup:
        parser.error("--relay works only with --link-setup")
    if args.folder is not None and not (args.link_setup or args.link_join):
        parser.error("--folder works only with --link-setup or --link-join")
    if args.link_setup and (args.relay is None) == (args.folder is None):
        parser.error("--link-setup takes --relay URL or --folder DIR")
    return args


def _iso_time(text: str) -> float:
    try:
        return datetime.fromisoformat(text.strip()).timestamp()
    except ValueError:
        raise argparse.ArgumentTypeError("use an ISO-8601 time such as 2026-09-29T15:00:00") from None


def _port(text: str) -> int:
    if not text.isdigit() or int(text) > 65535:
        raise argparse.ArgumentTypeError("use a port number from 0 to 65535")
    return int(text)


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.demo is not None:
        return run_demo(args)
    if args.doctor:
        return run_doctor(args)
    if args.version:
        from accountdeck import BUILD, __version__, build_text
        print(f"AccountDeck 2 {__version__} ({build_text(BUILD)})")
        return 0
    from accountdeck.config import Paths, SafetyViolation
    from accountdeck.core import DatabaseDamaged
    paths = None
    try:
        if args.set_autostart:
            return set_autostart(args.set_autostart == "on")
        paths = Paths.live(args.data)
        if args.import_from_pc is not None or args.move_status:
            return run_move_cli(args, paths)
        if link_command(args):
            return run_link_cli(args, paths)
        if args.serve:
            serve(paths, args.port)
            return 0
        return run_app(paths, port=args.port, open_browser=not args.no_browser)
    except SafetyViolation as exc:
        print(f"AccountDeck 2 is in safe mode: {exc} Only --demo runs here.", file=sys.stderr)
        return 3
    except DatabaseDamaged as exc:      # --serve; the app says so itself (`run_app`)
        report_database_damaged(paths, exc)
        return 1
    except Exception as exc:
        report_startup_failure(paths, exc)
        return 1


def run_doctor(args) -> int:
    """`--doctor [--json]`: accountdeck/doctor.py's report; exit 0 healthy, 1 problems. Outside main()'s handler,
    which would write startup-error.txt: this mode leaves nothing behind, not even .pyc files. In safe mode only
    a synthetic home is looked at."""
    sys.dont_write_bytecode = True
    from accountdeck import doctor
    from accountdeck.config import Paths, SafetyViolation
    try:
        paths = Paths.synthetic(args.synthetic_root) if args.synthetic_root else Paths.live(args.data)
        report = doctor.run(paths)
    except SafetyViolation as exc:
        print(f"AccountDeck 2 is in safe mode: {exc} Only --doctor --synthetic-root runs here.", file=sys.stderr)
        return 3
    except Exception as exc:
        print(f"The doctor could not finish: {type(exc).__name__}.", file=sys.stderr)
        return 1
    print(json.dumps(doctor.public(report), ensure_ascii=False, indent=2) if args.json else doctor.text(report))
    return 0 if report["ok"] else 1


def read_runtime(data: Path) -> dict:
    try:
        runtime = json.loads((Path(data) / "runtime.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return runtime if isinstance(runtime, dict) else {}


def dashboard_address(runtime: dict) -> str:
    """The dashboard URL with its session token. Opened through webbrowser or NSWorkspace, never put in argv."""
    return f"http://127.0.0.1:{runtime['port']}/#token={runtime['token']}"


def healthy(runtime: dict) -> bool:
    from accountdeck.config import safe_mode
    try:
        if runtime.get("app") != "accountdeck2" or runtime.get("host") != "127.0.0.1":
            return False
        if safe_mode():   # refused here too: tests and demos never contact the live service (PLAN §4.1)
            return False
        with _LOCAL.open(f"http://127.0.0.1:{int(runtime['port'])}/_health", timeout=1) as response:
            return json.load(response).get("app") == "accountdeck2"
    except Exception:
        return False


# ---- the import from the PC, through the running service ----

class MoveCLIError(Exception):
    """A fixed, non-secret reason suitable for terminal output."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class MoveClient:
    """Only the already-running loopback service; no engine, launcher, or provider access."""

    def __init__(self, paths):
        from accountdeck.config import SafetyViolation, safe_mode
        from accountdeck.procs import is_test_owned_path
        if safe_mode() and (paths.mode != "synthetic" or not is_test_owned_path(paths.data_dir)):
            raise SafetyViolation("Move commands cannot use live paths in safe mode.")
        runtime = read_runtime(paths.data_dir)
        port = runtime.get("port")
        if (runtime.get("app") != "accountdeck2" or runtime.get("host") != "127.0.0.1"
                or type(port) is not int or not 1 <= port <= 65535 or not runtime.get("token")):
            raise MoveCLIError("The service is not running for this data folder. Open AccountDeck 2 first.")
        if safe_mode() and (port == 53157 or runtime.get("mode") != "demo"):
            raise SafetyViolation("Move tests may contact only a synthetic service on a test port.")
        self.origin = f"http://127.0.0.1:{port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(),
                                                  urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.request("/api/session", {"token": runtime["token"]})

    def request(self, path, body=None):
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers.update({"Content-Type": "application/json", "X-AccountDeck": "1", "Origin": self.origin})
        try:
            with self.opener.open(urllib.request.Request(self.origin + path, data=data, headers=headers),
                                  timeout=660) as response:
                result = json.load(response)
            if not isinstance(result, dict):
                raise ValueError()
            return result
        except urllib.error.HTTPError as exc:
            refused = None if exc.code in (401, 403) else self.refused(exc)
            exc.close()
            if refused is None:
                raise MoveCLIError("The running service refused authentication. Reopen AccountDeck 2.") from None
            raise refused from None
        except (OSError, ValueError):
            raise MoveCLIError("The service did not answer. Check the dashboard before retrying.") from None

    def refused(self, exc):
        """What to say when the service refused a request with HTTPError EXC (not an authentication one)."""
        # Never echo server bodies: errors can contain submitted data.
        return MoveCLIError("The service refused the import. Check the dashboard for details.")

    def action(self, name, body=None):
        return self.request("/api/action", {**(body or {}), "action": name})


def _read_passphrase(path: Path) -> str:
    from accountdeck.config import safe_mode
    from accountdeck.procs import is_test_owned_path
    if safe_mode() and not is_test_owned_path(path):
        raise MoveCLIError("The passphrase file must be inside the synthetic test folder.")
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            passphrase = stream.read(4097).rstrip("\r\n")
        if not passphrase or len(passphrase) > 4096 or "\n" in passphrase or "\r" in passphrase:
            raise ValueError()
    except (OSError, ValueError):
        raise MoveCLIError("Cannot read a single passphrase from the passphrase file.") from None
    return passphrase


def run_move_cli(args, paths) -> int:
    """JSON summaries only; synthetic Paths are an in-process test seam, never a CLI bypass."""
    try:
        client = MoveClient(paths)
        if args.import_from_pc is not None:
            body = {"path": str(args.import_from_pc.resolve()), "passphrase": _read_passphrase(args.passphrase_file)}
            preview = client.action("import-bundle-preview", body).get("preview") or {}
            if preview.get("refused"):
                raise MoveCLIError("Import preview was refused. Check Import from PC in the dashboard.")
            result = client.action("import-bundle", body).get("result") or {}
            if not result.get("complete") or not result.get("code") or result.get("failures"):
                raise MoveCLIError("Import is incomplete; no confirmation code. Check the dashboard.")
            summary = {"code": result["code"], "counts": result["counts"]}
        else:
            imported = client.request("/api/state").get("move_import") or {}
            summary = {"deferred": (imported.get("deferred") or {}).get("count", 0), "on_pc": imported.get("on_pc", 0)}
        print(json.dumps(summary, ensure_ascii=True))
        return 0
    except MoveCLIError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (KeyError, TypeError):
        print("The service returned an incomplete import result. Check the dashboard.", file=sys.stderr)
        return 1


# ---- linked Macs, through the running service (SPEC §8.4, "Command line") ----

LINK_COMMANDS = ("link_setup", "link_invite", "link_confirm", "link_remove", "link_stop", "link_accept", "link_join",
                 "link_merge", "link_unlink", "link_status")
LINK_POLL = 1.0                 # --link-join asks the service this often how the join goes
JOIN_WAIT = 20 * 60             # an invite works for 15 minutes: the join is watched a little longer
LINK_APPS = {"claude_cli": "Claude Code", "codex": "Codex"}


class LinkRefused(MoveCLIError):
    """A link action that the service refused, in its own words (fixed sentences, which its window shows too), with
    its code (`confirm_required`, `not_found`, …)."""

    def __init__(self, text, code=None):
        super().__init__(text)
        self.code = code


class LinkClient(MoveClient):
    """MoveClient for the `--link-*` commands. A refused action says the service's own sentence. Whatever this command
    sent as a secret is taken out of that sentence first, should one ever quote it."""

    def __init__(self, paths):
        self.secrets = []
        super().__init__(paths)

    def refused(self, exc):
        try:
            body = json.loads(exc.read(65536) or b"{}")
        except (OSError, ValueError):
            body = None
        text = body.get("error") if isinstance(body, dict) else None
        if not isinstance(text, str) or not text.strip():
            return MoveCLIError("AccountDeck refused it. Its window says why.")
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, "…")
        return LinkRefused(text, body.get("code") if isinstance(body.get("code"), str) else None)

    def emails(self):
        """Each account's e-mail by its id, as the state has it: None where its provider gave none."""
        state = self.request("/api/state")
        return {a["id"]: a.get("email") for a in state.get("accounts") or () if isinstance(a, dict) and "id" in a}

    def link(self):
        """(the state's link block, each account's label by its id)."""
        state = self.request("/api/state")
        labels = {a["id"]: a["label"] for a in state.get("accounts") or () if isinstance(a, dict) and "id" in a}
        return state["link"], labels


def link_command(args):
    """The `--link-*` command that ARGS name, as its attribute (`link_join`), or None."""
    return next((name for name in LINK_COMMANDS if getattr(args, name, None) not in (None, False)), None)


def run_link_cli(args, paths) -> int:
    """The `--link-*` commands. Each one uses the running service through /api/action, as --import-from-pc does. A
    secret (the relay's setup token, an invite, a code) comes from stdin, never from the arguments, and the only one
    ever printed is the invite that --link-invite makes, on this terminal. --link-merge, --link-remove, --link-stop and
    --link-unlink show what they do and ask first. Exit 0 when it is done, 1 when it was refused or not confirmed."""
    command = globals()["_" + link_command(args)]
    try:
        return command(LinkClient(paths), args)
    except MoveCLIError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nNothing was changed.", file=sys.stderr)
        return 1
    except (KeyError, TypeError, StopIteration):
        print("AccountDeck answered in a way this command doesn't know. Check its window.", file=sys.stderr)
        return 1


def _ask(prompt, *, secret=False):
    """One line from stdin, never from the arguments; the prompt goes to stderr. In a terminal a secret isn't shown as
    it is typed or pasted."""
    if secret and sys.stdin.isatty():
        return getpass.getpass(prompt).strip()
    print(prompt, end="", file=sys.stderr, flush=True)
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.strip()


def _yes(question):
    """Yes to QUESTION, typed on stdin; anything else is no."""
    return _ask(f"{question} [y/N] ").lower() in ("y", "yes")


def _not_done():
    print("Nothing was changed.", file=sys.stderr)
    return 1


def _names(labels):
    """'A', 'A and B', 'A, B and C'."""
    labels = list(labels)
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


def _say_each(rows, one, many, **words):
    """ONE about the single account of ROWS ({label}), MANY about several, nothing about none."""
    labels = [row["label"] for row in rows]
    if not labels:
        return []
    return [one.format(label=labels[0], **words) if len(labels) == 1 else many.format(names=_names(labels), **words)]


def _whose(rows, emails):
    """Accounts another Mac added ({account}), by the e-mail their provider gave (EMAILS, by account id), never by a
    label, which that Mac chose; those not named yet are counted. The window's `whose` (SPEC §0A A21)."""
    known = [email for row in rows if (email := row.get("email") or emails.get(row["account"]))]
    rest = len(rows) - len(known)
    if rest:
        known.append(("one more account" if rest == 1 else f"{rest} more accounts") if known else
                     ("an account" if rest == 1 else f"{rest} accounts"))
    return _names(known)


def _lost(mac, rows):
    """What the owner can do at each provider if MAC is lost while it has the accounts ROWS ({label, provider}): each
    app in its own sentence, Claude's first, as the window says it (SPEC §0A A20)."""
    claude = sum(row["provider"] == "claude_cli" for row in rows)
    codex = sum(row["provider"] == "codex" for row in rows)
    lines = []
    if claude:
        lines.append(f"If {mac} is lost, also end {'that session' if claude == 1 else 'those sessions'} in your Claude "
                     "account settings.")
    if codex:
        lines.append(f"If {mac} is lost, ChatGPT can’t end just {'that sign-in' if codex == 1 else 'those sign-ins'}. "
                     "Logging out of all devices in your ChatGPT account settings is the closest, and OpenAI doesn’t "
                     "say whether that reaches Codex.")
    return lines


def _main_only(link):
    """Refuses, in the service's words, a command for the Main Mac on any other."""
    from accountdeck.link import pairing, words
    if link["role"] == "linked":
        raise LinkRefused(words.do_this_on(link["main"]["name"]), "unsupported")
    if link["role"] != "main":
        raise LinkRefused(pairing.NOT_MAIN, "unsupported")


def _linked_only(link):
    """Refuses, in the service's words, a command for a Linked Mac on any other."""
    from accountdeck.link import words
    if link["role"] != "linked":
        raise LinkRefused(words.ON_A_LINKED_MAC if link["role"] == "main" else words.NOT_LINKED, "unsupported")


def _copied_from(link):
    """The Mac this AccountDeck was copied from, as the notice `copied` names it, or None."""
    return next((notice["args"].get("mac") for notice in link["notice"] if notice["kind"] == "copied"), None)


def _link_status(client, args):
    link, labels = client.link()
    print(json.dumps({"role": link["role"], "this_mac": (link.get("this_mac") or {}).get("name"),
                      "macs": [{"name": mac["name"], "state": mac["state"],
                                "holds": [labels.get(held["account"]) or held["account"] for held in mac["holds"]]}
                               for mac in link["macs"]],
                      "moves": len(link["moves"]), "connection": link["connection"]["state"]}, ensure_ascii=True))
    return 0


def _link_setup(client, args):
    from accountdeck.link import pairing
    link, _ = client.link()
    if link["connection"]["state"] == "copied":
        raise LinkRefused(pairing.IS_A_COPY.format(mac=_copied_from(link) or "another Mac"), "unsupported")
    if link["role"] != "standalone":
        raise LinkRefused(pairing.IS_SET_UP if link["role"] == "main" else pairing.IS_LINKED, "unsupported")
    if args.relay is not None:
        token = _ask("Setup token (made when you deployed the relay; used once and never stored): ", secret=True)
        client.secrets.append(token)
        body = {"carrier": {"kind": "relay", "url": args.relay}, "setup_token": token}
    else:
        body = {"carrier": {"kind": "folder", "path": str(args.folder.expanduser().absolute())}}
    client.action("link-setup", body)
    print("Linking is set up, and this Mac is the Main Mac. To add a Mac, run run.py --link-invite.")
    return 0


def _link_invite(client, args):
    link, _ = client.link()
    _main_only(link)
    answer = client.action("link-invite")
    print(answer["text"], flush=True)       # the invite alone on its line: a secret, so only this terminal shows it
    until = time.strftime("%H:%M", time.localtime(answer["expires_at"]))
    print("On the other Mac, run run.py --link-join and paste this invite, or paste it in AccountDeck there: Settings › "
          f"Macs › Link to a Main Mac. It works once, until {until}. Then run run.py --link-confirm here and type the "
          "code that Mac shows.", file=sys.stderr)
    return 0


def _link_confirm(client, args):
    from accountdeck.link import pairing
    link, _ = client.link()
    _main_only(link)
    invite = link["invite"]
    if invite is None:
        raise LinkRefused(pairing.NO_INVITE, "not_found")
    if invite["state"] != "code_needed":
        raise LinkRefused(invite["text"], "invalid")
    mac = invite["joiner"]
    print(f"{mac or 'The other Mac'} will show this deck and can act on it: switch these terminals, use limit resets, "
          "rename, remove, change settings. It can also use one Claude Code and one Codex account from it at a time.")
    code = _ask(f"Type the code {mac or 'the other Mac'} shows: ")
    client.secrets.append(code)
    answer = client.action("link-confirm", {"code": code})
    if answer["ok"]:
        print(f"Linked {mac or 'the other Mac'}. Nothing changes on it until what linking does is reviewed there.")
        return 0
    left = answer["tries_left"]
    if left:
        print(f"That code doesn’t match. {left} {'try' if left == 1 else 'tries'} left: run run.py --link-confirm again.",
              file=sys.stderr)
    else:       # the invite is burned: the state says how
        print((client.link()[0]["invite"] or {}).get("text") or "Too many wrong codes. Make a new invite.",
              file=sys.stderr)
    return 1


def _link_remove(client, args):
    link, _ = client.link()
    _main_only(link)
    wanted = args.link_remove.strip()
    linked = [mac for mac in link["macs"] if mac["role"] == "linked"]
    mac = next((mac for mac in linked if mac["name"].casefold() == wanted.casefold()), None)
    if mac is None:
        raise LinkRefused(f"No Linked Mac is called {wanted}. " + (
            f"The Linked Macs are {_names([one['name'] for one in linked])}." if linked else "No Mac is linked."),
            "not_found")
    plan = client.action("link-remove-plan", {"mac": mac["ref"]})["plan"]
    name = mac["name"]
    moving = [move for move in link["moves"] if move["ref"] in plan["moves"] and move["to"] == mac["ref"]]
    lines = [f"{name} will no longer show or change this deck."]
    if (link.get("setup") or {}).get("carrier") == "folder":       # no app can take a shared folder away from a Mac
        lines[0] += f" Also stop sharing the link’s folder with {name}."        # (SPEC §0A A41 point 4)
    lines += _say_each(plan["holds"], "{label} is on {mac} now and can’t come back by itself. Here it will show Sign In "
                       "Again.", "{names} are on {mac} now and can’t come back by themselves. Here they will show Sign "
                       "In Again.", mac=name)
    lines += [f"{move['label']} was on its way to {name}. Here it will show Sign In Again." for move in moving]
    if plan["lately"]:      # "also" only after a sentence about another of its accounts (SPEC §0A A45 point 3)
        also = " also" if plan["holds"] or moving else ""
        lines.append(f"In the last 30 days {name}{also} had {_names([row['label'] for row in plan['lately']])}.")
    # A Claude Code sign-in that comes back because this Mac has no record of lending it: that Mac may still have it,
    # so the advice for a lost Mac names it too (§0A A41 point 2). The window's words, in the window's order.
    lines += _say_each(plan["back"], "{label} comes back to this Mac. This Mac has no record of lending it to {mac}; "
                       "if {mac} has it, it keeps working there.", "{names} come back to this Mac. This Mac has no "
                       "record of lending them to {mac}; if {mac} has them, they keep working there.", mac=name)
    lines += _lost(name, [*plan["holds"], *moving, *plan["lately"], *plan["back"]])
    # Last, as in the window: what that Mac added. What you haven't accepted goes with it, what you accepted stays (SPEC
    # §0A A18 point 1 g), each by its e-mail.
    if brought := plan.get("brought") or []:
        emails = client.emails()
        go = [row for row in brought if row.get("accepted") is not True]
        stay = [row for row in brought if row.get("accepted") is True]
        if go:
            lines.append(f"What {name} added and you haven’t accepted goes with it: {_whose(go, emails)}.")
        if stay:
            lines.append(f"What {name} added and you accepted stays here: {_whose(stay, emails)}.")
    print("\n".join(lines), flush=True)
    if not _yes(f"Remove {name}?"):
        return _not_done()
    client.action("link-remove", {"mac": mac["ref"], "plan_id": plan["plan_id"]})
    print(f"Removed {name}.")
    return 0


def _link_stop(client, args):
    link, _ = client.link()
    _main_only(link)
    plan = client.action("link-stop-plan")["plan"]
    me, names = link["this_mac"]["name"], {mac["ref"]: mac["name"] for mac in link["macs"]}
    # After what each Mac holds, as in the window: what was on its way to a Linked Mac, and what another Mac added that
    # goes on waiting here (SPEC §0A A21 point 3), by its e-mail.
    moving = [f"{move['label']} was on its way to {names.get(move['to'], 'a Linked Mac')}. Here it will show Sign In "
              "Again." for move in link["moves"] if move["ref"] in plan["moves"] and move["kind"] == "lend"]
    waits = plan.get("waiting") or []
    waiting = [f"What another Mac added and you haven’t accepted goes on waiting here: "
               f"{_whose(waits, client.emails())}."] if waits else []
    if plan["macs"]:            # Linked Macs are left only when the relay has deleted the link
        lines = [f"The relay has deleted this link. {me} works on its own again, and every account it has stays here."]
        left = [names.get(entry["mac"], "a Linked Mac") for entry in plan["macs"]]
        for mac, entry in zip(left, plan["macs"]):
            lines += _say_each(entry["holds"], "{label} is on {mac} and can’t come back by itself. Here it will show "
                               "Sign In Again.", "{names} are on {mac} and can’t come back by themselves. Here they "
                               "will show Sign In Again.", mac=mac)
            lines += _lost(mac, entry["holds"])
        lines += moving + waiting
        lines.append(f"The relay can’t tell {left[0]}. Choose Unlink there." if len(left) == 1 else
                     f"The relay can’t tell {_names(left)}. Choose Unlink on each of them.")
    else:       # what becomes of the link at its carrier, no further than the app can know it (SPEC §0A A41 point 4)
        folder = link["setup"]["carrier"] == "folder"
        there = ("The link’s files stay in the shared folder. You can delete them." if folder
                 else "The link is deleted from the relay if it can be reached.")
        lines = [f"No Linked Mac is left. {me} works on its own again. Every account stays here. {there}", *moving,
                 *waiting]
    print("\n".join(lines), flush=True)
    if not _yes("Stop linking?"):
        return _not_done()
    client.action("link-stop", {"plan_id": plan["plan_id"]})
    print(f"Linking has stopped. {me} works on its own again.")
    return 0


def _link_accept(client, args):
    state = client.request("/api/state")
    if state["link"]["role"] == "linked":       # it waits on the Mac that keeps it, also once the link has ended (A21)
        _main_only(state["link"])
    added = [item for item in state["needs"]["items"] if item["kind"] == "added"]
    if not added:
        print("No account that another Mac added waits here.")
        return 0
    for item in added:
        about, accept = item["args"], next(button for button in item["actions"] if button["id"] == "accept")
        # By the e-mail the provider gave, else "an account", as the window says: never by its label, which a Linked
        # Mac can change (SPEC §0A A21).
        mac, email = about.get("mac"), about.get("email")
        print(f"{mac or 'Another Mac'} added {email or 'an account'} ({LINK_APPS.get(item['provider'], item['provider'])}). "
              "This Mac doesn’t use it until you accept it here.", flush=True)
        if _yes(f"Use {email or 'it'} here?"):
            client.action("link-accept", accept["args"])
            print(f"{email or 'It'} is an account like any other here now.")
        else:
            gone = f"remove {mac}: run.py --link-remove \"{mac}\"" if mac else "remove it in AccountDeck"
            print(f"{email or 'It'} still waits. If you don’t know it, {gone}.", file=sys.stderr)
    return 0


def _link_join(client, args):
    from accountdeck.link import pairing
    link, _ = client.link()
    if link["role"] != "standalone":
        raise LinkRefused(pairing.IS_MAIN if link["role"] == "main" else pairing.IS_LINKED, "unsupported")
    if link["connection"]["state"] == "copied":         # the sheet's three sentences, before anything is sent
        mac = _copied_from(link)
        print(f"The sign-ins that came with the copy stay off on this Mac. They keep working on {mac}. If {mac} is gone, "
              "cancel and choose Use Them Here." if mac else "The sign-ins that came with the copy stay off on this "
              "Mac. They keep working on the other Mac. If it’s gone, cancel and choose Use Them Here.", flush=True)
        if not _yes("Link this Mac to a Main Mac?"):
            return _not_done()
    invite = _ask("Paste the invite from the Main Mac (made there by run.py --link-invite, or in Settings › Macs › "
                  "Add a Mac): ", secret=True)
    client.secrets.append(invite)
    body = {"invite": invite}
    if args.folder is not None:
        body["folder"] = str(args.folder.expanduser().absolute())
    try:
        client.action("link-join", body)
    except LinkRefused as exc:
        if exc.code == "not_found" and args.folder is None:        # the invite uses a shared folder
            raise LinkRefused(f"{exc} Run run.py --link-join --folder DIR with that folder.", exc.code) from None
        raise
    try:
        _watch_join(client)
    except KeyboardInterrupt:
        print("\nThe join goes on in AccountDeck. run.py --link-status shows how it is, and run.py --link-merge reviews "
              "what linking does once this Mac is linked.", file=sys.stderr)
        return 130
    return _review_when_ready(client)


def _watch_join(client):
    """Follows `link.join` until it is done or failed (SPEC §4.7): prints the code once it is to be typed on the Main
    Mac. That the Main Mac wasn't the right one shows only after the code: then the join fails here."""
    shown, ends = None, time.monotonic() + JOIN_WAIT
    while True:
        link, _ = client.link()
        join = link.get("join")
        if join is None:
            if link["role"] == "linked":
                return                                  # done, and its join block is gone already
            raise LinkRefused("The join was cancelled.", "not_found")
        if join["state"] == "failed":
            raise LinkRefused(join["text"], "failed")
        if join["state"] == "done":
            print(join["text"], flush=True)
            return
        if join["state"] == "show_code" and join["code"] != shown:
            shown = join["code"]
            print(f"{join['text']}: {shown}", flush=True)
        if time.monotonic() >= ends:
            raise LinkRefused("The Main Mac hasn’t answered. The join goes on in AccountDeck: run.py --link-status shows "
                              "how it is.", "network")
        time.sleep(LINK_POLL)


def _review_when_ready(client):
    """The review of what linking does here, once the Main Mac's deck has come (SPEC §7.4, §0A A8)."""
    ends = time.monotonic() + JOIN_WAIT
    while True:
        link, _ = client.link()
        merge = link.get("merge")
        if merge is None or merge["state"] in ("running", "done"):
            return 0                    # nothing to review here, or it was confirmed in the window
        if merge["state"] == "ready":
            return _review(client, link)
        if time.monotonic() >= ends:
            raise LinkRefused("This Mac is linked, but the Main Mac’s deck hasn’t come yet. Review what linking does "
                              "with run.py --link-merge once it has.", "network")
        time.sleep(LINK_POLL)


def _link_merge(client, args):
    link, _ = client.link()
    _linked_only(link)
    return _review(client, link)


def _review(client, link):
    """What linking does with this Mac's own sign-ins, shown and asked about; only this Mac confirms it."""
    plan = client.action("link-merge-plan")["plan"]
    main = link["main"]["name"]
    deck = (link.get("merge") or {}).get("deck")
    changed = [row["text"] for row in plan["rows"] if row.get("changed")]       # confirmed once, and asked again
    lines = ["Something changed since you confirmed. This is what linking does now:", *changed] if changed else [
        "Nothing has changed yet. This is what linking does:"]
    if deck and not changed:
        lines.append(f"{main}’s deck replaces this Mac’s list: {deck.get('claude_cli', 0)} Claude Code and "
                     f"{deck.get('codex', 0)} Codex accounts.")
    lines += [row["text"] for row in plan["rows"] if not row.get("changed")]
    if not changed:
        lines.append("Claude Desktop and Antigravity on this Mac stay as they are.")
    print("\n".join(lines), flush=True)
    if not _yes(f"Continue linking to {main}?" if changed else f"Link this Mac to {main}?"):
        print("Nothing was changed. Review it again with run.py --link-merge, or in AccountDeck’s window.",
              file=sys.stderr)
        return 1
    client.action("link-merge", {"plan_id": plan["plan_id"]})
    print("Confirmed. What linking does here goes ahead as shown.")
    return 0


def _link_unlink(client, args):
    link, labels = client.link()
    _linked_only(link)
    main = link["main"]["name"]
    this = next(mac for mac in link["macs"] if mac["this"])
    held = [{"label": labels.get(one["account"]) or one["account"]} for one in this["holds"] if one["account"]]
    lines = [f"This Mac stops showing {main}’s deck and works on its own again."]
    lines += _say_each(held, "{label} goes back to {main} first.", "{names} go back to {main} first.", main=main)
    lines += _say_each(held, "If {main} can’t be reached, this Mac keeps {label} as its own account. It is still the "
                       "only sign-in; {main} shows {label} as Sign In Again.", "If {main} can’t be reached, this Mac "
                       "keeps {names} as its own accounts. They are still the only sign-ins; {main} shows them as Sign "
                       "In Again.", main=main)
    lines += ["Any sign-ins put away when you linked come back to this Mac.", "Nothing else is deleted."]
    print("\n".join(lines), flush=True)
    if not _yes(f"Unlink from {main}?"):
        return _not_done()
    try:
        client.action("link-unlink")
    except LinkRefused as exc:
        if exc.code != "confirm_required":
            raise
        print(str(exc), file=sys.stderr)                # it can't reach the Main Mac
        if not _yes("Unlink anyway?"):
            return _not_done()
        client.action("link-unlink", {"anyway": True})
    print(f"Unlinking from {main}. run.py --link-status shows when it is done.")
    return 0


# ---- the app and the service ----

def run_app(paths, *, port=None, open_browser=True, make_app=None) -> int:
    """App mode, what the app bundle and its LaunchAgent run. A healthy service for this data folder already
    runs: open its dashboard (unless --no-browser) and exit 0. Otherwise this process becomes the service: HTTP
    server and engine on background threads, AppKit and the menu bar on the main thread, the dashboard opened
    once it serves. Quit (menu bar, dashboard, /api/stop, SIGINT) shuts it down in serve()'s order and exits 0. A
    SIGTERM, which another program's `pkill` can send by mistake, does the same and then starts it again
    (`start_again`): nobody asked for a Quit. When another copy holds the service lock it is still starting: wait for
    it, then open its dashboard. A damaged database with no backup stops the start with a dialog and exits 0, so
    launchd does not start it over and over."""
    from accountdeck.config import SafetyViolation, safe_mode
    from accountdeck.core import DatabaseDamaged
    if safe_mode():
        raise SafetyViolation("The app is not started in safe mode.")
    trim_output_log()
    runtime = read_runtime(paths.data_dir)
    if not healthy(runtime):
        app = (make_app or make_mac_app)()
        try:
            started = serve(paths, port, app=app, open_browser=open_browser)
        except DatabaseDamaged as exc:
            report_database_damaged(paths, exc)
            tell_database_damaged(app, exc)
            return 0
        if started:
            return start_again() if app.killed else 0
        deadline = time.monotonic() + STARTUP_WAIT
        runtime = read_runtime(paths.data_dir)
        while not healthy(runtime):
            if time.monotonic() > deadline:
                raise RuntimeError("AccountDeck 2 did not start in time.")
            time.sleep(0.2)
            runtime = read_runtime(paths.data_dir)
    if open_browser:
        webbrowser.open(dashboard_address(runtime))    # Python pipes the URL to osascript on stdin
    return 0


def start_again() -> int:
    """After a SIGTERM: the exit code for launchd, which restarts its own copy on any but 0. A copy opened from Finder
    or Spotlight has nobody to restart it: it leaves its place to launchd's, or, when AccountDeck doesn't open at login,
    replaces itself."""
    from accountdeck.platform.autostart_mac import LABEL, hand_over
    if os.environ.get("XPC_SERVICE_NAME") == LABEL:
        return KILLED_EXIT
    if hand_over():
        return 0
    os.execv(sys.executable, [*sys.orig_argv, *(["--no-browser"] if "--no-browser" not in sys.orig_argv else [])])


def trim_output_log() -> None:
    from accountdeck.platform.autostart_mac import LABEL, trim_log
    if os.environ.get("XPC_SERVICE_NAME") == LABEL:
        trim_log(sys.stdout.fileno())


def make_mac_app():
    """The AppKit application object; built here, on the main thread."""
    from accountdeck.platform.appkit import MacApp
    return MacApp()


def serve_app(server, app) -> None:
    """Serves HTTP on a background thread while AppKit runs on this (the main) thread. Whichever ends first
    ends the other: the run loop when the server stops (/api/stop), the server when the run loop stops (Quit in
    the menu bar, SIGTERM, SIGINT). `app.killed`: a SIGTERM ended it, and no Quit was under way."""
    def stopped(number, _frame):
        if number == signal.SIGTERM and not app.stopped:
            app.killed = True
        app.stop()

    def http():
        try:
            server.serve_forever(poll_interval=0.5)
        finally:
            app.stop()
    thread = threading.Thread(target=http, name="ad2-http", daemon=True)
    previous = {number: signal.signal(number, stopped) for number in (signal.SIGTERM, signal.SIGINT)}
    thread.start()
    try:
        app.run()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        server.shutdown()
        thread.join(5.0)


def serve(paths, port=None, *, app=None, open_browser=False) -> bool | None:
    """The live service (PLAN §2.2-2.3, §8.1). A second instance on the same data folder returns None at once;
    one that cannot take the machine-wide owner lock runs read-only (§9.1). With `app` (app mode) the menu bar
    item shows and AppKit keeps the main thread (`serve_app`); `open_browser` then opens the dashboard once the
    server is up. Shutdown order: menu bar, engine (operations, scheduler), server, runtime.json, owner lock."""
    from accountdeck import __version__, diagnostics
    from accountdeck.config import env_log_level, env_port, owner_lock_path
    from accountdeck.core import DatabaseDamaged, OwnerLock
    from accountdeck.engine import build_engine
    from accountdeck.platform.facts_mac import secure_directory
    data = paths.data_dir
    secure_directory(data)
    service = OwnerLock(data / "service.lock")
    if not service.acquire():
        return None
    owner = OwnerLock(owner_lock_path(paths))
    try:
        try:
            owner.acquire()
        except OSError:
            pass                                    # not held: the engine runs read-only
        diagnostics.setup(paths, env_log_level() or "info")
        engine = build_engine(paths, owner_lock=owner)
        start_watchdog(engine, app)
        server = menubar = None
        try:
            server, moved = bind_server(engine, port if port is not None else env_port())
            runtime = {"app": "accountdeck2", "version": __version__, "host": "127.0.0.1", "port": server.server_port,
                       "token": server.token, "pid": os.getpid(), "started": time.time(), "mode": "live"}
            _write_json_atomic(data / "runtime.json", runtime)
            (data / "startup-error.txt").unlink(missing_ok=True)
            diagnostics.log("startup", version=__version__, port=server.server_port, mode="live",
                            owner_lock=owner.held, menubar=app is not None)
            if app is None:
                engine.announce(moved=moved)
                try:
                    server.serve_forever(poll_interval=0.5)
                except KeyboardInterrupt:
                    pass
                return True
            menubar = start_menubar(engine, app)        # the app's own window on the world: always shown here
            engine.attach_tray(menubar)
            engine.announce(moved=moved)                # after the notifier started: it delivers only what is newer
            app.on_system_quit = lambda: _system_quit(data)
            repair_autostart()
            if open_browser:
                if menubar is not None:
                    menubar.open_dashboard()            # in the app's own window, or the browser
                else:
                    app.open_url(dashboard_address(runtime))
            serve_app(server, app)
            return True
        finally:
            killed = app is not None and app.killed
            if killed and engine.watchdog is not None:
                engine.watchdog.quit_exit = KILLED_EXIT     # also when a stuck thread holds up the end
            stop_menubar(menubar)
            engine.stop()
            if server is not None:
                server.server_close()
            (data / "runtime.json").unlink(missing_ok=True)
            diagnostics.log("shutdown", **({"reason": "signal"} if killed else {}))
    except DatabaseDamaged:
        diagnostics.log("db.unusable", lvl="error")
        raise
    finally:
        diagnostics.close()
        owner.release()
        service.release()


def bind_server(engine, wanted):
    """(the server, None), or (the server, (`wanted`, the port it got)) when another port had to do: the menu bar, the
    app window and a second launch all find the service by runtime.json. A port that stays busy for PORT_WAIT is
    someone else's. What a restart leaves in TIME_WAIT does not count as busy (server.Server)."""
    from accountdeck import diagnostics
    from accountdeck.config import DEFAULT_PORT
    from accountdeck.server import Server
    wanted = DEFAULT_PORT if wanted is None else wanted
    deadline = time.monotonic() + PORT_WAIT
    while True:
        try:
            return Server(("127.0.0.1", wanted), engine), None
        except OSError as exc:
            why = exc.errno
        if why != errno.EADDRINUSE or time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    server = Server(("127.0.0.1", 0), engine)
    diagnostics.log("server.port_fallback", "warning", wanted=wanted, port=server.server_port, errno=why)
    return server, (wanted, server.server_port)


def start_watchdog(engine, app) -> None:
    """engine.Watchdog, not in safe mode. Exiting restarts only a copy launchd started; an app opened from Finder or
    Spotlight has nobody to restart it, so that one replaces itself in place (the kernel frees its port and locks)."""
    from accountdeck.config import safe_mode
    from accountdeck.platform.autostart_mac import LABEL
    if safe_mode():
        return
    engine.start_watchdog(relaunch=(lambda: os.execv(sys.executable, sys.orig_argv))
                          if app is not None and os.environ.get("XPC_SERVICE_NAME") != LABEL else None)


def report_database_damaged(paths, exc) -> None:
    """Its message is fixed text written to be read, unlike report_startup_failure's exceptions."""
    if paths is not None and paths.mode == "live":
        try:
            (paths.data_dir / "startup-error.txt").write_text(str(exc), encoding="utf-8")
        except OSError:
            pass
    print(str(exc), file=sys.stderr)


def tell_database_damaged(app, exc) -> None:
    """A notification, then a dialog: this copy has no menu bar item or dashboard to say it with."""
    from accountdeck import diagnostics
    try:
        from accountdeck.platform import notify_mac, statusbar_mac
        sink = notify_mac.make_sink(app)
        if sink is not None:
            sink.show(exc.TITLE, str(exc), "service", "critical")
        statusbar_mac.show_critical(app, exc.TITLE, str(exc))
    except Exception as exc2:
        diagnostics.log_exception("db.unusable_not_shown", exc2)


def _system_quit(data: Path) -> None:
    """macOS ends the app now (log out, restart, shut down): leave no runtime.json behind and flush the log.
    Everything else is crash-safe (the owner lock dies with the process; operations recover on next start)."""
    from accountdeck import diagnostics
    try:
        (data / "runtime.json").unlink(missing_ok=True)
        diagnostics.log("shutdown", reason="system")
        diagnostics.close()
    except Exception:
        pass


def start_menubar(engine, app):
    """The menu bar item (platform/statusbar_mac.py); the service runs on without it."""
    from accountdeck import diagnostics
    try:
        from accountdeck.platform import statusbar_mac
        return statusbar_mac.start(engine, app=app)
    except Exception as exc:
        diagnostics.log_exception("menubar.unavailable", exc)
        return None


def stop_menubar(handle) -> None:
    """Stops the menu bar first on shutdown; a failure there never skips the rest of the shutdown."""
    from accountdeck import diagnostics
    if handle is None:
        return
    try:
        handle.stop()
    except Exception as exc:
        diagnostics.log_exception("menubar.stop_failed", exc)


def repair_autostart() -> None:
    """A registered LaunchAgent that names a moved app is rewritten; any failure is only logged."""
    from accountdeck import diagnostics
    from accountdeck.config import safe_mode
    if safe_mode():
        return
    try:
        from accountdeck import autostart
        autostart.repair()
    except Exception as exc:
        diagnostics.log("autostart.repair_failed", error_type=type(exc).__name__, code=getattr(exc, "code", None))


def set_autostart(enabled: bool) -> int:
    """The LaunchAgent that opens AccountDeck 2 at login. A refusal (`blocked`: not written; `unsupported`:
    not installed) is printed with its reason."""
    from accountdeck import autostart
    from accountdeck.config import SafetyViolation, safe_mode
    from accountdeck.core import DeckError
    if safe_mode():
        raise SafetyViolation("Start at login is not changed in safe mode.")
    try:
        status = autostart.set_enabled(enabled)
    except DeckError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if enabled and status.approved is False:
        print("AccountDeck 2 is set to open at login, but macOS has it switched off in System Settings › General "
              "› Login Items. Switch it on there.")
    else:
        print("AccountDeck 2 will open when you log in to this Mac." if enabled
              else "AccountDeck 2 will no longer open when you log in to this Mac.")
    return 0


# ---- the demo ----

def run_demo(args) -> int:
    """Serves synthetic accounts from a temporary folder; safe mode forbids every real process, file and port
    for this process and its children (PLAN §11.4)."""
    os.environ["ACCOUNTDECK_SAFE_MODE"] = "1"
    os.environ["ACCOUNTDECK_DEMO"] = "1"
    demo = importlib.import_module("accountdeck.demo")
    from accountdeck import diagnostics
    from accountdeck.server import Server
    root = Path(tempfile.mkdtemp(prefix="accountdeck2-demo-"))
    try:
        engine = demo.build_demo(root, args.demo, now=args.now)
        server = None
        try:
            server = Server(("127.0.0.1", args.port or 0), engine)
            # The token only opens this synthetic demo, so printing the URL is safe.
            url = f"http://127.0.0.1:{server.server_port}/#token={server.token}"
            print(f"AccountDeck 2 demo ({args.demo}, synthetic data only): {url}", flush=True)
            print("Press Ctrl+C to stop.", flush=True)
            if not args.no_browser:
                webbrowser.open(url)
            try:
                server.serve_forever(poll_interval=0.5)
            except KeyboardInterrupt:
                pass
        finally:
            engine.stop()
            if server is not None:
                server.server_close()
    finally:
        diagnostics.close()
        shutil.rmtree(root, ignore_errors=True)
    return 0


def report_startup_failure(paths, exc: Exception) -> None:
    # Only the exception class is stored: messages can carry provider data or paths.
    message = f"AccountDeck 2 could not start: {type(exc).__name__}. Run run.py in a terminal for details."
    if paths is not None and paths.mode == "live":
        try:
            paths.data_dir.mkdir(parents=True, exist_ok=True)
            (paths.data_dir / "startup-error.txt").write_text(message, encoding="utf-8")
        except OSError:
            pass
    print(message, file=sys.stderr)


def _write_json_atomic(path: Path, value: dict) -> None:
    handle, name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
