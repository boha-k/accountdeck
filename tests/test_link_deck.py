"""The deck the Main Mac builds (SPEC §5.1), the requests a Linked Mac sends it (§5.3), the `link-*` actions (§8.3), and
which Mac tells the owner what (§6.6, §7.3, §8.3), on the real LinkService in the rig of made-up Macs
(tests/link_rig.py)."""
from tests.link_rig import RELAY, SETUP_TOKEN, RigTestCase        # first: it turns safe mode on

import copy
import threading
import time
import unittest
from unittest import mock

from accountdeck import __version__, cli_accounts, cli_auto, contract
from accountdeck.core import DeckError
from accountdeck.link import deck, protocol, service as service_module, words
from accountdeck.link.moves import Moves
from accountdeck.link.service import LinkService
from accountdeck.switch_cli import CLISwitch
from tests.test_link_rig import CODEX, SmallMoves


class RefusedMoves(SmallMoves):
    """A Linked Mac whose look at the Codex sign-in in its own auth.json the provider refused, while its access token had
    more than an hour left: its holdings say `refused` (§0A A29 point 1)."""

    def holdings(self):
        return [{**one, "health": "refused"} if one["provider"] == "codex" else one for one in super().holdings()]


class DeckTests(RigTestCase):
    service = LinkService

    def test_a_refused_look_is_not_dead(self):
        """§0A A29 point 1: the Main Mac never counts it as `dead`, goes on naming the Mac that has the account, and its
        deck says `refused`, with a health of `ok`: the page shows it as any reading that failed. The Linked Mac's
        moves read `link.refused` (T1, P3)."""
        rig = self.rig(moves=RefusedMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        codex = main.add("codex", CODEX)
        rig.lend(codex, laptop)
        laptop.link.send_soon()
        rig.run()
        ref = protocol.account_ref(*codex.account)
        self.assertEqual((main.link.dead(ref), main.link.refused(ref)), (False, True))
        main.engine.snapshot()                  # Engine.raw is the newest state's (§5.1), as _new_deck reads it
        made = deck.build_deck(main.engine, main.engine.raw, laptop.link.store.meta("mac"))
        row, = (one for one in made["accounts"] if one["provider"] == "codex")
        self.assertEqual((row["health"], row["link"]["dead"], row["link"]["holder"]),
                         ("ok", False, laptop.link.store.meta("mac")))
        self.assertIs(row["link"]["refused"], True)
        sent = copy.deepcopy({**made, **protocol.base(mac=main.link.store.meta("mac"), name="Main", app="2.4.0")})
        taken = protocol.check("deck", sent)            # a receiver takes the key, also before its schema names it
        self.assertEqual([one["link"]["refused"] for one in taken["accounts"] if one["provider"] == "codex"], [True])


class RequestTests(RigTestCase):
    """What a Linked Mac's page does on the Main Mac's view goes there as a request, runs there once as a click there
    would, and its answer comes back as that click's (§5.3)."""
    service = LinkService

    def linked(self):
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        self.codex = main.add("codex", CODEX)
        rig.pass_time(protocol.DECK_GAP)                    # the next deck has the account
        laptop.link.send_soon()
        rig.run()
        return rig, main, laptop, main.account(CODEX)["id"]

    @staticmethod
    def ask(rig, mac, call, *, run=True):
        """The page of `mac` calls `call` (it waits for the answer, as the HTTP handler does) while the Macs take turns:
        (its answer, its DeckError)."""
        out = {}

        def page():
            try:
                out["answer"] = call()
            except DeckError as exc:
                out["error"] = exc
            except Exception as exc:            # the test fails with it, not with a thread's print
                out["broke"] = exc
        thread = threading.Thread(target=page, daemon=True)
        thread.start()
        until = time.monotonic() + 5
        while not mac.link.requests and thread.is_alive() and time.monotonic() < until:
            time.sleep(0.005)
        if run:
            rig.run()
        thread.join(10)
        if "broke" in out:
            raise out["broke"]
        return out.get("answer"), out.get("error")

    @staticmethod
    def told(mac, words):
        return [event["message"] for event in mac.engine.store.events(50) if words in event["message"]]

    def test_a_request_runs_once_and_answers_as_a_click_there(self):
        rig, main, laptop, key = self.linked()
        there = protocol.short_ref("mac", main.id)
        label = main.account(CODEX)["label"]
        answer, error = self.ask(rig, laptop, lambda: laptop.engine.action(
            "rename", {"id": key, "label": "Renamed", "mac": there}))
        self.assertEqual((answer, error), ({}, None))
        self.assertEqual(main.account(CODEX)["label"], "Renamed")
        self.assertEqual(self.told(main, "renamed"), [f"Laptop renamed {label} to Renamed."])     # §4.9, with the Mac
        request, = (note for note in [{"id": "0" * 16, "action": "rename", "body": {"id": key, "label": "Again"}}])
        main.link.served[laptop.id, request["id"]] = main.link._uptime()     # as the one that ran
        main.link._requests(laptop.id, [request])           # the same id in a later ctl: it doesn't run again
        main.link._run_asked()
        self.assertEqual(main.account(CODEX)["label"], "Renamed")
        laptop.link.send_soon()
        rig.run()
        self.assertEqual((laptop.engine.snapshot()["link"]["requests"], main.link.results.get(laptop.id)), ([], {}))

    def test_a_plan_comes_back_and_a_removal_from_afar_needs_it(self):
        """§0A A5: `remove` from afar without the plan the owner saw is refused with a fresh one; with it the account
        goes, and the Main Mac tells it: a line in its history and the alert `removed_afar`."""
        rig, main, laptop, key = self.linked()
        there, label = protocol.short_ref("mac", main.id), main.account(CODEX)["label"]
        planned, error = self.ask(rig, laptop, lambda: laptop.engine.action("remove-plan", {"id": key, "mac": there}))
        self.assertIsNone(error)
        self.assertTrue(planned["plan"]["plan_id"].startswith("rm_"))
        answer, refused = self.ask(rig, laptop, lambda: laptop.engine.action("remove", {"id": key, "mac": there}))
        self.assertEqual((answer, refused.code), (None, "confirm_required"))
        self.assertTrue(refused.plan["plan_id"].startswith("rm_"))          # a fresh plan travels in the refusal
        self.assertIsNotNone(main.account(CODEX))
        rig.may_lose(self.codex)                           # the owner chose it
        answer, error = self.ask(rig, laptop, lambda: laptop.engine.action(
            "remove", {"id": key, "mac": there, "plan_id": planned["plan"]["plan_id"]}))
        self.assertIsNone(error)
        main.turn()
        self.assertIsNone(main.account(CODEX))
        self.assertEqual(self.told(main, "removed"), [f"Laptop removed {label}."])
        told, = (one for one in main.engine.alert_engine.told if one["window"] == "removed_afar")   # raised by P5's
        self.assertEqual((told["account"], told["provider"], told["args"]), (None, "codex", {"mac": "Laptop",
                                                                                            "label": label}))

    def test_a_switch_to_an_account_of_the_main_mac_borrows_it(self):
        """§6.3: the Laptop's Switch asks the Main Mac, which lends; the answer names the move, and the sign-in comes."""
        rig, main, laptop, key = self.linked()
        answer, error = self.ask(rig, laptop, lambda: laptop.engine.action("link-borrow", {"provider": "codex",
                                                                                         "account": key}))
        self.assertIsNone(error)
        self.assertTrue(answer["move"].startswith("mv_"))
        rig.run()
        self.assertEqual(rig.where(self.codex)["on"], ["Laptop"])
        self.assertEqual(self.told(main, "borrowed"), [f"Laptop borrowed {main.account(CODEX)['label']}."])

    def test_what_another_mac_did_is_not_put_away_from_afar(self):
        """§5.3, §0A A18: a Linked Mac can't silence an alert about what a Mac did; any other it can."""
        rig, main, laptop, _key = self.linked()
        there = protocol.short_ref("mac", main.id)
        claim = main.engine.store.add_alert({"kind": "link", "window": "claimed", "level": "warning",
                                             "title": "Laptop says it has an account", "message": "Its own was put away."})
        other = main.engine.store.add_alert({"kind": "low", "level": "warning", "title": "Work is low",
                                             "message": "10% left."})
        _answer, error = self.ask(rig, laptop, lambda: laptop.engine.action("dismiss-alert", {"alert": claim,
                                                                                            "mac": there}))
        self.assertEqual((error.code, str(error)), ("unsupported", "Do this on Main."))
        answer, error = self.ask(rig, laptop, lambda: laptop.engine.action("dismiss-alert", {"alert": other,
                                                                                            "mac": there}))
        self.assertEqual((answer, error), ({}, None))
        kept = {alert["id"]: alert["dismissed"] for alert in main.engine.store.alerts(include_dismissed=True)}
        self.assertEqual((kept[claim], kept[other]), (False, True))

    def test_a_request_in_a_note_with_an_old_echo_waits_for_a_fresh_one(self):
        """§0A A10: neither run nor refused; the Main Mac sends a ctl at once, and the request comes again with it."""
        rig, main, laptop, key = self.linked()
        there = protocol.short_ref("mac", main.id)
        with mock.patch.object(main.link, "recent", return_value=False):
            out = {}
            thread = threading.Thread(target=lambda: out.update(answer=laptop.engine.action(
                "rename", {"id": key, "label": "Later", "mac": there})), daemon=True)
            thread.start()
            until = time.monotonic() + 5
            while not laptop.link.requests and time.monotonic() < until:
                time.sleep(0.005)
            laptop.turn()
            main.turn()
            self.assertEqual((main.account(CODEX)["label"] != "Later", laptop.id in main.link.owed), (True, True))
        rig.run()
        thread.join(10)
        self.assertEqual((out, main.account(CODEX)["label"]), ({"answer": {}}, "Later"))

    def test_a_refresh_from_afar_runs_at_most_once_a_deck_could_show_it(self):
        """§0A A18, A23 point 4: one that comes sooner runs nothing and answers as if it had."""
        rig, main, laptop, key = self.linked()
        there = protocol.short_ref("mac", main.id)
        with mock.patch.object(main.engine.scheduler, "request", wraps=main.engine.scheduler.request) as read:
            for _ in range(2):
                answer, error = self.ask(rig, laptop, lambda: laptop.engine.action("refresh", {"id": key,
                                                                                             "mac": there}))
                self.assertEqual((answer, error), ({}, None))
            self.assertEqual([call.args[0] for call in read.call_args_list].count(key), 1)
            rig.pass_time(service_module.READ_GAP)
            self.ask(rig, laptop, lambda: laptop.engine.action("refresh", {"id": key, "mac": there}))
            self.assertEqual([call.args[0] for call in read.call_args_list].count(key), 2)

    def test_a_setting_changes_on_the_main_mac_first(self):
        """§5.3: a shared setting goes to the Main Mac, and the Linked Mac takes it once it is changed there."""
        rig, main, laptop, _key = self.linked()
        answer, error = self.ask(rig, laptop, lambda: laptop.engine.update_settings({"confirm_when_idle": False}))
        self.assertEqual((answer, error), ({}, None))
        self.assertEqual((main.engine.prefs.get("confirm_when_idle"), laptop.engine.prefs.get("confirm_when_idle")),
                         (False, False))
        self.assertEqual(self.told(main, "settings"), ["Laptop changed settings."])

    def test_what_has_no_answer_yet_shows_and_says_when_it_is_late(self):
        """§8.1 `requests`: an action that waited ACTION_WAIT in vain is queued; it is `late` after REQUEST_TTL and gone
        30 s later. Nothing went: the Macs didn't take turns."""
        rig, main, laptop, key = self.linked()
        there = protocol.short_ref("mac", main.id)
        answer, error = self.ask(rig, laptop, lambda: laptop.engine.action(
            "rename", {"id": key, "label": "Renamed", "mac": there}), run=False)
        self.assertEqual((answer["queued"], error), (True, None))
        shown, = laptop.engine.snapshot()["link"]["requests"]
        self.assertEqual((shown["ref"], shown["text"], shown["late"]), (answer["request"], "Rename codex", False))
        rig.pass_time(protocol.REQUEST_TTL + 1)
        laptop.tick()
        self.assertEqual([one["late"] for one in laptop.engine.snapshot()["link"]["requests"]], [True])
        rig.pass_time(service_module.LATE_FOR)
        laptop.tick()
        self.assertEqual(laptop.engine.snapshot()["link"]["requests"], [])

    def test_only_what_may_be_asked_from_afar_runs(self):
        """§5.3: each name of contract.ACTIONS on protocol.REMOTE_ACTIONS reaches the code path of a click, with `via`;
        every other one is refused, also one that contract.ACTIONS gains later. A borrow goes to the moves instead."""
        rig, main, laptop, _key = self.linked()
        ran = []
        with mock.patch.object(main.engine, "action", side_effect=lambda name, body: ran.append((name, body)) or {}), \
                mock.patch.object(main.engine, "history", return_value={}), \
                mock.patch.object(main.engine, "update_settings", return_value={}):
            for name in contract.ACTIONS:
                if name in protocol.REMOTE_ACTIONS and name != "link-borrow":
                    main.link.serve(name, {"patch": {}} if name == "settings" else {}, laptop.id)
                else:
                    with self.assertRaises(DeckError) as refused:
                        main.link.serve(name, {}, laptop.id)
                    self.assertEqual(refused.exception.code, "unsupported", name)
        self.assertEqual({name for name, _body in ran}, set(protocol.REMOTE_ACTIONS) - {"link-borrow", "history",
                                                                                         "settings"})
        self.assertEqual({body["via"] for _name, body in ran}, {laptop.id})



class ActionTests(RigTestCase):
    """The `link-*` actions on the real service (§8.3): each answers in its documented shape and leaves a valid state; a
    plan is good once, for its own Mac or move, and for PLAN_TTL."""
    service = LinkService

    def linked(self, moves=SmallMoves):
        rig = self.rig(moves=moves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        return rig, main, laptop

    def act(self, mac, action, body=None):
        answer = mac.engine.action(action, body or {})
        self.assertEqual(contract.validate_answer(action, answer), [], action)
        self.assertEqual(contract.validate_state(mac.engine.snapshot()), [], action)
        return answer

    def refused(self, mac, action, body, code):
        with self.assertRaises(DeckError) as refused:
            mac.engine.action(action, body)
        self.assertEqual(refused.exception.code, code, str(refused.exception))
        return str(refused.exception)

    @staticmethod
    def row(mac, key):
        return next(one for one in mac.engine.snapshot()["accounts"] if one["id"] == key)

    def test_two_macs_link_by_the_actions_alone(self):
        """Set Up Linking, an invite, the join and the code, as the page sends them (§4.6, §4.7)."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig._open_link("memory")
        self.refused(main, "link-invite", {}, "unsupported")                # not set up yet
        self.assertEqual(self.act(main, "link-setup", {"carrier": {"kind": "relay", "url": RELAY},
                                                       "setup_token": SETUP_TOKEN}), {})
        self.refused(laptop, "link-confirm", {"code": "ABCD-EFGH"}, "unsupported")      # the Main Mac's
        invite = self.act(main, "link-invite")
        self.assertEqual(self.act(laptop, "link-join", {"invite": invite["text"]}), {"state": "waiting"})
        rig.run()
        code = laptop.engine.snapshot()["link"]["join"]["code"]
        wrong = "0000-0000" if code != "0000-0000" else "1111-1111"
        self.assertEqual(self.act(main, "link-confirm", {"code": wrong}), {"ok": False, "tries_left":
                                                                           protocol.CODE_TRIES - 1})
        self.assertEqual(self.act(main, "link-confirm", {"code": code})["ok"], True)
        rig.run()
        self.assertEqual((main.link.role, laptop.link.role), ("main", "linked"))
        self.assertTrue(main.link.fresh(laptop.id) and laptop.link.fresh(main.id))
        self.assertEqual(self.act(main, "link-invite-cancel"), {})

    def test_a_rename_shows_on_the_other_mac_and_the_main_mac_keeps_names_apart(self):
        """P4's Accept: a rename on the Linked Mac shows on the Main Mac within one round trip; a name another Mac of
        the link has gets a number there (§4.7, §0A A18)."""
        rig, main, laptop = self.linked()
        self.assertEqual(self.act(laptop, "link-rename-mac", {"name": "  Studio\tTwo "}), {})
        self.assertEqual(laptop.link.name(), "Studio Two")
        rig.run()
        self.assertEqual(main.link.store.peer(laptop.id)["name"], "Studio Two")
        self.act(main, "link-rename-mac", {"name": "studio two"})
        self.assertEqual(main.link.name(), "studio two 2")
        rig.run()
        self.assertEqual(laptop.link.main_name(), "studio two 2")
        for name in ("", "   ", "x" * (protocol.NAME_MAX + 1), None):
            self.refused(laptop, "link-rename-mac", {"name": name}, "invalid")

    def test_try_again_opens_a_new_carrier_at_once(self):
        """§4.10: without waiting out the pause after failures."""
        rig, main, laptop = self.linked()
        old = laptop.link.carrier
        laptop.link.failures, laptop.link.retry_at = 4, laptop.link._uptime() + 600
        self.assertEqual(self.act(laptop, "link-retry"), {})
        self.assertEqual((laptop.link.failures, laptop.link.retry_at, laptop.link._renew), (0, 0.0, True))
        laptop.link.send_soon()
        rig.run()
        self.assertIsNot(laptop.link.carrier, old)
        self.assertEqual(laptop.engine.snapshot()["link"]["connection"]["state"], "ok")

    def test_keep_it_here_and_ask_for_it_back_are_kept_in_the_link_rows(self):
        """§6.4, §6.7: what the next note tells the other Mac, and the buttons that follow."""
        rig, main, laptop = self.linked()
        codex = main.add("codex", CODEX)
        rig.lend(codex, laptop)
        rig.run()
        mine, key = laptop.account(CODEX)["id"], main.account(CODEX)["id"]
        self.act(laptop, "link-keep", {"account": mine, "keep": True})
        self.assertTrue(laptop.link.store.account(*codex.account)["keep"])
        self.assertEqual((self.row(laptop, mine)["kept"], self.row(laptop, mine)["link_actions"]),
                         (True, ["give_back", "stop_keeping"]))
        self.act(laptop, "link-keep", {"account": mine, "keep": False})
        self.assertFalse(laptop.link.store.account(*codex.account)["keep"])
        self.refused(main, "link-keep", {"account": key, "keep": True}, "unsupported")        # a Linked Mac's
        self.act(main, "link-recall", {"account": key, "on": True})
        self.assertIsNotNone(main.link.store.account(*codex.account)["recall"])
        self.assertEqual((self.row(main, key)["recalled"], self.row(main, key)["link_actions"]), (True, ["never_mind"]))
        self.act(main, "link-recall", {"account": key, "on": False})
        self.assertIsNone(main.link.store.account(*codex.account)["recall"])
        main.add("codex", "other@example.test")
        self.refused(main, "link-recall", {"account": main.account("other@example.test")["id"], "on": True}, "invalid")

    def test_give_it_back_asks_for_anyway_while_the_main_mac_cant_be_reached(self):
        """§6.4, §8.3: `confirm_required` without `anyway`; the moves' answer as the page knows it."""
        rig, main, laptop = self.linked()
        codex = main.add("codex", CODEX)
        rig.lend(codex, laptop)
        rig.run()
        mine = laptop.account(CODEX)["id"]
        with mock.patch.object(laptop.link, "reachable", return_value=False):
            self.assertEqual(self.refused(laptop, "link-give-back", {"account": mine}, "confirm_required"),
                             words.unreachable("Main"))
            with mock.patch.object(laptop.link.moves, "give_back", return_value={"waiting": "Later."}) as give:
                self.assertEqual(self.act(laptop, "link-give-back", {"account": mine, "anyway": True}),
                                 {"waiting": "Later."})
            give.assert_called_once_with("codex", codex.identity, reason="manual")
        with mock.patch.object(laptop.link.moves, "give_back", return_value={"refused": "Not here."}):
            self.assertEqual(self.refused(laptop, "link-give-back", {"account": mine}, "invalid"), "Not here.")
        self.refused(laptop, "link-give-back", {"account": "nothing"}, "not_found")
        answer = self.act(laptop, "link-give-back", {"account": mine})
        self.assertRegex(answer["move"], r"^mv_[0-9a-f]{6}$")
        rig.run()
        self.assertEqual(rig.where(codex)["on"], ["Main"])

    def test_a_notice_is_put_away_where_it_may_be(self):
        """§8.3: `claimed` only on the Main Mac, and the claim then counts as gone (§0A A10); `removed` on the Mac its
        Main Mac removed, and `link_meta.left` goes with it."""
        rig, main, laptop = self.linked()
        codex = main.add("codex", CODEX)
        ref = protocol.account_ref(*codex.account)

        def kinds(mac):
            return [one["kind"] for one in mac.engine.snapshot()["link"]["notice"]]
        main.link.store.note_peer(laptop.id, claimed={ref: None})
        main.engine.bump()
        self.assertIn("claimed", kinds(main))
        self.refused(laptop, "link-dismiss", {"kind": "claimed"}, "invalid")
        self.refused(main, "link-dismiss", {"kind": "keys_missing"}, "invalid")
        self.assertEqual(self.act(main, "link-dismiss", {"kind": "claimed"}), {})
        self.assertNotIn("claimed", kinds(main))
        self.assertIsNotNone(main.link.store.peer(laptop.id)["info"]["claimed"][ref])
        alone = rig.mac("Alone")
        alone.link.store.set_meta(left={"why": "removed", "main": "Main", "at": alone.engine.clock()})
        alone.engine.bump()
        self.assertEqual(kinds(alone), ["removed"])
        self.act(alone, "link-dismiss", {"kind": "removed"})
        self.assertEqual((kinds(alone), alone.link.store.meta("left")), ([], None))

    def test_a_plan_is_good_once_for_its_own_mac_and_for_five_minutes(self):
        """§8.3: `confirm_required` without a plan, `stale_plan` with another one, a used one or one that ran out."""
        rig, main, laptop = self.linked()
        there = protocol.short_ref("mac", laptop.id)
        fields = {"mac": there, "holds": [], "lately": [], "back": [], "brought": [], "moves": []}
        self.refused(main, "link-forget-plan", {"move": "mv_000000"}, "not_found")
        with mock.patch.object(main.link.moves, "remove_plan", return_value=dict(fields)) as plan, \
                mock.patch.object(main.link.moves, "remove") as remove, \
                mock.patch.object(main.link.moves, "stop") as stop:
            self.refused(main, "link-remove-plan", {"mac": "mac_000000"}, "not_found")
            answer = self.act(main, "link-remove-plan", {"mac": there})
            plan.assert_called_once_with(laptop.id)
            self.assertRegex(answer["plan"]["plan_id"], r"^dp_[0-9a-f]{32}$")
            self.refused(main, "link-remove", {"mac": there}, "confirm_required")
            other = main.link._plan("link-stop-plan", None, macs=[], moves=[], waiting=[])["plan"]
            self.refused(main, "link-remove", {"mac": there, "plan_id": other["plan_id"]}, "stale_plan")
            remove.assert_not_called()
            self.act(main, "link-remove", {"mac": there, "plan_id": answer["plan"]["plan_id"]})
            remove.assert_called_once_with(laptop.id)
            self.refused(main, "link-remove", {"mac": there, "plan_id": answer["plan"]["plan_id"]}, "stale_plan")
            late = self.act(main, "link-remove-plan", {"mac": there})["plan"]
            rig.pass_time(protocol.PLAN_TTL + 1)
            self.refused(main, "link-remove", {"mac": there, "plan_id": late["plan_id"]}, "stale_plan")
            self.assertEqual(remove.call_count, 1)
            self.refused(main, "link-stop", {}, "confirm_required")        # a Linked Mac is left (§6.8)
            stop.assert_not_called()

    def test_the_merge_plan_is_confirmed_as_it_was_shown(self):
        """K2, K3 (§7.4): the plan names the outcomes the owner sees; one that changed since is `stale_plan`."""
        rig = self.rig(moves=Moves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add("claude_cli", "home@example.test", live=True)
        laptop.add("claude_cli", "solo@example.test")
        rig.link(main, laptop, review=True)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        laptop.tick()
        self.assertEqual(laptop.engine.snapshot()["link"]["merge"]["state"], "ready")
        self.refused(main, "link-merge-plan", {}, "unsupported")
        plan = self.act(laptop, "link-merge-plan")["plan"]
        self.assertRegex(plan["plan_id"], r"^mp_[0-9a-f]{32}$")
        self.assertEqual([(row["label"], row["outcome"]) for row in plan["rows"]], [("solo", "coming")])
        self.refused(laptop, "link-merge", {}, "confirm_required")
        changed = [{**row, "outcome": "signin"} for row in plan["rows"]]
        with mock.patch.object(service_module.merge_module, "rows", return_value=changed):
            self.refused(laptop, "link-merge", {"plan_id": plan["plan_id"]}, "stale_plan")
        plan = self.act(laptop, "link-merge-plan")["plan"]
        self.assertEqual(self.act(laptop, "link-merge", {"plan_id": plan["plan_id"]}), {})
        self.assertEqual(laptop.engine.snapshot()["link"]["merge"]["state"], "running")

    def test_a_sign_in_made_by_hand_is_said_once(self):
        """§7.4, §8.1 (reports/P3-merge.md, ask 10): the notice `by_hand` for each sign-in that merge.by_hand names, on a
        Linked Mac only, and one of each however often it is found."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        mine = laptop.add("claude_cli", "solo@example.test")
        rig.run()
        waits = {"provider": "claude_cli", "account": laptop.account(mine)["id"], "label": "solo", "main": "Main",
                 "outcome": "coming"}
        with mock.patch.object(service_module.merge_module, "by_hand", return_value=[waits, dict(waits)]) as by_hand:
            notices = [one for one in laptop.engine.snapshot()["link"]["notice"] if one["kind"] == "by_hand"]
            self.assertEqual(contract.validate_state(laptop.engine.snapshot()), [])
            by_hand.assert_called_with(laptop.link, laptop.link.deck)
            self.assertEqual([(one["level"], one["account"], one["args"]) for one in notices],
                             [("info", waits["account"], {"main": "Main", "label": "solo", "outcome": "coming"})])
            self.assertNotIn("by_hand", [one["kind"] for one in main.engine.snapshot()["link"]["notice"]])

    def test_a_merge_plan_without_rows_is_confirmed_too(self):
        """§7.4 D1 (reports/P3-merge.md, ask 9): a Linked Mac without a sign-in of its own has a plan that only says what
        linking means. The Main Mac lends it nothing before the owner confirms it; confirmed like any other, it ends at
        the next tick with "Linked.", and then a lend goes."""
        rig = self.rig(moves=Moves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add("claude_cli", "home@example.test", live=True)
        work = main.add("claude_cli", "work@example.test")
        rig.link(main, laptop, review=True)                 # P7 wrote the plan `waiting`; the owner confirms it below
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        laptop.tick()
        rig.run()
        self.assertEqual(laptop.engine.snapshot()["link"]["merge"]["state"], "ready")
        self.assertEqual(rig.lend(work, laptop), {"refused": words.lend_block("review", "claude_cli", "Main")})
        plan = self.act(laptop, "link-merge-plan")["plan"]
        self.assertEqual(plan["rows"], [])
        self.assertEqual(self.act(laptop, "link-merge", {"plan_id": plan["plan_id"]}), {})
        for _ in range(3):
            laptop.tick()
            rig.run()
        self.assertEqual(laptop.engine.snapshot()["link"]["merge"]["state"], "done")
        self.assertIn(words.LINKED, [event["message"] for event in laptop.engine.store.events(limit=50)])
        self.assertIn("move", rig.lend(work, laptop))
        rig.run()
        self.assertEqual(rig.where(work)["on"], ["Laptop"])


class TellingTests(RigTestCase):
    """A swap a Linked Mac needs (§6.6), the Mac that shows an alert as a notification (§7.3), and the alerts about a
    Mac that went quiet or can't speak with this one (§8.3)."""
    service = LinkService
    WORK, SPARE = "work@example.test", "spare@example.test"

    def linked(self):
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        work = main.add("claude_cli", self.WORK)
        main.add("claude_cli", self.SPARE)
        rig.lend(work, laptop)
        rig.run()
        return rig, main, laptop, work

    @staticmethod
    def offer(mac, pick, why=None):
        """The Main Mac's newest deck offers `pick` (its id there) to this Mac, or says `why` it has none."""
        deck = mac.link.deck
        mac.link.deck = {**deck, "lend": {**deck["lend"], "claude_cli": {"pick": pick, "why": why}}}

    @staticmethod
    def swaps(mac):
        return [one for one in mac.link.requests.values() if one.get("swap")]

    @staticmethod
    def windows(mac, window):
        return [alert for alert in mac.engine.store.alerts(include_dismissed=True, limit=1000)
                if alert["window"] == window]

    @staticmethod
    def notices(mac, kind):
        state = mac.engine.snapshot()
        assert contract.validate_state(state) == [], contract.validate_state(state)
        return [(one["level"], one["provider"], one["args"], one["actions"]) for one in state["link"]["notice"]
                if one["kind"] == kind]

    def test_a_swap_is_asked_for_once_a_minute_and_said_when_none_can_come(self):
        """§6.6 and P5's report, section 6: a link-borrow with `swap_for` while the deck offers one; nothing more while it
        is open; a refusal is the next telling's reason, and nobody's notice; with none to give, `swap_blocked` and the
        notice `keeping` after SWAP_GRACE, once."""
        rig, main, laptop, work = self.linked()
        theirs, spare = main.account(work)["id"], main.account(self.SPARE)["id"]
        with mock.patch.dict(laptop.engine.active_identity, {"claude_cli": work.identity}):
            self.offer(laptop, spare)
            laptop.link.swap_needed("claude_cli", "out")
            asked, = self.swaps(laptop)
            self.assertEqual((asked["action"], asked["body"]), ("link-borrow", {"provider": "claude_cli",
                                                                               "swap_for": theirs}))
            laptop.link.swap_needed("claude_cli", "out")            # it is under way: nothing more
            self.assertEqual(len(self.swaps(laptop)), 1)
            key, = (key for key, one in laptop.link.requests.items() if one.get("swap"))
            laptop.link._results(main.id, [{"id": key, "ok": False, "body": {}, "code": "busy",
                                            "error": "Every other account is in use."}])
            self.assertEqual(laptop.link.swap_refused["claude_cli"][1], "Every other account is in use.")
            self.assertFalse(any("didn’t finish" in notice["message"] for notice in laptop.engine.notices))
            laptop.link.swap_needed("claude_cli", "out")            # refused a moment ago: not asked again
            self.assertEqual(self.swaps(laptop), [])
            self.offer(laptop, None, "Every account of Main is in use or out of room.")
            for tick in range(int(cli_auto.SWAP_GRACE // 10) + 3):     # auto-switch's ticks, for two minutes and more
                rig.pass_time(10)
                laptop.link.swap_needed("claude_cli", "out")
                if tick < 10:
                    self.assertEqual(self.windows(laptop, "swap_blocked"), [], tick)
            self.assertEqual(self.swaps(laptop), [])
            told, = self.windows(laptop, "swap_blocked")
            self.assertIn("Every account of Main is in use or out of room.", told["message"])
            notice, = [one for one in laptop.engine.snapshot()["link"]["notice"] if one["kind"] == "keeping"]
            self.assertEqual((notice["account"], notice["args"]["leave"], notice["args"]["reachable"]),
                             (laptop.account(work)["id"], "out", True))
            self.assertEqual(contract.validate_state(laptop.engine.snapshot()), [])
        main.link.swap_needed("claude_cli", "out")                  # only a Linked Mac swaps
        self.assertEqual(self.windows(main, "swap_blocked"), [])

    def test_each_alert_is_shown_on_one_mac(self):
        """§7.3: the Main Mac aims an alert at the Mac in use and shows what another Mac did itself; a Linked Mac shows
        its own critical ones always, its others while it is in use, and the deck's alerts meant for it as lk_al_<n>."""
        rig, main, laptop, _work = self.linked()
        now = main.engine.clock()

        def alert(key, level="warning", window="quiet", kind="link"):
            return {"id": key, "kind": kind, "window": window, "level": level, "title": f"Laptop {key}",
                    "message": "", "at": now, "account": None}
        own, about = alert("al_1"), alert("al_2", window="removed_afar")
        with mock.patch.object(main.link, "mac_in_use", return_value=laptop.id):
            self.assertEqual(main.link.alerts_for([own, about]), {"al_1": laptop.id, "al_2": main.id})
            self.assertEqual([one["id"] for one in main.link.notifier_alerts([own, about])], ["al_2"])
        self.assertEqual(main.link.alerts_for([own]), {"al_1": laptop.id})        # kept from when it was new
        deck = laptop.link.deck
        laptop.link.deck = {**deck, "in_use": main.id, "alerts": [{**alert("al_7"), "for": laptop.id, "at": deck["at"]},
                                                                  {**alert("al_8"), "for": main.id, "at": deck["at"]}]}
        mine, critical = alert("al_3", kind="switch_result"), alert("al_4", level="critical", kind="switch_result")
        self.assertEqual([one["id"] for one in laptop.link.notifier_alerts([mine, critical])], ["al_4", "lk_al_7"])
        laptop.link.deck = {**laptop.link.deck, "in_use": laptop.id}
        self.assertEqual([one["id"] for one in laptop.link.notifier_alerts([mine, critical])],
                         ["al_3", "al_4", "lk_al_7"])
        self.assertTrue(laptop.link.in_use())

    def test_a_quiet_mac_and_a_version_gap_are_told_once(self):
        """§8.3: `link_down` on the Linked Mac that holds an account after a day without its Main Mac, `mac_quiet` on the
        Main Mac after three days without a Linked Mac that holds one (AlertEngine.tell), `version_gap` once per pair of
        versions; each again only after a change."""
        rig, main, laptop, _work = self.linked()
        rig.pass_time(protocol.ALERT_HOLDER_UNHEARD + 1)
        for _ in range(2):
            laptop.link._tell_silence(laptop.engine.clock())
            main.link._tell_silence(main.engine.clock())
        down, = self.windows(laptop, "link_down")
        self.assertEqual(down["title"], "Can’t reach Main")
        quiet = [told for told in main.engine.alert_engine.told if told["window"] == "mac_quiet"]
        self.assertEqual(len(quiet), 1, main.engine.alert_engine.told)
        main.link.store.update_peer(laptop.id, pv_min=protocol.PV_MAX + 1, pv_max=protocol.PV_MAX + 1)
        for _ in range(2):
            main.link._tell_silence(main.engine.clock())
        gap, = self.windows(main, "version_gap")
        self.assertEqual(gap["title"], "Update AccountDeck on Main")
        self.assertIn(__version__, gap["message"])

    def test_sign_ins_that_did_not_work_are_said_on_both_macs(self):
        """§7.2: the Main Mac's mark on a Linked Mac is its notice `unusable` there, and the deck it sends that Mac says
        it: no pick, each account's lend_block, and the same notice. Try Again on the Main Mac takes it away. On the
        Linked Mac its own mark about the Main Mac is a notice too, and Try Again there takes it away first."""
        rig, main, laptop, _work = self.linked()
        spare, store = main.account(self.SPARE), main.link.store
        tried = "cd" * 16
        store.add_move(tried, kind="lend", provider="claude_cli", identity=spare["identity"], giver=main.id,
                       receiver=laptop.id, epoch=store.next_epoch(), side="giver", state="freezing", main_id=spare["id"])
        store.set_move(tried, "sent")
        store.set_move(tried, "returned", reason="unusable")
        laptop.link.store.add_move(tried, kind="lend", provider="claude_cli", identity=spare["identity"], giver=main.id,
                                   receiver=laptop.id, epoch=1, side="receiver", state="declined", reason="unusable",
                                   main_id=spare["id"])
        store.note_peer(laptop.id, unusable={"claude_cli": main.engine.clock()})
        said = {"from": "Main", "to": "Laptop", "label": spare["label"]}
        self.assertEqual(self.notices(main, "unusable"), [("warn", "claude_cli", said, ["lend_again"])])
        rig.pass_time(protocol.DECK_GAP)
        main.engine.bump()
        rig.run()
        state, why = laptop.engine.snapshot(), words.lend_block("unusable", "claude_cli", "Main")
        self.assertEqual(state["link"]["lend"]["claude_cli"], {"pick": None, "why": why})
        self.assertEqual(next(one["lend_block"] for one in state["accounts"] if one["email"] == self.SPARE), why)
        self.assertEqual(self.notices(laptop, "unusable"), [("warn", "claude_cli", said, ["lend_again"])])
        ref = next(one["ref"] for one in main.engine.snapshot()["link"]["macs"] if one["name"] == "Laptop")
        main.engine.action("link-lend-again", {"mac": ref, "provider": "claude_cli"})
        self.assertEqual(self.notices(main, "unusable"), [])
        rig.pass_time(protocol.DECK_GAP)
        main.engine.bump()
        rig.run()
        self.assertEqual(self.notices(laptop, "unusable"), [])
        self.assertNotEqual(laptop.engine.snapshot()["link"]["lend"]["claude_cli"]["why"], why)
        laptop.link.store.note_peer(main.id, unusable={"claude_cli": laptop.engine.clock()})    # Laptop's, on Main
        laptop.engine.bump()
        self.assertEqual(self.notices(laptop, "unusable"), [("warn", "claude_cli", {
            "from": "Laptop", "to": "Main", "label": words.AN_ACCOUNT}, ["lend_again"])])
        with mock.patch.object(laptop.link, "remote", return_value={"queued": True, "request": "rq_0"}) as asked:
            laptop.engine.action("link-borrow", {"provider": "claude_cli", "again": True})
        asked.assert_called_once_with("link-borrow", {"provider": "claude_cli", "again": True})
        self.assertEqual(self.notices(laptop, "unusable"), [])

    def test_a_swap_that_is_done_is_said_for_ten_minutes(self):
        """§6.6 S5, §8.1, §8.3: once the old account of a swap is back on the Main Mac, the alert `swapped` once and the
        notice `swap` for SWAP_NOTICE, until it is put away."""
        rig, main, laptop, work = self.linked()
        spare, store = main.account(self.SPARE), laptop.link.store
        rig.pass_time(protocol.DECK_GAP)                # a deck that has Spare
        main.engine.bump()
        rig.run()
        take, back = "ef" * 16, "12" * 16
        store.add_move(take, kind="lend", provider="claude_cli", identity=spare["identity"], giver=main.id,
                       receiver=laptop.id, epoch=store.next_epoch(), side="receiver", state="taking",
                       main_id=spare["id"], swap_for=main.account(work)["id"])
        store.set_move(take, "took")
        self.assertEqual(self.notices(laptop, "swap"), [])           # the old one isn't back yet
        store.add_move(back, kind="return", provider="claude_cli", identity=work.identity, giver=laptop.id,
                       receiver=main.id, epoch=store.next_epoch(), side="giver", state="freezing",
                       main_id=main.account(work)["id"])
        store.set_move(back, "sent")
        store.set_move(back, "took")
        for _ in range(2):
            laptop.link._tell_swaps(laptop.engine.clock())
        told, = self.windows(laptop, "swapped")
        self.assertEqual(told["title"], f"Swapped {main.account(work)['label']} for {spare['label']}")
        self.assertEqual(self.notices(laptop, "swap"), [("info", "claude_cli", {
            "main": "Main", "old": main.account(work)["label"], "new": spare["label"]}, ["dismiss"])])
        self.assertEqual(laptop.link._swaps(laptop.engine.clock() + service_module.SWAP_NOTICE + 1), [])
        self.assertEqual(laptop.engine.action("link-dismiss", {"kind": "swap"}), {})
        self.assertEqual(self.notices(laptop, "swap"), [])
        self.assertEqual(self.notices(main, "swap"), [])

    def test_a_restore_on_the_main_mac_is_said_there_and_in_its_view(self):
        """§6.11 step 7 and §8.1's table: the notice `restored` on the Mac whose folder was put back, and the Main Mac's
        own in the view a Linked Mac has of it (its item comes with the deck), not in that Mac's own list. Put away on
        the Main Mac, it goes from both."""
        rig, main, laptop, work = self.linked()
        label = main.account(work)["label"]

        def in_view():
            rig.pass_time(protocol.DECK_GAP)
            main.engine.bump()
            rig.run()
            view = laptop.engine.snapshot(main=True)
            self.assertEqual(contract.validate_state(view), [])
            return [(item["args"]["mac"], item["args"]["labels"]) for item in view["needs"]["items"]
                    if item["kind"] == "restored"]
        main.link._keep_restored({"away": [label], "signin": [], "other": "Laptop"})
        main.engine.bump()
        self.assertEqual(self.notices(main, "restored"), [("info", None, {
            "mac": "Main", "labels": [label], "signin": [], "other": "Laptop"}, ["dismiss"])])
        self.assertEqual(in_view(), [("Main", [label])])
        self.assertEqual(self.notices(laptop, "restored"), [])
        self.assertEqual(main.engine.action("link-dismiss", {"kind": "restored"}), {})
        self.assertEqual(self.notices(main, "restored"), [])
        self.assertEqual(in_view(), [])


class TickTests(RigTestCase):
    """LinkService.tick: each part runs whatever the one before it raised, as the engine's own parts do."""
    service = LinkService

    def test_a_part_that_fails_stops_no_other(self):
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        rig.run()
        with mock.patch.object(service_module.merge_module, "step", side_effect=AttributeError("queue")), \
                mock.patch.object(laptop.link, "_tell_silence") as silence, \
                mock.patch.object(laptop.link, "_show_requests") as requests, \
                mock.patch.object(service_module.diagnostics, "log_exception") as logged:
            for _ in range(3):
                laptop.link.tick(laptop.engine.clock(), None)
        self.assertEqual((silence.call_count, requests.call_count), (3, 3))
        failed = [(call.args[0], call.kwargs["part"], type(call.args[1])) for call in logged.call_args_list
                  if call.args[0] == "link.tick_failed"]
        self.assertEqual(failed, [("link.tick_failed", "merge", AttributeError)])      # once until it runs again
        with mock.patch.object(service_module.merge_module, "step", side_effect=AssertionError("loud")), \
                mock.patch.object(laptop.link, "_show_requests") as requests:
            with self.assertRaises(AssertionError):     # safe mode: loud, once the other parts have run
                laptop.link.tick(laptop.engine.clock(), None)
        requests.assert_called_once()


class EngineAskTests(RigTestCase):
    """What the moves asked of the engine (reports/P3.md, "Asks for P4"): no read of a sign-in on its way, the update
    window under a public name, and a switch that leaves its telling to whoever asked for it."""
    service = LinkService
    WORK, SPARE = "work@example.test", "spare@example.test"

    def test_an_account_this_mac_gives_is_not_read(self):
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        main.add("claude_cli", self.WORK, live=True)
        spare = main.add("claude_cli", self.SPARE)
        key, store = main.account(spare)["id"], main.link.store
        self.assertIn(key, [target.id for target in main.engine.targets()])
        move = "ab" * 16
        store.add_move(move, kind="lend", provider="claude_cli", identity=spare.identity, giver=main.id,
                       receiver=laptop.id, epoch=store.next_epoch(), side="giver", state="freezing")
        self.assertEqual(main.link.giving(), {("claude_cli", spare.identity)})
        self.assertNotIn(key, [target.id for target in main.engine.targets()])
        with self.assertRaises(DeckError) as refused:
            main.engine.action("refresh", {"id": key})
        self.assertEqual((refused.exception.code, str(refused.exception)), ("busy", cli_accounts.ON_THE_MOVE))
        self.assertEqual(laptop.link.giving(), set())             # the receiver gives nothing
        store.set_move(move, "aborted")
        self.assertEqual(main.link.giving(), set())
        self.assertIn(key, [target.id for target in main.engine.targets()])

    def test_the_update_window_has_a_public_name(self):
        rig = self.rig(moves=SmallMoves)
        mac = rig.mac("Main")
        self.assertFalse(mac.engine.updating())
        with mock.patch.object(mac.engine.updates, "_updating", return_value=True):
            self.assertTrue(mac.engine.updating())

    def test_a_quiet_switch_leaves_its_telling_to_whoever_asked(self):
        rig = self.rig(moves=SmallMoves)
        mac = rig.mac("Main")
        work = mac.add("claude_cli", self.WORK, live=True)
        spare = mac.add("claude_cli", self.SPARE)

        def switch(signin, **how):
            op = CLISwitch(mac.engine, mac.account(signin)["id"], kind="link", reason="It is on this Mac now.")
            vars(op).update(how)
            mac.engine.submit(op)
            mac.engine.runner.wait(30)
            self.assertEqual(mac.engine.active_identity["claude_cli"], signin.identity)
            return [alert["title"] for alert in mac.engine.store.alerts(include_dismissed=True, limit=1000)
                    if alert["kind"] == "switch_result"]

        self.assertEqual(switch(spare, quiet=True), [])
        told, = switch(work)                                      # any other switch says itself, as before
        self.assertTrue(told.startswith("Switched Claude Code to "), told)


if __name__ == "__main__":
    unittest.main()
