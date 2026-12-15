"""run.py's `--link-*` commands (SPEC §8.4 "Command line", §11 P6), each against a demo service on a free test port,
never 53157. They go through /api/action as the window does, read every secret from stdin, show what they do and ask
before they change anything, and print nothing secret but the invite they were asked for. A join that fails after its
code was shown says why and ends with 1; on a copied Mac the join first says the sheet's three sentences."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error

import tests.helpers  # noqa: F401  (safe mode before accountdeck loads)

import run
from accountdeck import demo, diagnostics, fixtures
from accountdeck.config import Paths
from accountdeck.link import pairing
from accountdeck.server import Server

COPIED = ("The sign-ins that came with the copy stay off on this Mac. They keep working on MacBook Pro. If MacBook Pro "
          "is gone, cancel and choose Use Them Here.")
CODEX_LOST = ("If MacBook Pro is lost, ChatGPT can’t end just that sign-in. Logging out of all devices in your ChatGPT "
              "account settings is the closest, and OpenAI doesn’t say whether that reaches Codex.")


class Planned:
    """A stand-in for the service behind a plan's sheet: this Mac is Mac Studio, the Main Mac, with MacBook Pro linked
    over CARRIER, MOVES under way, and the accounts' EMAILS by id. Each `*-plan` action answers PLAN; `sent` lists the
    actions asked for."""

    def __init__(self, carrier, plan, moves=(), emails=None):
        self.carrier, self.plan, self.moves, self.sent = carrier, plan, list(moves), []
        self.known = dict(emails or {})

    def emails(self):
        return dict(self.known)

    def link(self):
        return {"role": "main", "this_mac": {"name": "Mac Studio"}, "moves": self.moves,
                "setup": {"carrier": self.carrier},
                "macs": [{"role": "main", "name": "Mac Studio", "ref": "mac_1"},
                         {"role": "linked", "name": "MacBook Pro", "ref": "mac_2"}]}, {}

    def action(self, name, body=None):
        self.sent.append(name)
        return {"plan": self.plan} if name.endswith("-plan") else {}


class LinkCommandCase(unittest.TestCase):
    def serve(self, scenario):
        """A demo of SCENARIO served on a free port, and synthetic Paths whose runtime.json names it, as a running
        AccountDeck's does."""
        temp = tempfile.TemporaryDirectory(prefix="ad2-link-cli-")
        self.addCleanup(temp.cleanup)
        self.addCleanup(diagnostics.close)      # the demo's log is in that folder: later tests must not write to it
        self.engine = demo.build_demo(Path(temp.name) / "demo", scenario, fixtures.BASE_NOW, start=False, inline=True)
        self.addCleanup(self.engine.stop)
        server = Server(("127.0.0.1", 0), self.engine)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertNotEqual(server.server_port, 53157)
        self.token = server.token
        self.paths = Paths.synthetic(Path(temp.name) / "mac")
        self.paths.data_dir.mkdir(parents=True, exist_ok=True)
        (self.paths.data_dir / "runtime.json").write_text(json.dumps(
            {"app": "accountdeck2", "host": "127.0.0.1", "port": server.server_port, "token": server.token,
             "mode": "demo"}), encoding="utf-8")
        return self.engine

    def cli(self, *argv, typed=""):
        """run.py ARGV against the demo, TYPED on stdin: (exit code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(typed)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = run.run_link_cli(run.parse_args(list(argv)), self.paths)
        return code, out.getvalue(), err.getvalue()

    def link(self):
        return self.engine.snapshot()["link"]

    def later(self, seconds):
        self.engine.clock.advance(seconds)
        self.engine.tick()

    def assertNothingSecret(self, *texts):
        for text in texts:
            self.assertNotIn(demo.INVITE[:12], text)
            self.assertNotIn(self.token, text)


class StatusAndSetupTests(LinkCommandCase):
    def test_status_says_the_role_the_macs_and_nothing_secret(self):
        for scenario, role, connection in (("link-main", "main", "ok"), ("link-linked", "linked", "ok"),
                                           ("typical", "standalone", "off"), ("link-copied", "standalone", "copied")):
            with self.subTest(scenario):
                self.serve(scenario)
                code, out, err = self.cli("--link-status")
                self.assertEqual((code, err), (0, ""))
                status = json.loads(out)
                self.assertEqual(list(status), ["role", "this_mac", "macs", "moves", "connection"])
                self.assertEqual((status["role"], status["connection"]), (role, connection))
                self.assertNothingSecret(out)
        self.serve("link-main")
        status = json.loads(self.cli("--link-status")[1])
        labels = {a["id"]: a["label"] for a in self.engine.snapshot()["accounts"]}
        pro = next(mac for mac in self.link()["macs"] if mac["name"] == "MacBook Pro")
        self.assertEqual(status["this_mac"], "Mac Studio")
        self.assertEqual(status["macs"][1], {"name": "MacBook Pro", "state": "ok",
                                             "holds": [labels[pro["holds"][0]["account"]]]})
        self.assertEqual(status["moves"], 1)

    def test_set_up_with_the_token_from_stdin_and_not_on_a_copy(self):
        self.serve("typical")
        code, out, err = self.cli("--link-setup", "--relay", "https://relay.example.workers.dev",
                                  typed="the-setup-token\n")
        self.assertEqual(code, 0, err)
        self.assertIn("this Mac is the Main Mac", out)
        self.assertNotIn("the-setup-token", out + err)
        self.assertEqual((self.link()["role"], self.link()["setup"]["carrier"]), ("main", "relay"))
        self.serve("typical")
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(self.cli("--link-setup", "--folder", folder)[0], 0)
        self.assertEqual(self.link()["setup"]["carrier"], "folder")
        self.serve("typical")
        code, _, err = self.cli("--link-setup", "--relay", "https://relay.example.workers.dev/path", typed="token\n")
        self.assertEqual((code, err.split(": ", 1)[-1].strip()), (1, pairing.BAD_RELAY))
        self.serve("link-copied")
        code, out, err = self.cli("--link-setup", "--relay", "https://relay.example.workers.dev", typed="token\n")
        self.assertEqual((code, out, err.strip()), (1, "", pairing.IS_A_COPY.format(mac="MacBook Pro")))
        self.assertEqual(self.link()["role"], "standalone")

    def test_the_arguments_carry_no_secret_and_go_together(self):
        for argv in (["--link-join", demo.INVITE], ["--link-confirm", "7QMK-X4T2"], ["--link-setup"],
                     ["--link-setup", "--relay", "https://r.example", "--folder", "/tmp"], ["--relay", "https://r.example"],
                     ["--folder", "/tmp"], ["--link-status", "--link-join"]):
            with self.subTest(argv[:1]), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                run.parse_args(argv)

    def test_without_a_running_service_it_says_so(self):
        self.serve("link-main")
        (self.paths.data_dir / "runtime.json").unlink()
        self.assertEqual(self.cli("--link-status"), (1, "", "The service is not running for this data folder. Open "
                                                            "AccountDeck 2 first.\n"))


class PairingTests(LinkCommandCase):
    def test_an_invite_is_printed_once_here_and_the_code_is_typed_from_stdin(self):
        self.serve("link-main")
        code, out, err = self.cli("--link-invite")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.splitlines()[0] == demo.INVITE and len(out.splitlines()) == 1)    # never printed by the test
        self.assertIn("It works once, until", err)
        code, _, err = self.cli("--link-confirm", typed="7QMK-X4T2\n")
        self.assertEqual((code, err.strip()), (1, pairing.INVITE_TEXTS["waiting"]))
        self.later(2 * demo.STEP_S + 1)                 # the invite was pasted on another Mac, which shows its code
        joiner = self.link()["invite"]["joiner"]
        code, out, err = self.cli("--link-confirm", typed="AAAA-BBBB\n")
        self.assertEqual(code, 1)
        self.assertIn(f"{joiner} will show this deck and can act on it", out)
        self.assertIn("That code doesn’t match. 4 tries left", err)
        code, out, err = self.cli("--link-confirm", typed="7qmk x4t2\n")
        self.assertEqual(code, 0, err)
        self.assertIn(f"Linked {joiner}.", out)
        self.assertIn(joiner, [mac["name"] for mac in self.link()["macs"]])
        self.assertNotIn("7QMK", out + err)
        self.assertNothingSecret(err)

    def test_confirm_and_invite_are_for_the_main_mac(self):
        self.serve("link-linked")
        self.assertEqual(self.cli("--link-confirm", typed="7QMK-X4T2\n")[2].strip(), "Do this on Mac Studio.")
        self.assertEqual(self.cli("--link-invite")[1:], ("", "Do this on Mac Studio.\n"))
        self.serve("typical")
        self.assertEqual(self.cli("--link-invite")[2].strip(), pairing.NOT_MAIN)

    def test_a_join_shows_its_code_and_one_that_fails_after_it_says_why_and_ends_with_1(self):
        self.serve("typical")
        result, out, err = {}, io.StringIO(), io.StringIO()

        def join():
            result["code"] = run.run_link_cli(run.parse_args(["--link-join"]), self.paths)
        with mock.patch.object(run, "LINK_POLL", 0.02), mock.patch("sys.stdin", io.StringIO(demo.INVITE + "\n")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            thread = threading.Thread(target=join)
            thread.start()
            self.wait_for(lambda: (self.link()["join"] or {}).get("state") == "waiting")
            self.later(demo.STEP_S + 1)                 # the Main Mac answered: this Mac shows the code to type there
            self.wait_for(lambda: fixtures.PAIRING_CODE in out.getvalue())
            self.engine.link.shared.change(lambda world: world.update(join="failed"))   # it didn't know the code
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["code"], 1)
        self.assertEqual(out.getvalue(), f"Enter this code on Mac Studio: {fixtures.PAIRING_CODE}\n")
        self.assertTrue(err.getvalue().endswith(pairing.NOT_PROVEN + "\n"), err.getvalue())
        self.assertNothingSecret(out.getvalue(), err.getvalue())

    def wait_for(self, done, seconds=10):
        ends = time.monotonic() + seconds
        while not done():
            self.assertLess(time.monotonic(), ends, "the join did not get there")
            time.sleep(0.02)

    def test_a_join_that_is_done_shows_the_review_once_the_deck_is_here(self):
        """The demo's join stops at its code (no Main Mac types it), so here a stand-in service answers as the state
        goes: waiting, the code, done, the deck on its way, then the plan."""
        main = {"name": "Mac Studio"}
        joining = [{"role": "standalone", "join": {"state": "waiting", "code": None, "text": "Waiting for Mac Studio…"}},
                   {"role": "standalone", "join": {"state": "show_code", "code": fixtures.PAIRING_CODE,
                                                   "text": "Enter this code on Mac Studio"}},
                   {"role": "linked", "main": main, "join": {"state": "done", "code": None,
                                                             "text": pairing.DONE.format(main="Mac Studio")}},
                   {"role": "linked", "main": main, "join": None, "merge": {"state": "waiting", "deck": None}},
                   {"role": "linked", "main": main, "join": None,
                    "merge": {"state": "ready", "deck": {"claude_cli": 9, "codex": 2}}}]

        class Client:
            sent = []

            def link(self):
                return (joining.pop(0) if len(joining) > 1 else joining[0]), {}

            def action(self, name, body=None):
                self.sent.append(name)
                return {"plan": {"plan_id": "mp_" + "0" * 32, "rows": [{"text": "Alpha is put away here."}]}} \
                    if name == "link-merge-plan" else {}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(run, "LINK_POLL", 0), mock.patch("sys.stdin", io.StringIO("y\n")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            run._watch_join(Client())
            self.assertEqual(run._review_when_ready(Client()), 0)
        self.assertEqual(out.getvalue().splitlines(), [
            f"Enter this code on Mac Studio: {fixtures.PAIRING_CODE}", pairing.DONE.format(main="Mac Studio"),
            "Nothing has changed yet. This is what linking does:",
            "Mac Studio’s deck replaces this Mac’s list: 9 Claude Code and 2 Codex accounts.", "Alpha is put away here.",
            "Claude Desktop and Antigravity on this Mac stay as they are.",
            "Confirmed. What linking does here goes ahead as shown."])
        self.assertEqual(Client.sent, ["link-merge-plan", "link-merge"])

    def test_a_review_that_asks_again_says_what_is_different_first(self):
        """K4 (two-Macs test F4): the first confirm has done its part by then, so "Nothing has changed yet" is wrong."""
        plan = {"plan_id": "mp_" + "0" * 32, "rows": [{"text": "Alpha is put away here.", "changed": False},
                                                      {"text": "Beta goes to Mac Studio.", "changed": True}]}
        client = mock.Mock(action=lambda name, body=None: {"plan": plan} if name == "link-merge-plan" else {})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("y\n")), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            run._review(client, {"main": {"name": "Mac Studio"}, "merge": {"deck": {"claude_cli": 9, "codex": 2}}})
        lead = "Something changed since you confirmed. This is what linking does now:"
        self.assertEqual(out.getvalue().splitlines(), [
            lead, "Beta goes to Mac Studio.", "Alpha is put away here.",
            "Confirmed. What linking does here goes ahead as shown."])
        self.assertIn("Continue linking to Mac Studio?", err.getvalue())
        page = (Path(run.__file__).parent / "accountdeck" / "web" / "js" / "copy.js").read_text(encoding="utf-8")
        for words in (lead, "Nothing has changed yet. This is what linking does:"):     # the window says the same
            self.assertIn(f"'{words}'", page)

    def test_on_a_copied_mac_the_join_says_the_three_sentences_first(self):
        self.serve("link-copied")
        code, out, err = self.cli("--link-join", typed="n\n")
        self.assertEqual((code, out.strip()), (1, COPIED))
        self.assertIn("Nothing was changed.", err)
        self.assertIsNone(self.link()["join"])
        code, out, err = self.cli("--link-join", typed="y\n" + demo.INVITE + "\n")
        self.assertEqual((code, out.strip()), (1, COPIED))
        self.assertTrue(err.endswith("Quit Codex first. It still uses a sign-in that came from MacBook Pro.\n"), err)
        self.assertNothingSecret(out, err)

    def test_a_join_on_a_mac_that_is_linked_or_main_sends_nothing(self):
        self.serve("link-linked")
        self.assertEqual(self.cli("--link-join", typed=demo.INVITE + "\n")[2].strip(), pairing.IS_LINKED)
        self.serve("link-main")
        self.assertEqual(self.cli("--link-join", typed=demo.INVITE + "\n")[2].strip(), pairing.IS_MAIN)


class PlanTests(LinkCommandCase):
    def test_remove_shows_its_plan_asks_and_names_what_the_providers_allow(self):
        self.serve("link-main")
        code, out, err = self.cli("--link-remove", "macbook pro", typed="n\n")
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), [
            "MacBook Pro will no longer show or change this deck.",
            "Beta is on MacBook Pro now and can’t come back by itself. Here it will show Sign In Again.",
            "Codex spare was on its way to MacBook Pro. Here it will show Sign In Again.",
            "In the last 30 days MacBook Pro also had Gamma.",
            "If MacBook Pro is lost, also end those sessions in your Claude account settings.",     # Beta and Gamma
            CODEX_LOST])
        self.assertIn("Nothing was changed.", err)
        self.assertIn("MacBook Pro", [mac["name"] for mac in self.link()["macs"]])
        self.assertEqual(self.cli("--link-remove", "MacBook Pro", typed="y\n")[0], 0)
        self.assertNotIn("MacBook Pro", [mac["name"] for mac in self.link()["macs"]])
        code, _, err = self.cli("--link-remove", "Nowhere")
        self.assertEqual((code, err.strip()), (1, "No Linked Mac is called Nowhere. The Linked Macs are MacBook Air."))

    def test_the_codex_sentence_is_the_one_of_A20(self):
        self.assertEqual(run._lost("MacBook Pro", [{"label": "Codex main", "provider": "codex"}]), [CODEX_LOST])
        both = run._lost("MacBook Pro", [{"label": "B", "provider": "codex"}, {"label": "A", "provider": "claude_cli"},
                                         {"label": "C", "provider": "claude_cli"}])
        self.assertEqual(both[0], "If MacBook Pro is lost, also end those sessions in your Claude account settings.")
        self.assertTrue(both[1].startswith("If MacBook Pro is lost, ChatGPT can’t end just that sign-in."))

    def said(self, command, client, argv):
        """What COMMAND prints before it asks, answered "n": it ends with 1, and the last action was its plan."""
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("n\n")), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(command(client, run.parse_args(argv)), 1)
        self.assertEqual(client.sent[-1][-5:], "-plan")         # asked, refused, nothing done
        return out.getvalue().splitlines()

    def test_remove_and_stop_say_no_more_than_the_app_can_know(self):
        """§0A A41 points 2 and 4, in the window's words (`825dbfa`): a Claude Code sign-in that comes back because this
        Mac has no record of lending it may still be on that Mac, so the advice for a lost Mac names it too; over a
        shared folder Remove asks to stop sharing it; and Stop Linking says only what it can do at the carrier."""
        Client, said = Planned, self.said
        work, home = ({"account": key, "label": key.title(), "provider": "claude_cli"} for key in ("work", "home"))
        plan = {"plan_id": "rp_1", "holds": [], "back": [work], "lately": [], "moves": []}
        self.assertEqual(said(run._link_remove, Client("folder", plan), ["--link-remove", "MacBook Pro"]), [
            ("MacBook Pro will no longer show or change this deck. Also stop sharing the link’s folder with "
             "MacBook Pro."),
            ("Work comes back to this Mac. This Mac has no record of lending it to MacBook Pro; if MacBook Pro has "
             "it, it keeps working there."),
            "If MacBook Pro is lost, also end that session in your Claude account settings."])
        plan = {**plan, "holds": [{"account": "beta", "label": "Beta", "provider": "codex"}], "back": [work, home]}
        self.assertEqual(said(run._link_remove, Client("relay", plan), ["--link-remove", "MacBook Pro"]), [
            "MacBook Pro will no longer show or change this deck.",
            "Beta is on MacBook Pro now and can’t come back by itself. Here it will show Sign In Again.",
            ("Work and Home come back to this Mac. This Mac has no record of lending them to MacBook Pro; if "
             "MacBook Pro has them, they keep working there."),
            "If MacBook Pro is lost, also end those sessions in your Claude account settings.", CODEX_LOST])
        lead = "No Linked Mac is left. Mac Studio works on its own again. Every account stays here."
        for carrier, there in (("relay", "The link is deleted from the relay if it can be reached."),
                               ("folder", "The link’s files stay in the shared folder. You can delete them.")):
            with self.subTest(carrier):
                stop = {"plan_id": "sp_1", "macs": [], "moves": [], "waiting": []}
                self.assertEqual(said(run._link_stop, Client(carrier, stop), ["--link-stop"]), [f"{lead} {there}"])
        # The same words as the window's, so the two can't drift apart unnoticed.
        page = (Path(run.__file__).parent / "accountdeck" / "web" / "js" / "copy.js").read_text(encoding="utf-8")
        for words in ("Also stop sharing the link’s folder with {mac}.",
                      "This Mac has no record of lending it to {mac}; if {mac} has it, it keeps working there.",
                      "This Mac has no record of lending them to {mac}; if {mac} has them, they keep working there.",
                      "No Linked Mac is left. {main} works on its own again. Every account stays here.",
                      "The link is deleted from the relay if it can be reached.",
                      "The link’s files stay in the shared folder. You can delete them."):
            self.assertIn(words, page)

    def test_the_last_30_days_say_also_only_after_another_account(self):
        """§0A A45 point 3 (the re-check's N4): "In the last 30 days {mac} had {names}." where no sentence about an
        account stands before it; "also had" after one, what that Mac holds or what was on its way to it."""
        gamma = {"account": "gamma", "label": "Gamma", "provider": "claude_cli"}
        plan = {"plan_id": "rp_1", "holds": [], "back": [], "lately": [gamma], "moves": []}
        argv = ["--link-remove", "MacBook Pro"]
        self.assertEqual(self.said(run._link_remove, Planned("relay", plan), argv), [
            "MacBook Pro will no longer show or change this deck.",
            "In the last 30 days MacBook Pro had Gamma.",
            "If MacBook Pro is lost, also end that session in your Claude account settings."])
        holds = {**plan, "holds": [{"account": "beta", "label": "Beta", "provider": "codex"}]}
        self.assertEqual(self.said(run._link_remove, Planned("relay", holds), argv)[1:3], [
            "Beta is on MacBook Pro now and can’t come back by itself. Here it will show Sign In Again.",
            "In the last 30 days MacBook Pro also had Gamma."])
        move = {"ref": "mv_1", "label": "Delta", "provider": "claude_cli", "to": "mac_2"}
        moving = Planned("relay", {**plan, "moves": ["mv_1"]}, moves=[move])
        self.assertEqual(self.said(run._link_remove, moving, argv)[1:3], [
            "Delta was on its way to MacBook Pro. Here it will show Sign In Again.",
            "In the last 30 days MacBook Pro also had Gamma."])

    def test_remove_and_stop_say_what_another_mac_added_as_the_window_does(self):
        """What the window says before you confirm, the terminal says too (the lead, on my question after `a04c4e4`):
        Remove what becomes of the accounts that Mac added (`addedGo`, `addedStay`), Stop what goes on waiting
        (`addedWait`) and what was on its way, in the window's words and order. An account another Mac added is named
        by its e-mail, never its label, and counted where its provider gave none (SPEC §0A A18 point 1 g, A21)."""
        argv = ["--link-remove", "MacBook Pro"]
        added = [{"account": "a1", "label": "Mine", "provider": "claude_cli", "accepted": False},
                 {"account": "a2", "label": "Work", "provider": "codex", "accepted": True},
                 {"account": "a3", "label": "Spare", "provider": "codex", "accepted": False}]
        emails = {"a1": "new@example.com", "a2": "kept@example.com"}         # a3's provider gave none yet
        beta = {"account": "beta", "label": "Beta", "provider": "claude_cli"}
        plan = {"plan_id": "rp_1", "holds": [beta], "back": [], "lately": [], "moves": [], "brought": added}
        self.assertEqual(self.said(run._link_remove, Planned("relay", plan, emails=emails), argv), [
            "MacBook Pro will no longer show or change this deck.",
            "Beta is on MacBook Pro now and can’t come back by itself. Here it will show Sign In Again.",
            "If MacBook Pro is lost, also end that session in your Claude account settings.",
            "What MacBook Pro added and you haven’t accepted goes with it: new@example.com and one more account.",
            "What MacBook Pro added and you accepted stays here: kept@example.com."])
        unnamed = {**plan, "holds": [], "brought": [added[2], {**added[2], "account": "a4"}]}
        self.assertEqual(self.said(run._link_remove, Planned("relay", unnamed), argv)[1:], [
            "What MacBook Pro added and you haven’t accepted goes with it: 2 accounts."])
        waiting = [{**added[0], "mac": "mac_2"}, {**added[2], "mac": None}]
        stop = {"plan_id": "sp_1", "macs": [], "moves": [], "waiting": waiting}
        self.assertEqual(self.said(run._link_stop, Planned("folder", stop, emails=emails), ["--link-stop"]), [
            ("No Linked Mac is left. Mac Studio works on its own again. Every account stays here. The link’s files "
             "stay in the shared folder. You can delete them."),
            ("What another Mac added and you haven’t accepted goes on waiting here: new@example.com and one more "
             "account.")])
        delta = {"ref": "mv_1", "kind": "lend", "label": "Delta", "provider": "claude_cli", "to": "mac_2"}
        on_its_way = Planned("relay", {**stop, "moves": ["mv_1"], "waiting": []}, moves=[delta])
        self.assertEqual(self.said(run._link_stop, on_its_way, ["--link-stop"]), [
            ("No Linked Mac is left. Mac Studio works on its own again. Every account stays here. The link is deleted "
             "from the relay if it can be reached."),
            "Delta was on its way to MacBook Pro. Here it will show Sign In Again."])
        # After the relay deleted the link: what each Mac holds, what was on its way, what waits, then what to do there.
        gone ={**stop, "macs": [{"mac": "mac_2", "holds": [beta]}], "moves": ["mv_1"], "waiting": waiting[:1]}
        client = Planned("relay", gone, moves=[delta], emails=emails)
        self.assertEqual(self.said(run._link_stop, client, ["--link-stop"]), [
            "The relay has deleted this link. Mac Studio works on its own again, and every account it has stays here.",
            "Beta is on MacBook Pro and can’t come back by itself. Here it will show Sign In Again.",
            "If MacBook Pro is lost, also end that session in your Claude account settings.",
            "Delta was on its way to MacBook Pro. Here it will show Sign In Again.",
            "What another Mac added and you haven’t accepted goes on waiting here: new@example.com.",
            "The relay can’t tell MacBook Pro. Choose Unlink there, then Unlink Anyway."])
        # The window's words, so the two can't drift apart unnoticed.
        page = (Path(run.__file__).parent / "accountdeck" / "web" / "js" / "copy.js").read_text(encoding="utf-8")
        for words in ("What {mac} added and you haven’t accepted goes with it: {names}.",
                      "What {mac} added and you accepted stays here: {names}.",
                      "What another Mac added and you haven’t accepted goes on waiting here: {names}.",
                      "{label} was on its way to {mac}. Here it will show Sign In Again.",
                      "oneMore: 'one more account', nMore: '{n} more accounts', nAccounts: '{n} accounts'",
                      "someAccount: 'an account'"):
            self.assertIn(words, page)

    def test_stop_is_refused_with_linked_macs_and_asks_once_the_relay_deleted_the_link(self):
        self.serve("link-main")
        code, out, err = self.cli("--link-stop", typed="y\n")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Remove each Linked Mac first.", err)
        self.serve("link-relay-deleted")
        code, out, err = self.cli("--link-stop", typed="n\n")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("The relay has deleted this link."), out)
        self.assertIn("The relay can’t tell MacBook Pro. Choose Unlink there, then Unlink Anyway.", out)
        self.assertEqual(self.link()["role"], "main")
        self.assertEqual(self.cli("--link-stop", typed="y\n")[0], 0)
        self.assertEqual(self.link()["role"], "standalone")

    def test_the_review_of_a_new_linked_mac_shows_each_row_and_asks(self):
        self.serve("link-merge")
        rows = [row["text"] for row in self.link()["merge"]["rows"]]
        code, out, err = self.cli("--link-merge", typed="n\n")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("Nothing has changed yet. This is what linking does:\n"), out)
        for text in rows:
            self.assertIn(text, out)
        self.assertEqual(self.link()["merge"]["state"], "ready")
        code, out, err = self.cli("--link-merge", typed="y\n")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.endswith("\nConfirmed. What linking does here goes ahead as shown.\n"), out)
        self.assertEqual(self.link()["merge"]["state"], "running")
        self.serve("link-main")
        self.assertEqual(self.cli("--link-merge")[2].strip(), "Do this on the Linked Mac.")

    def test_unlink_asks_and_asks_again_when_the_main_mac_cant_be_reached(self):
        self.serve("link-linked")
        code, out, err = self.cli("--link-unlink", typed="n\n")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("This Mac stops showing Mac Studio’s deck and works on its own again.\n"), out)
        self.assertIn("goes back to Mac Studio first.", out)
        self.assertEqual(self.link()["setup"]["state"], "linked")
        self.assertEqual(self.cli("--link-unlink", typed="y\n")[0], 0)
        self.assertEqual(self.link()["setup"]["state"], "unlinking")
        self.serve("link-offline")
        code, _, err = self.cli("--link-unlink", typed="y\nn\n")
        self.assertEqual(code, 1)
        self.assertIn("Can’t reach Mac Studio.", err)
        self.assertEqual(self.link()["setup"]["state"], "linked")
        self.assertEqual(self.cli("--link-unlink", typed="y\ny\n")[0], 0)
        self.assertEqual(self.link()["setup"]["state"], "unlinking")
        self.serve("typical")
        self.assertEqual(self.cli("--link-unlink")[2].strip(), "This Mac isn’t linked.")


class AcceptTests(LinkCommandCase):
    def test_nothing_waits_on_a_main_mac_and_a_linked_mac_accepts_nothing(self):
        for scenario in ("link-main", "typical"):              # a waiting account outlives the link (SPEC §0A A21)
            with self.subTest(scenario):
                self.serve(scenario)
                self.assertEqual(self.cli("--link-accept"), (0, "No account that another Mac added waits here.\n", ""))
        self.serve("link-linked")
        self.assertEqual(self.cli("--link-accept")[::2], (1, "Do this on Mac Studio.\n"))

    def test_each_account_is_asked_about_by_its_email_never_its_label_and_accepted_alone(self):
        """`link-accept` {"provider", "ids"} (SPEC §0A A18 point 1 d) from Needs you's item `added`: an account is named
        by the e-mail its provider gave, else "an account", never by its label, which a Linked Mac can change (A21)."""
        self.serve("link-added")

        def waiting():
            return [(item["provider"], item["args"]["email"]) for item in self.engine.snapshot()["needs"]["items"]
                    if item["kind"] == "added"]
        self.assertEqual(waiting(), [("claude_cli", "lambda@example.test"), ("codex", None)])
        labels = [row["label"] for row in self.engine.snapshot()["accounts"] if row["label"] in ("Lambda", "Codex laptop")]
        self.assertEqual(len(labels), 2)
        code, out, err = self.cli("--link-accept", typed="y\nn\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), [
            "MacBook Pro added lambda@example.test (Claude Code). This Mac doesn’t use it until you accept it here.",
            "lambda@example.test is an account like any other here now.",
            "MacBook Pro added an account (Codex). This Mac doesn’t use it until you accept it here."])
        self.assertEqual(err, "Use lambda@example.test here? [y/N] Use it here? [y/N] It still waits. If you don’t "
                              "know it, remove MacBook Pro: run.py --link-remove \"MacBook Pro\".\n")
        for label in labels:
            self.assertNotIn(label, out + err)
        self.assertEqual(waiting(), [("codex", None)])

    def test_with_no_mac_left_to_remove_it_says_to_remove_the_account(self):
        """A stand-in state: the Mac that added the account is no longer known, as after Stop Linking (A21 point 4)."""
        item = {"kind": "added", "provider": "codex", "account": "k1",
                "args": {"mac": None, "email": None, "label": "Work", "main": "Mac Studio", "at": 1.0},
                "actions": [{"id": "accept", "type": "action", "name": "link-accept", "where": "there",
                             "args": {"provider": "codex", "ids": ["k1"]}, "primary": False}]}

        class Client:
            def request(self, path):
                return {"link": {"role": "standalone"}, "needs": {"items": [item]}}

            def action(self, name, body=None):
                raise AssertionError("nothing is sent without a yes")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("\n")), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(run._link_accept(Client(), None), 0)
        self.assertEqual(out.getvalue(), "Another Mac added an account (Codex). This Mac doesn’t use it until you accept "
                                         "it here.\n")
        self.assertTrue(err.getvalue().endswith("It still waits. If you don’t know it, remove it in AccountDeck.\n"))
        self.assertNotIn("Work", out.getvalue() + err.getvalue())


class RefusalTests(unittest.TestCase):
    def test_a_refusal_says_the_services_sentence_without_what_was_typed(self):
        client = run.LinkClient.__new__(run.LinkClient)
        client.secrets = ["AD2LINK1-typed"]
        exc = urllib.error.HTTPError("http://127.0.0.1/api/action", 400, "Bad Request", {},
                                     io.BytesIO(json.dumps({"error": "AD2LINK1-typed is not an invite.",
                                                            "code": "invalid"}).encode()))
        self.addCleanup(exc.close)
        refused = client.refused(exc)
        self.assertEqual((str(refused), refused.code), ("… is not an invite.", "invalid"))
        exc = urllib.error.HTTPError("http://127.0.0.1/api/action", 500, "Error", {}, io.BytesIO(b"not json"))
        self.addCleanup(exc.close)
        self.assertEqual(str(client.refused(exc)), "AccountDeck refused it. Its window says why.")
        mover = run.MoveClient.__new__(run.MoveClient)       # the import still never echoes what the service said
        self.assertEqual(str(mover.refused(exc)), "The service refused the import. Check the dashboard for details.")


if __name__ == "__main__":
    unittest.main()
