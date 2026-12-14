"""The deck the Main Mac builds (SPEC §5.1), the requests a Linked Mac sends it (§5.3) and the `link-*` actions (§8.3),
on the real LinkService in the rig of made-up Macs (tests/link_rig.py)."""
from tests.link_rig import RELAY, SETUP_TOKEN, RigTestCase        # first: it turns safe mode on

import copy
import threading
import time
import unittest
from unittest import mock

from accountdeck import contract
from accountdeck.core import DeckError
from accountdeck.link import deck, protocol, service as service_module, words
from accountdeck.link.moves import Moves
from accountdeck.link.service import LinkService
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
        rig.link(main, laptop)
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


if __name__ == "__main__":
    unittest.main()
