"""Where an action runs and what the link answers (SPEC §5.3, §8.3), on the demo's two Macs: a Linked Mac shows its Main
Mac's view and asks it, refuses with the spec's sentence what belongs elsewhere, and every link action answers in its
documented shape, with plans that are good once and for 300 s."""
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.helpers import SyntheticTestCase, new_uuid, terminal_login

from accountdeck import alerts, contract, demo, fixtures
from accountdeck.core import RESTORED, DeckError, is_frozen
from accountdeck.link import moves, protocol, service, words
from accountdeck.link.keyring import NewerItem, Standing
from accountdeck.link.service import HERE_ONLY, LINK_ACTIONS, SIGN_IN
from accountdeck.platform.keychain import KeychainError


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
        # Every alert window of the contract has its words in alerts.LINK, and only those.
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


class BroughtTests(DemoCase):
    """An account another Mac added waits for the owner where it is kept (§0A A18 point 1, A21)."""

    def test_the_main_mac_uses_it_once_the_owner_accepts_it_there(self):
        engine = self.demo("link-added")
        state = self.valid(engine)
        lambda_, laptop, pro = account(state, "Lambda"), account(state, "Codex laptop", "codex"), fixtures.mac_ref(fixtures.PRO)
        self.assertEqual((lambda_["brought"]["mac"], lambda_["brought"]["accepted"]), (pro, False))
        self.assertFalse(lambda_["switchable"] or laptop["switchable"] or lambda_["recommended"])
        self.assertEqual([(i["args"]["email"], i["args"]["mac"]) for i in state["needs"]["items"]
                          if i["kind"] == "added"], [("lambda@example.test", "MacBook Pro"), (None, "MacBook Pro")])
        self.refused(engine, "switch", {"provider": "claude_cli", "id": lambda_["id"]}, "unsupported",
                     "Accept Lambda on Mac Studio first.")
        self.refused(engine, "switch-plan", {"provider": "codex", "id": laptop["id"]}, "unsupported",
                     "Accept Codex laptop on Mac Studio first.")
        accept = {"provider": "claude_cli", "ids": [lambda_["id"]]}
        self.refused(engine, "link-accept", {**accept, "via": fixtures.mac_id(fixtures.PRO)}, "unsupported",
                     "Do this on Mac Studio.")
        self.refused(engine, "link-accept", {**accept, "provider": "codex"}, "not_found")
        events = len(state["events"])
        self.assertEqual(self.act(engine, "link-accept", {**accept, "ids": [account(state, "Alpha")["id"]]}), {})
        self.assertEqual(len(self.valid(engine)["events"]), events)         # one that doesn't wait is no error
        self.assertEqual(self.act(engine, "link-accept", accept), {})
        self.assertEqual(self.act(engine, "link-accept", accept), {})       # a second click: nothing more
        state = self.valid(engine)
        self.assertTrue(account(state, "Lambda")["switchable"] and account(state, "Lambda")["brought"]["accepted"])
        self.assertEqual([event["message"] for event in state["events"][:2]],
                         ["Accepted lambda@example.test, which MacBook Pro added.",
                          "MacBook Pro added lambda@example.test."])
        # Stop Linking is for a Main Mac on its own: MacBook Pro is still linked.
        self.refused(engine, "link-stop-plan", {}, "invalid")
        # Remove This Mac names what it added; what nobody accepted goes with it, the rest stays.
        plan = self.act(engine, "link-remove-plan", {"mac": pro})["plan"]
        self.assertEqual([(row["label"], row["accepted"]) for row in plan["brought"]],
                         [("Iota", True), ("Lambda", True), ("Codex laptop", False)])
        self.assertEqual({key for row in plan["brought"] for key in row}, {"account", "label", "provider", "accepted"})
        self.act(engine, "link-remove", {"mac": pro, "plan_id": plan["plan_id"]})
        self.assertEqual({a["label"] for a in self.valid(engine)["accounts"]} & {"Iota", "Lambda", "Codex laptop"},
                         {"Iota", "Lambda"})

    def test_what_waits_goes_on_waiting_after_stop_linking(self):
        """Stop Linking deletes no account (§6.8, §0A A21 point 3): with accounts that wait, its plan names them, also
        when no Linked Mac is left, and they wait on the Mac on its own, where Use It Here works."""
        engine = self.demo("link-added")
        engine.link.shared.change(lambda world: world.update(macs={}))     # MacBook Pro has unlinked itself
        self.refused(engine, "link-stop", {}, "confirm_required")
        plan = self.act(engine, "link-stop-plan")["plan"]
        pro = fixtures.mac_ref(fixtures.PRO)
        self.assertEqual((plan["macs"], [(row["label"], row["mac"]) for row in plan["waiting"]]),
                         ([], [("Lambda", pro), ("Codex laptop", pro)]))
        self.assertEqual(self.act(engine, "link-stop", {"plan_id": plan["plan_id"]}), {})
        state = self.valid(engine)
        lambda_ = account(state, "Lambda")
        self.assertEqual((state["link"]["role"], lambda_["brought"]["mac"], lambda_["brought"]["accepted"]),
                         ("standalone", pro, False))
        self.refused(engine, "switch", {"provider": "claude_cli", "id": lambda_["id"]}, "unsupported",
                     "Accept Lambda on Mac Studio first.")
        self.assertEqual(self.act(engine, "link-accept", {"provider": "claude_cli", "ids": [lambda_["id"]]}), {})
        self.assertTrue(account(self.valid(engine), "Lambda")["switchable"])
        # Nothing waits and no Linked Mac is left: Stop Linking needs no plan.
        alone = self.demo("link-main-alone")
        self.assertEqual(self.act(alone, "link-stop"), {})

    def test_the_owner_is_told_what_another_mac_added_and_removed(self):
        """The scenario `link-added` (§11): the alert `added` of each account that waits, by its e-mail, and the alert
        `removed_afar` with its history line. A running demo shows `removed_afar` at once and leaves `added` to the
        alert engine, which raises it from the state once for each account another Mac added."""
        made_up = fixtures.example_state("link-added")
        self.assertEqual(contract.validate_state(made_up), [])
        self.assertEqual([(alert["window"], alert["title"]) for alert in made_up["alerts"]], [
            ("added", "MacBook Pro added an account"), ("added", "MacBook Pro added lambda@example.test"),
            ("removed_afar", "MacBook Pro removed Mu")])
        self.assertEqual([event["message"] for event in made_up["events"]][:3], [
            "MacBook Pro added lambda@example.test.", "MacBook Pro added an account.", "MacBook Pro removed Mu."])
        engine = self.demo("link-added")
        engine.update_settings({"quiet_hours": None})       # in some time zones the demo's moment is in them, and they wait
        self.assertEqual([alert["window"] for alert in self.valid(engine)["alerts"]], ["removed_afar"])
        for _ in range(3):                                  # past the alert engine's quiet start (alerts.HOLD)
            state = self.later(engine, alerts.HOLD)
        self.assertEqual(sorted(alert["title"] for alert in state["alerts"] if alert["window"] == "added"), [
            "MacBook Pro added an account", "MacBook Pro added iota@example.test",
            "MacBook Pro added lambda@example.test"])

    def test_the_mac_that_added_it_may_borrow_it(self):
        engine = self.demo("link-brought")
        state, main = self.valid(engine), fixtures.mac_ref(fixtures.MAIN_MAC)
        self.assertIs(state["link"]["accept_new"], True)        # the Main Mac's: its Add sheet says that it asks first
        lambda_ = account(engine.snapshot(main=True), "Lambda")
        self.assertEqual((lambda_["brought"]["mac"], lambda_["brought"]["accepted"]),
                         (fixtures.mac_ref(fixtures.PRO), False))
        self.refused(engine, "switch", {"provider": "claude_cli", "id": lambda_["id"], "mac": main}, "unsupported",
                     "Accept Lambda on Mac Studio first.")
        self.refused(engine, "link-accept", {"provider": "claude_cli", "ids": [lambda_["id"]], "mac": main},
                     "unsupported", "Do this on Mac Studio.")
        engine.update_settings({"link_accept_new": False}, mac=main)        # this Mac's own, never the Main Mac's
        self.assertIs(engine.link.theirs.prefs.get("link_accept_new"), True)
        with self.assertRaises(DeckError) as refused:
            engine.link.theirs.link.serve("settings", {"patch": {"link_accept_new": False}}, fixtures.mac_id(fixtures.PRO))
        self.assertEqual((refused.exception.code, str(refused.exception)), ("invalid", "These settings belong to each Mac."))
        self.assertIs(self.valid(engine)["link"]["accept_new"], True)
        engine.link.theirs.update_settings({"link_accept_new": False})
        self.assertIs(self.valid(engine)["link"]["accept_new"], False)
        self.assertIn("use_here", account(state, "Lambda")["link_actions"])
        self.act(engine, "link-borrow", {"provider": "claude_cli", "account": account(state, "Lambda")["id"]})


class BroughtAloneTests(SyntheticTestCase):
    def test_what_another_mac_added_waits_on_a_mac_on_its_own_too(self):
        """The mark is the row's (§3.1, §0A A21 point 3, A23): a link that ended leaves it waiting, and link-accept works
        here, with no ledger item to follow. A mark from a restore names no Mac: "another Mac"."""
        engine = self.make_engine()
        key = self.save_terminal(engine, *terminal_login(new_uuid(), "spare@example.test", token="spare"))
        other = self.save_terminal(engine, *terminal_login(new_uuid(), "other@example.test", token="other"))
        row, pro, now = engine.store.account(key), "b2" * 16, engine.clock()
        # as Moves writes it at R5 (the fingerprint is the moves' own)
        engine.store.update(key, flags={**row["flags"], "brought": {
            "mac": pro, "name": "MacBook Pro", "at": now, "accepted": None, "fingerprint": "ab" * 8}})
        engine.store.update(other, flags={**engine.store.account(other)["flags"], "brought": {
            "mac": None, "name": None, "at": now - 60, "accepted": None}})
        engine.link.added(key)
        engine.link.added(other)
        self.assertEqual(engine.link.waiting("claude_cli"), {row["identity"], engine.store.account(other)["identity"]})
        state = engine.snapshot()                            # safe mode: an invalid state raises AssertionError
        self.assertIs(state["link"]["accept_new"], True)
        spare, by = (next(a for a in state["accounts"] if a["id"] == one) for one in (key, other))
        self.assertEqual(spare["brought"], {"mac": protocol.short_ref("mac", pro), "at": now, "accepted": False})
        self.assertEqual(by["brought"], {"mac": None, "at": now - 60, "accepted": False})
        self.assertFalse(spare["switchable"] or spare["recommended"] or by["switchable"])
        self.assertEqual(sorted(i["args"]["email"] for i in state["needs"]["items"] if i["kind"] == "added"),
                         ["other@example.test", "spare@example.test"])
        self.assertEqual([event["message"] for event in state["events"][:2]],
                         ["Another Mac added other@example.test.", "MacBook Pro added spare@example.test."])
        with self.assertRaises(DeckError) as refused:
            engine.action("switch", {"provider": "claude_cli", "id": key})
        self.assertEqual(str(refused.exception), f"Accept {spare['label']} on Test Mac first.")
        with self.assertRaises(DeckError) as refused:
            engine.action("link-accept", {"provider": "claude_cli", "ids": [key], "via": pro})
        self.assertEqual(refused.exception.code, "unsupported")
        with self.assertRaises(DeckError) as refused:
            engine.action("link-accept", {"provider": "claude_cli", "ids": [key, "acc_gone"]})
        self.assertEqual(refused.exception.code, "not_found")
        ledger = engine.link.store.ledger()
        self.assertEqual(engine.action("link-accept", {"provider": "claude_cli", "ids": [key, key]}), {})
        accepted = engine.store.account(key)["flags"]["brought"]["accepted"]
        self.assertEqual(engine.action("link-accept", {"provider": "claude_cli", "ids": [key]}), {})   # no error
        mark = engine.store.account(key)["flags"]["brought"]
        self.assertGreaterEqual(accepted, now)                  # when the owner accepted it
        self.assertEqual((mark["accepted"], mark["name"], engine.link.store.ledger()), (accepted, "MacBook Pro", ledger))
        state = engine.snapshot()
        spare = next(a for a in state["accounts"] if a["id"] == key)
        self.assertTrue(spare["switchable"] and spare["brought"]["accepted"])
        self.assertEqual(engine.link.waiting(), {engine.store.account(other)["identity"]})
        self.assertEqual([event["message"] for event in state["events"][:2]],
                         ["Accepted spare@example.test, which MacBook Pro added.",
                          "Another Mac added other@example.test."])
        engine.update_settings({"link_accept_new": False})
        self.assertIs(engine.snapshot()["link"]["accept_new"], False)


class LinkedRemoveTests(SyntheticTestCase):
    """The code review's F4 (§5.3, §0A A5): on a Linked Mac an account that it has from the Main Mac, or is sending there,
    is the Main Mac's to remove. The local removal never runs, so a return under way can't lose the only copy."""

    def test_a_return_under_way_keeps_its_sign_in(self):
        engine, me, main = self.make_engine(), "a1" * 16, "b2" * 16
        keys = {label: self.save_terminal(engine, *terminal_login(new_uuid(), f"{label}@example.test", token=label))
                for label in ("work", "borrowed", "own")}
        rows, link = {label: engine.store.account(key) for label, key in keys.items()}, engine.link
        link.store.set_meta(role="linked", mac=me, main=main, name="MacBook Pro", group="c3" * 16)
        link.store.add_peer(main, name="Mac Studio", role="main", x25519=bytes(32), ed25519=bytes(32),
                            pv_min=protocol.PV_MIN, pv_max=protocol.PV_MAX)
        link.role = "linked"
        for label, status in (("work", "held"), ("borrowed", "kept"), ("own", "unmerged")):
            link.store.set_account("claude_cli", rows[label]["identity"], holder=me, status=status, epoch=3,
                                   main_id=None if label == "own" else "acc_" + label)
        # The review's steps: Work goes back to the Main Mac and waits in Seal, its row still usable here.
        link.store.add_move("cd" * 16, kind="return", provider="claude_cli", identity=rows["work"]["identity"], giver=me,
                            receiver=main, epoch=4, side="giver", state="freezing")
        for label in ("work", "borrowed"):
            with self.subTest(label=label):
                answer = engine.action("remove-plan", {"id": keys[label]})
                self.assertEqual(contract.validate_answer("remove-plan", answer), [])
                self.assertEqual(answer["plan"]["blockers"], [{"code": "unsupported", "message": (
                    f"Choose Mac Studio at the top right to change {rows[label]['label']}.")}])
                with self.assertRaises(DeckError) as refused:
                    engine.action("remove", {"id": keys[label], "plan_id": answer["plan"]["plan_id"]})
                self.assertEqual(refused.exception.code, "unsupported")
                self.assertTrue(engine.vault.path(keys[label]).exists())        # the only copy here stays
                self.assertIsNotNone(engine.store.account(keys[label]))
        # A sign-in of its own that isn't merged yet is on no other list: it is this Mac's to remove.
        self.assertEqual(engine.action("remove-plan", {"id": keys["own"]})["plan"]["blockers"], [])

    def test_a_return_sent_keeps_its_link_out(self):
        """The review's F2 as it tried it (§0A A27 point 1): the return is `sent`, the row here is frozen, and the only
        copy is this Mac's `link-out`. Remove is refused, so a "declined" later has a row to put the sign-in back into."""
        engine, me, main, move = self.make_engine(), "a1" * 16, "b2" * 16, "cd" * 16
        key = self.save_terminal(engine, *terminal_login(new_uuid(), "work@example.test", token="work"))
        row, link = engine.store.account(key), engine.link
        link.store.set_meta(role="linked", mac=me, main=main, name="MacBook Pro", group="c3" * 16)
        link.store.add_peer(main, name="Mac Studio", role="main", x25519=bytes(32), ed25519=bytes(32),
                            pv_min=protocol.PV_MIN, pv_max=protocol.PV_MAX)
        link.role = "linked"
        link.store.set_account("claude_cli", row["identity"], holder=me, status="held", epoch=3, main_id="acc_work")
        link.store.add_move(move, kind="return", provider="claude_cli", identity=row["identity"], giver=me,
                            receiver=main, epoch=4, side="giver", state="freezing")
        link.store.set_move(move, "sent")
        engine.vault.put("link-out-" + move, {"v": 1, "move": move, "record": engine.vault.get(key)})
        engine.store.update(key, owner="moved")
        engine.vault.remove(key)
        answer = engine.action("remove-plan", {"id": key})
        self.assertEqual(answer["plan"]["blockers"], [{"code": "unsupported", "message": (
            f"Choose Mac Studio at the top right to change {row['label']}.")}])
        with self.assertRaises(DeckError) as refused:
            engine.action("remove", {"id": key, "plan_id": answer["plan"]["plan_id"]})
        self.assertEqual(refused.exception.code, "unsupported")
        self.assertEqual(engine.store.account(key)["owner"], "moved")
        self.assertIsNotNone(engine.vault.get("link-out-" + move))


class Ring:
    """Keyring as LinkService.recover asks it, for a start (§6.11): `check` answers `standing`, or raises `error`, and
    every write is written down."""

    def __init__(self, standing=None, error=None):
        self.standing, self.error, self.writes = standing or Standing("none", "none"), error, []
        self.keychain, self.account = None, "test"
        self.copy = self.standing.keys == "copied"      # until Use Them Here is through

    def copied(self, store):
        return self.copy

    def check(self, store, epoch_of=None):
        if self.error is not None:
            raise self.error
        return self.standing

    def load(self):
        return self.standing.doc

    def load_ledger(self):
        return self.standing.ledger

    def record(self, store):
        self.writes.append("record")

    def delete(self):
        self.writes.append("delete")

    def save(self, doc):
        self.writes.append("save")

    def reserve(self, store, top):
        self.writes.append("reserve")

    def settled(self, store):
        return True


class StartTests(SyntheticTestCase):
    """The link's part of a start (§6.11): `recover` before the engine's own steps, which wait while the keychain can't
    be read; a Mac that was never linked starts as 2.3.0 did."""

    def start(self, ring=None, **kwargs):
        with mock.patch.object(service, "Keyring", lambda _folder, **_options: ring or Ring()):
            return self.make_engine(**kwargs)

    def test_a_mac_that_was_never_linked_starts_as_before(self):
        """2.3.0: no thread, no carrier, no keychain item. With the keyring of safe mode, which may read no keychain
        (only a test's), and with one that finds neither item."""
        for ring in (None, Ring()):
            with self.subTest(ring=ring):
                engine = self.make_engine() if ring is None else self.start(ring)
                link = engine.link
                self.assertTrue(engine.started and link.ready)
                self.assertEqual((link.role, link.carrier, link.copied, link.newer, link.keys_missing, engine.holds),
                                 ("standalone", None, False, False, False, set()))
                link.start()
                engine.tick()
                self.assertEqual([thread.name for thread in threading.enumerate() if thread.name.startswith("ad2-link")],
                                 [])
                self.assertEqual(ring.writes if ring else [], [])
                state = engine.snapshot()                    # safe mode: an invalid state raises AssertionError
                self.assertEqual((state["link"]["role"], state["link"]["connection"]["state"]), ("standalone", "off"))
                engine.stop()

    def test_a_locked_keychain_holds_the_start_until_it_opens(self):
        """An item that can't be read: the engine's steps wait, readings are held, and every switch, save, renewal,
        Add and move is refused as busy, each tick asking again. The page still has its state."""
        ring = Ring(error=KeychainError("The keychain is locked.", "locked"))
        with mock.patch.object(service.keychain, "attributes", return_value=b"an item") as attributes:
            engine = self.start(ring)
        attributes.assert_called()
        self.assertFalse(engine.started or engine.link.ready)
        self.assertIn("link", engine.holds)
        for action, body in (("switch", {"provider": "claude_cli", "id": "acc_x"}), ("capture", {"provider": "claude_cli"}),
                             ("refresh", {"id": "acc_x"}), ("add", {"provider": "codex"}),
                             ("link-borrow", {"provider": "claude_cli"}), ("link-accept", {"provider": "codex", "ids": []})):
            with self.assertRaises(DeckError) as refused:
                engine.action(action, body)
            self.assertEqual((refused.exception.code, str(refused.exception)), ("busy", words.KEYCHAIN_WAIT), action)
        engine.snapshot()
        engine.tick()                                       # still locked
        self.assertFalse(engine.started)
        ring.error = None                                   # unlocked: the next tick goes on
        engine.tick()
        self.assertTrue(engine.started and engine.link.ready)
        self.assertNotIn("link", engine.holds)
        self.assertEqual(ring.writes, [])

    def test_a_locked_keychain_without_an_item_holds_nothing_up(self):
        ring = Ring(error=KeychainError("The keychain is locked.", "locked"))
        with mock.patch.object(service.keychain, "attributes", return_value=None):
            engine = self.start(ring)
        self.assertTrue(engine.started)
        self.assertEqual((engine.link.role, engine.holds), ("standalone", set()))

    def test_an_item_of_a_newer_accountdeck_is_left_alone(self):
        """The accounts work as the database says, no note is sent and nothing is written over (§6.11)."""
        ring = Ring(error=NewerItem())
        with mock.patch.object(moves.Moves, "recover") as recover:
            engine = self.start(ring)
        recover.assert_not_called()
        self.assertTrue(engine.started and engine.link.newer)
        self.assertEqual((engine.link.role, engine.link.carrier, ring.writes), ("standalone", None, []))

    def test_a_copied_mac_freezes_what_came_along_and_runs_without_its_link(self):
        standing = Standing("copied", "none")
        with mock.patch.object(moves.Moves, "freeze_copy", create=True) as freeze:
            engine = self.start(Ring(standing))
        freeze.assert_called_once_with(standing)
        self.assertTrue(engine.started and engine.link.copied)
        self.assertEqual(engine.link.role, "standalone")

    COPY_META = {"mac": "MacBook Pro", "at": 0, "hw": "hw", "cleaned": True, "decided": False,
                 "live": {app: {"state": "none", "account": None} for app in protocol.LINK_PROVIDERS}}

    def a_copy(self):
        """A copy of a Linked Mac, started: Moves.freeze_copy writes what C1 to C3 would have (a stand-in), and the
        Ring says `copied` until Use Them Here is through."""
        ring = Ring(Standing("copied", "none"))

        def freeze(their, _standing):
            their.store.set_meta(copied=self.COPY_META)
        with mock.patch.object(moves.Moves, "freeze_copy", freeze, create=True):
            engine = self.start(ring)
        return engine, ring

    def copy_shown(self, engine):
        state = engine.snapshot()
        self.assertEqual(contract.validate_state(state), [])
        return (engine.link.copied, state["link"]["connection"]["state"],
                [notice["kind"] for notice in state["link"]["notice"]])

    def use_them_here(self, engine, **copy_use):
        """Use Them Here as the page asks it: its plan (a stand-in without accounts), then the action, with Moves.copy_use
        patched by `copy_use`."""
        plan = {"mac": "MacBook Pro", "was_main": False, "keeps": [], "signin": []}
        with mock.patch.object(moves.Moves, "copy_plan", create=True, return_value=plan):
            planned = engine.action("link-copy-use-plan", {})["plan"]
        with mock.patch.object(moves.Moves, "copy_use", create=True, **copy_use):
            return engine.action("link-copy-use", {"plan_id": planned["plan_id"]})

    def test_after_use_them_here_the_mac_says_it_is_on_its_own_at_once(self):
        """reports/P3-copied.md ask 9: Use Them Here, and a start that finds it decided and finishes it in `freeze_copy`,
        leave no copy: the state says so without a restart."""
        engine, ring = self.a_copy()
        self.assertEqual(self.copy_shown(engine), (True, "copied", ["copied"]))

        def use(their):
            ring.copy = False
            their.store.set_meta(copied={**self.COPY_META, "decided": True})
        self.assertEqual(self.use_them_here(engine, new=use), {})
        self.assertEqual(self.copy_shown(engine), (False, "off", []))
        engine.stop()
        ring = Ring(Standing("copied", "none"))     # a start after a crash between C4's two writes: freeze_copy finishes it

        def finish(_moves, _standing):
            ring.copy = False
        with mock.patch.object(moves.Moves, "freeze_copy", finish, create=True):
            engine = self.start(ring)
        self.assertEqual((engine.started, engine.link.role, self.copy_shown(engine)),
                         (True, "standalone", (False, "off", [])))

    def test_use_them_here_while_the_move_thread_cannot_take_it_answers_busy(self):
        """§0A A32 point 4: Moves.copy_use runs on the move thread and answers `busy` when that thread can't take it now.
        The page gets it as any busy answer, and the Mac is still a copy."""
        engine, _ring = self.a_copy()
        busy = DeckError("AccountDeck is busy. Try again in a minute.", "busy")
        with self.assertRaises(DeckError) as answer:
            self.use_them_here(engine, side_effect=busy)
        self.assertEqual(answer.exception.code, "busy")
        self.assertEqual(self.copy_shown(engine), (True, "copied", ["copied"]))

    def test_what_a_restore_put_away_is_said_until_the_owner_puts_it_away(self):
        """§6.11 step 7: Moves.restore writes the history line and raises the alert; the notice `restored` is the
        service's, from what the restore answers, and stays after a restart until `link-dismiss` puts it away. It names
        every account the answer names, however many: in `labels` those put away, in `signin` those that ask for a new
        sign-in, also when nothing was put away (§0A A31 point 2). Its words are the alert's (alerts._restored). Here
        the link had ended before the folder was put back ("After the end of a link"), so a Mac on its own says it."""
        def restored(engine):
            state = engine.snapshot()
            self.assertEqual(contract.validate_state(state), [])
            return [(notice["args"], notice["actions"]) for notice in state["link"]["notice"] if notice["kind"] == "restored"]

        def text(engine):
            said, = (notice["text"] for notice in engine.snapshot()["link"]["notice"] if notice["kind"] == "restored")
            return said

        def worded(told):
            alert = alerts.link_alert("restored", 0, mac=name, labels=told["away"], signin=told["signin"],
                                      other=told["other"])
            return f"{alert['title']}. {alert['message']}"

        told = {"away": ["Work"], "signin": ["Spare"], "other": "MacBook Pro"}
        with mock.patch.object(moves.Moves, "restore", create=True, return_value=told) as restore:
            engine = self.start(Ring(Standing("none", "restored")))
        restore.assert_called_once()
        name = engine.link.name()
        said = [({"mac": name, "labels": ["Work"], "signin": ["Spare"], "other": "MacBook Pro"}, ["dismiss"])]
        self.assertEqual((engine.link.role, restored(engine)), ("standalone", said))
        self.assertEqual(text(engine), worded(told))
        self.assertTrue(text(engine).startswith(f"AccountDeck’s data on {name} was restored from a copy. It still held "
                                                "Work, which is on MacBook Pro. That old sign-in was put away."))
        engine.stop()
        engine = self.start()                               # a restart: nothing to put right this time
        self.assertEqual(restored(engine), said)
        self.assertEqual(engine.action("link-dismiss", {"kind": "restored"}), {})
        self.assertEqual(restored(engine), [])
        engine.stop()
        with mock.patch.object(moves.Moves, "restore", create=True, return_value={"away": [], "signin": [], "other": None}):
            engine = self.start(Ring(Standing("none", "restored")))
        self.assertEqual(restored(engine), [])              # nothing put away and nothing asks: nothing to say
        engine.stop()
        many = {"away": ["Work", "Home", "Old", "Team", "Lab"], "signin": ["Spare", "Side", "Night"], "other": None}
        alone = {"away": [], "signin": ["Spare"], "other": None}        # nothing put away, and one account asks
        for told in (many, alone):
            with mock.patch.object(moves.Moves, "restore", create=True, return_value=told):
                engine = self.start(Ring(Standing("none", "restored")))
            self.assertEqual(restored(engine), [({"mac": name, "labels": told["away"], "signin": told["signin"],
                                                  "other": None}, ["dismiss"])])
            self.assertEqual(text(engine), worded(told))
            self.assertEqual(engine.action("link-dismiss", {"kind": "restored"}), {})
            self.assertEqual((restored(engine), engine.prefs.get("link_restored")), ([], {}))     # both lists go
            engine.stop()

    def test_what_a_restore_of_the_database_lost_comes_back_first(self):
        """The rows of accounts added since the backup come back before the ledger item is asked (`_readopt`). One the
        item says waits for the owner waits again, brought by "another Mac" (§3.4, §0A A21); the very sign-in of a
        `link-in` comes back frozen (§0A A14)."""
        engine = self.make_engine()
        waits = self.save_terminal(engine, *terminal_login(new_uuid(), "waits@example.test", token="waits"))
        moving = self.save_terminal(engine, *terminal_login(new_uuid(), "moving@example.test", token="moving"))
        rows = {key: engine.store.account(key) for key in (waits, moving)}
        for key in rows:
            engine.store.remove(key)                        # the backup is older than these two: the vault keeps them
        engine.store.set_setting(RESTORED, {"why": "test", "at": engine.clock(), "backup_at": engine.clock() - 600})
        engine.stop()
        ref = protocol.account_ref("claude_cli", rows[waits]["identity"])
        ledger = SimpleNamespace(held={ref: SimpleNamespace(waits=True)})

        def arriving(_moves, provider, record):
            return record.get("identity") == rows[moving]["identity"]
        with mock.patch.object(moves.Moves, "arriving", arriving):
            engine = self.start(Ring(Standing("none", "none", None, ledger)))
        back = {key: engine.store.account(key) for key in rows}
        self.assertEqual(back[waits]["flags"]["brought"], {"mac": None, "name": None, "at": back[waits]["flags"]["brought"]["at"],
                                                           "accepted": None})
        self.assertFalse(is_frozen(back[waits]))
        self.assertEqual(back[moving]["owner"], "moved")
        self.assertNotIn("brought", back[moving]["flags"])
        self.assertEqual(engine.link.waiting("claude_cli"), {rows[waits]["identity"]})
        self.assertEqual(engine._restored["back"], 2)
        self.assertEqual(engine.snapshot()["link"]["role"], "standalone")

    def test_a_moves_transaction_is_the_links_to_settle(self):
        """The engine's recovery scan leaves out a transaction that carries `link_move` (§6.11): Recover never sees it,
        whoever scans (Claude Desktop's check sets the list too)."""
        engine = self.make_engine()
        engine.vault.put("transaction-" + "cd" * 16, {"status": "prepared", "link_move": "ab" * 16,
                                                     "provider": "claude_cli"})
        engine.recovery = engine._scan_recovery()
        self.assertEqual((engine.recovery, engine.recovering("claude_cli")), ([], False))
        engine.vault.put("transaction-" + "ef" * 16, {"status": "prepared", "provider": "codex"})
        engine.recovery = engine._scan_recovery()
        self.assertEqual((engine.recovery, engine.recovering("claude_cli")), (["transaction-" + "ef" * 16], False))
        self.assertTrue(engine.recovering("codex"))

    def test_a_wake_tells_the_link(self):
        """A sleep the two clocks show (`_check_resume`) opens a new connection (§4.10)."""
        wall, awake = [1000.0], [50.0]
        engine = self.make_engine(real_time=lambda: wall[0], real_monotonic=lambda: awake[0], real_uptime=lambda: wall[0])
        with mock.patch.object(engine.link, "woke") as woke:
            wall[0] += 5
            awake[0] += 5
            engine.tick()
            woke.assert_not_called()
            wall[0] += 3600                                 # asleep for an hour
            engine.tick()
            woke.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
