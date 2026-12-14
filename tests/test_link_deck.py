"""The deck the Main Mac builds (SPEC §5.1) and the requests a Linked Mac sends it (§5.3), on the real LinkService in
the rig of made-up Macs (tests/link_rig.py)."""
from tests.link_rig import RigTestCase        # first: it turns safe mode on

import copy
import threading
import time
import unittest
from unittest import mock

from accountdeck import contract
from accountdeck.core import DeckError
from accountdeck.link import deck, protocol, service as service_module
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


if __name__ == "__main__":
    unittest.main()
