"""Where an action runs and what the link answers (SPEC §5.3, §8.3), on the demo's two Macs: a Linked Mac shows its Main
Mac's view and asks it, refuses with the spec's sentence what belongs elsewhere, and every link action answers in its
documented shape, with plans that are good once and for 300 s."""
import tempfile
import unittest

import tests.helpers  # noqa: F401  (safe mode before accountdeck loads)

from accountdeck import alerts, contract, demo, fixtures
from accountdeck.core import DeckError
from accountdeck.link import protocol
from accountdeck.link.service import HERE_ONLY, LINK_ACTIONS, SIGN_IN


class DemoCase(unittest.TestCase):
    def demo(self, scenario):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        engine = demo.build_demo(root.name, scenario, fixtures.BASE_NOW, start=False, inline=True)
        self.addCleanup(engine.stop)
        return engine

    def valid(self, engine):
        state = engine.snapshot()
        self.assertEqual(contract.validate_state(state), [])
        if state["link"]["role"] == "linked":
            self.assertEqual(contract.validate_state(engine.snapshot(main=True)), [])
        return state

    def act(self, engine, action, body=None):
        answer = engine.action(action, body or {})
        self.assertEqual(contract.validate_answer(action, answer), [], action)
        self.valid(engine)
        return answer

    def refused(self, engine, action, body, code, text=None):
        with self.assertRaises(DeckError) as refused:
            engine.action(action, body)
        self.assertEqual(refused.exception.code, code, str(refused.exception))
        if text is not None:
            self.assertEqual(str(refused.exception), text)

    def later(self, engine, seconds):
        engine.runner.wait(10)
        engine.clock.advance(seconds)
        engine.tick()
        return self.valid(engine)


def account(state, label, app="claude_cli"):
    return next(a for a in state["accounts"] if a["label"] == label and a["provider"] == app)


class RoutingTests(unittest.TestCase):
    def test_every_action_runs_somewhere_and_every_link_action_has_an_answer(self):
        known = set(protocol.REMOTE_ACTIONS) | set(HERE_ONLY) | set(SIGN_IN)
        self.assertEqual({name for name in contract.ACTIONS if not name.startswith("link-")} - known, set())
        link = {name for name in contract.ACTIONS if name.startswith("link-")}
        self.assertLessEqual(set(LINK_ACTIONS), link)
        self.assertEqual({name for name in link if not hasattr(demo._DemoLink, "_" + name.replace("-", "_"))}, set())
        self.assertEqual(set(alerts.LINK), set(contract.LINK_ALERTS))


class LinkedMacTests(DemoCase):
    def test_a_linked_mac_shows_its_main_mac_and_asks_it(self):
        engine = self.demo("link-linked")
        state = self.valid(engine)
        main = state["link"]["main"]["ref"]
        view = engine.snapshot(main=True)
        self.assertEqual(view["link"]["view"], {"ref": main, "name": "Mac Studio", "this": False, "role": "main"})
        alpha = account(state, "Alpha")
        self.assertTrue(alpha["remote"] and not alpha["switchable"])
        self.refused(engine, "rename", {"id": alpha["id"], "label": "Work"}, "unsupported",
                     "Choose Mac Studio at the top right to change Alpha.")
        self.refused(engine, "rename", {"id": alpha["id"], "label": "Work", "mac": fixtures.mac_ref(fixtures.AIR)},
                     "not_found", "That Mac isn’t linked any more.")
        engine.action("rename", {"id": alpha["id"], "label": "Work", "mac": main})
        self.assertEqual(account(engine.snapshot(main=True), "Work")["id"], alpha["id"])
        self.assertEqual(account(self.valid(engine), "Work")["id"], alpha["id"])
        self.assertEqual(self.act(engine, "remove-plan", {"id": alpha["id"], "mac": main})["plan"]["account"]["label"],
                         "Work")
        self.assertIn("plan", engine.action("switch-plan", {"provider": "claude_cli", "id": alpha["id"], "mac": main}))
        self.assertEqual(engine.history(alpha["id"], None, 50, mac=main)["account"],
                         engine.history(alpha["id"], None, 50)["account"])
        engine.update_settings({"cli_threshold": 85}, mac=main)
        self.assertEqual((engine.snapshot()["settings"]["cli_threshold"],
                          engine.snapshot(main=True)["settings"]["cli_threshold"]), (85, 85))

    def test_while_the_main_mac_cant_be_reached_nothing_is_asked_of_it(self):
        engine = self.demo("link-offline")
        state = self.valid(engine)
        main, alpha = state["link"]["main"]["ref"], account(state, "Alpha")
        self.refused(engine, "switch-plan", {"provider": "claude_cli", "id": alpha["id"], "mac": main}, "network",
                     "Can’t reach Mac Studio.")
        with self.assertRaises(DeckError) as refused:
            engine.update_settings({"cli_threshold": 85}, mac=main)
        self.assertEqual(str(refused.exception), "Can’t reach Mac Studio, so this setting can’t change now.")
        beta = account(state, "Beta")
        self.refused(engine, "link-give-back", {"account": beta["id"]}, "confirm_required")
        self.act(engine, "link-give-back", {"account": beta["id"], "anyway": True})
        self.refused(engine, "link-unlink", {}, "confirm_required")

    def test_a_borrowed_account_comes_and_goes_back(self):
        engine = self.demo("link-linked")
        state = self.valid(engine)
        epsilon, beta = account(state, "Epsilon"), account(state, "Beta")
        self.assertEqual((epsilon["place"], epsilon["link_actions"]), ("main", ["use_here"]))
        self.act(engine, "link-borrow", {"provider": "claude_cli", "account": epsilon["id"], "swap_for": beta["id"]})
        for _ in range(3):
            state = self.later(engine, 4)
        here = [(a["label"], a["active"]) for a in state["accounts"] if a["place"] == "here"]
        self.assertIn(("Epsilon", True), here)
        self.assertNotIn("Beta", dict(here))
        self.assertEqual([n["kind"] for n in state["link"]["notice"]], ["swap"])
        epsilon = account(state, "Epsilon")
        self.assertIn("waiting", self.act(engine, "link-give-back", {"account": epsilon["id"]}))
        for _ in range(4):
            state = self.later(engine, 6)
        self.assertEqual(account(state, "Epsilon")["place"], "main")


class LinkActionTests(DemoCase):
    def test_the_main_mac_links_and_removes_a_mac(self):
        engine = self.demo("link-main")
        self.refused(engine, "link-borrow", {"provider": "claude_cli"}, "unsupported", "Do this on the Linked Mac.")
        self.assertTrue(self.act(engine, "link-invite")["text"].startswith(protocol.INVITE_PREFIX))
        state = self.later(engine, 7)
        self.assertNotIn(protocol.INVITE_PREFIX, repr(state))
        self.assertEqual(state["link"]["invite"]["state"], "code_needed")
        self.refused(engine, "link-confirm", {"code": "abc"}, "invalid")
        self.assertEqual(self.act(engine, "link-confirm", {"code": "ABCD-EFGH"}), {"ok": False, "tries_left": 4})
        self.assertTrue(self.act(engine, "link-confirm", {"code": fixtures.PAIRING_CODE})["ok"])
        air = fixtures.mac_ref(fixtures.AIR)
        plan = self.act(engine, "link-remove-plan", {"mac": air})["plan"]
        self.assertEqual([one["label"] for one in plan["holds"]], ["Kappa"])
        self.refused(engine, "link-remove", {"mac": air}, "confirm_required")
        self.act(engine, "link-remove", {"mac": air, "plan_id": plan["plan_id"]})
        self.refused(engine, "link-remove", {"mac": air, "plan_id": plan["plan_id"]}, "not_found")
        self.assertEqual(account(self.valid(engine), "Kappa")["place"], "nowhere")
        self.refused(engine, "link-stop-plan", {}, "invalid")

    def test_the_relay_and_moves_nobody_answers(self):
        engine = self.demo("link-relay-deleted")
        self.refused(engine, "link-relay-again", {"setup_token": "token"}, "invalid")
        plan = self.act(engine, "link-stop-plan")["plan"]
        self.refused(engine, "link-stop", {}, "confirm_required")
        self.act(engine, "link-stop", {"plan_id": plan["plan_id"]})
        self.assertEqual(self.valid(engine)["link"]["role"], "standalone")
        engine = self.demo("link-unknown")
        move = next(m for m in self.valid(engine)["link"]["moves"] if "forget" in m["actions"])
        plan = self.act(engine, "link-forget-plan", {"move": move["ref"]})["plan"]
        engine.clock.advance(protocol.PLAN_TTL + 1)
        self.refused(engine, "link-forget", {"move": move["ref"], "plan_id": plan["plan_id"]}, "stale_plan")

    def test_a_new_mac_joins_and_a_copied_one_decides(self):
        engine = self.demo("typical")
        self.refused(engine, "link-setup", {"carrier": {"kind": "relay", "url": "https://relay.example.workers.dev"}},
                     "invalid")
        self.act(engine, "link-setup", {"carrier": {"kind": "relay", "url": "https://relay.example.workers.dev"},
                                        "setup_token": "token"})
        self.assertEqual(self.valid(engine)["link"]["setup"]["state"], "main")
        engine = self.demo("link-pair-new")
        self.act(engine, "link-invite-cancel")
        self.assertEqual(self.act(engine, "link-join", {"invite": demo.INVITE}), {"state": "waiting"})
        self.assertEqual(self.later(engine, 4)["link"]["join"]["code"], fixtures.PAIRING_CODE)
        engine = self.demo("link-copied")
        self.refused(engine, "link-join", {"invite": demo.INVITE}, "busy",
                     "Quit Codex first. It still uses a sign-in that came from MacBook Pro.")
        plan = self.act(engine, "link-copy-use-plan")["plan"]
        self.assertEqual(([one["label"] for one in plan["keeps"]], [one["label"] for one in plan["signin"]]),
                         (["Alpha", "Beta"], ["Codex main"]))
        self.act(engine, "link-copy-use", {"plan_id": plan["plan_id"]})
        self.assertEqual(self.valid(engine)["link"]["connection"]["state"], "off")

    def test_a_linked_mac_reviews_its_own_accounts_first(self):
        engine = self.demo("link-merge")
        self.refused(engine, "link-borrow", {"provider": "codex"}, "invalid", "Review this Mac’s accounts first.")
        plan = self.act(engine, "link-merge-plan")["plan"]
        self.act(engine, "link-merge", {"plan_id": plan["plan_id"]})
        self.later(engine, 4)
        self.assertIsNone(self.later(engine, 9)["link"]["merge"])


class EngineFieldTests(DemoCase):
    def test_a_switch_shows_its_way_back_and_a_removal_from_afar_needs_its_plan(self):
        engine = self.demo("report")
        state = self.valid(engine)
        undo = state["report"]["undo"]
        self.assertEqual((undo["provider"], next(a["label"] for a in state["accounts"] if a["id"] == undo["account"])),
                         ("claude", "Alpha"))
        engine = self.demo("typical")
        state = self.valid(engine)
        self.assertEqual(set(state["providers"]["claude_cli"]["pool"]), {"counted", "five_left", "week_left"})
        gamma = account(state, "Gamma", "claude")
        self.refused(engine, "remove", {"id": gamma["id"], "via": fixtures.mac_id(fixtures.PRO)}, "confirm_required")
        plan = self.act(engine, "remove-plan", {"id": gamma["id"]})["plan"]
        engine.action("remove", {"id": gamma["id"], "via": fixtures.mac_id(fixtures.PRO), "plan_id": plan["plan_id"]})
        engine.runner.wait(10)
        self.assertNotIn(gamma["id"], [a["id"] for a in self.valid(engine)["accounts"]])


if __name__ == "__main__":
    unittest.main()
