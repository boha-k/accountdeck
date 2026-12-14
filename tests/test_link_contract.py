"""What the link puts in /api/state (SPEC §8) and in its notes (§4.5): every example state is valid, a Mac that is not
linked shows what 2.3 showed, the contract refuses a state that would mislead (a button that cannot work here, an
account held elsewhere offered for use, an invite in the page's reach), and a note is read whole or not at all."""
import base64
import copy
import unittest
from unittest import mock

from tests.helpers import SyntheticTestCase, new_uuid, terminal_login

from accountdeck import contract, fixtures
from accountdeck.config import LOCAL_SETTINGS, SETTINGS_SCHEMA
from accountdeck.contract import validate_state
from accountdeck.core import DeckError
from accountdeck.fixtures import LINK_SCENARIOS, example_state
from accountdeck.link import protocol
from accountdeck.link.service import ACCOUNT_DEFAULTS, standalone_state

MAIN, PRO = "a1" * 16, "b2" * 16


class LinkStateTests(SyntheticTestCase):
    def test_both_states_of_every_scenario_are_valid_also_with_fifty_accounts(self):
        self.assertEqual(len(LINK_SCENARIOS), 28)
        many = {f"Claude {n:02d}": (None if n % 7 == 0 else ((n * 37) % 101, 600 + n * 400),
                                    ((n * 13 + 7) % 101, 3600 + (n * 104729) % 590000)) for n in range(1, 26)}
        codex = {f"Codex {n:02d}": ((n * 17) % 101 and ((n * 17) % 101, 900 + n * 900), ((n * 29) % 101, 7200 + n * 30000))
                 for n in range(1, 14)}
        for scenarios, size in ((fixtures.SCENARIOS, None), (LINK_SCENARIOS, 50)):
            with mock.patch.object(fixtures, "_CLAUDE_CODE", {**fixtures._CLAUDE_CODE, **many} if size else
                                   fixtures._CLAUDE_CODE), \
                    mock.patch.object(fixtures, "_CODEX", {**fixtures._CODEX, **codex} if size else fixtures._CODEX):
                for name in scenarios:
                    with self.subTest(name, size=size):
                        own = example_state(name)
                        self.assertEqual(validate_state(own), [])
                        if own["link"]["role"] != "linked":
                            continue
                        main = own["link"]["main"]["ref"]
                        view = example_state(name, mac=main)
                        self.assertEqual(validate_state(view), [])
                        self.assertEqual(view["link"]["view"], {"ref": main, "name": "Mac Studio", "this": False,
                                                                "role": "main"})
                        if size and fixtures.world_of(name)["limits"] is None:     # a scenario with its own few
                            self.assertGreaterEqual(len(view["accounts"]), 50)

    def test_a_mac_that_is_not_linked_shows_what_it_showed(self):
        engine = self.make_engine()
        self.save_terminal(engine, *terminal_login(new_uuid(), "work@example.test"))
        state = engine.snapshot()                            # safe mode: an invalid state raises AssertionError
        self.assertEqual(state["link"], standalone_state("Test Mac", return_minutes=30, auto_borrow=False,
                                                         accept_new=True))
        self.assertEqual({key: state["accounts"][0][key] for key in ACCOUNT_DEFAULTS}, ACCOUNT_DEFAULTS)
        self.assertFalse([b for b in state["banners"] if b["kind"].startswith("link_")])
        self.assertEqual(state["link"]["view"], {"ref": None, "name": "Test Mac", "this": True, "role": "standalone"})
        link = engine.link
        self.assertEqual({link.route(name, {}) for name in contract.ACTIONS if not name.startswith("link-")}, {"local"})
        self.assertEqual((link.role, link.recover(), link.pending(), link.in_use(), link.fresh(MAIN)),
                         ("standalone", True, False, True, False))
        self.assertEqual((link.target(None), link.notifier_alerts(state["alerts"])), ("this", state["alerts"]))
        with self.assertRaises(DeckError) as refused:        # a page of before an Unlink still names the other Mac
            link.target("mac_0f0f0f")
        self.assertEqual(refused.exception.code, "not_found")
        with self.assertRaises(DeckError) as refused:
            engine.action("link-invite", {})
        self.assertEqual((refused.exception.code, str(refused.exception)), ("unsupported", "Set up linking on this Mac first."))

    def test_the_contract_refuses_a_state_that_would_mislead(self):
        def account(state, label, app="claude_cli"):
            return next(a for a in state["accounts"] if a["label"] == label and a["provider"] == app)

        def mac(state, name):
            return next(m for m in state["link"]["macs"] if m["name"] == name)

        def view(name):
            return example_state(name, mac=example_state(name)["link"]["main"]["ref"])

        cases = (
            ("link-offline", "link_offline banner", lambda s: s.update(banners=[])),
            ("link-offline", "link.remote_actions", lambda s: s["link"].update(remote_actions=True)),
            ("link-linked", "a row another Mac holds", lambda s: account(s, "Alpha").update(switchable=True)),
            ("link-linked", "link.poll_ms", lambda s: s["link"].update(poll_ms=10_000)),
            ("link-linked", "only the Main Mac asks", lambda s: account(s, "Alpha").update(link_actions=["ask_back"])),
            ("link-linked", "never beside a lend_block", lambda s: next(
                a for a in s["accounts"] if a["lend_block"]).update(link_actions=["use_here"])),
            ("link-linked", "every Claude Code account once",
             lambda s: s["providers"]["claude_cli"]["autoswitch"].update(next_up=[])),
            ("link-linked", "the count of the list", lambda s: mac(s, "MacBook Pro").update(needs=7)),
            ("link-main", "use_here is for an account", lambda s: account(s, "Alpha").update(link_actions=["use_here"])),
            ("link-main", "Claude Desktop accounts stay", lambda s: account(s, "Alpha", "claude").update(place="here")),
            ("link-main", "at most one of them is the Mac in use", lambda s: mac(s, "MacBook Air").update(in_use=True)),
            ("link-main", "only the Main Mac offers to remove", lambda s: mac(s, "Mac Studio").update(actions=["remove"])),
            ("link-main", "settings.link_return_minutes", lambda s: s["link"].update(return_minutes=45)),
            ("link-main", "an invite is a secret",
             lambda s: s["link"]["setup"].update(address=protocol.INVITE_PREFIX + "0" * 40)),
            ("link-main", "which says in link.macs that it uses", lambda s: account(s, "Beta").update(in_use_on=None)),
            ("link-unknown", "over 24 hours", lambda s: next(
                m for m in s["link"]["moves"] if not m["actions"]).update(actions=["forget"])),
            ("link-pair-new", "link.join.code", lambda s: s["link"]["join"].update(code="K7QF3MXP")),
            ("link-removed", "removed exactly", lambda s: s["link"]["connection"].update(state="ok")),
            ("link-pays", "only an account that is out", lambda s: next(
                n for n in s["link"]["notice"] if n["kind"] == "keeping")["args"].update(leave="threshold")),
            ("link-copied", "another computer owns", lambda s: account(s, "Alpha").update(switchable=True)),
            ("typical", "Claude Desktop accounts stay", lambda s: s["accounts"][0].update(place_text="On Mac Studio")),
            ("typical", "lists no Macs", lambda s: s["link"].update(macs=example_state("link-main")["link"]["macs"])),
            ("@link-linked", "the Main Mac's view", lambda s: s.update(sessions=[{"pid": 1}])),
            ("@link-linked", "use_here is for an account", lambda s: account(s, "Alpha").update(link_actions=["use_here"])),
            # What another Mac added waits for the owner (§0A A18 point 1, A21): no switch, and lent to that Mac alone.
            ("link-added", "neither switched to nor recommended", lambda s: account(s, "Lambda").update(switchable=True)),
            ("@link-brought", "neither switched to nor recommended",
             lambda s: account(s, "Codex laptop", "codex").update(recommended=True)),
            ("link-brought", "lent only to the Mac that brought it",
             lambda s: account(s, "Lambda")["brought"].update(mac=fixtures.mac_ref(fixtures.AIR))),
            ("link-added", "must be settings.link_accept_new", lambda s: s["link"].update(accept_new=False)),
            ("link-added", "no other Mac brings one", lambda s: account(s, "Alpha", "claude").update(
                brought={"mac": fixtures.mac_ref(fixtures.PRO), "at": None, "accepted": True})),
            ("link-added", "brought.mac", lambda s: account(s, "Lambda")["brought"].update(mac="MacBook Pro")),
            ("typical", "holds mac, at and accepted", lambda s: s["accounts"][1].update(
                brought={"mac": fixtures.mac_ref(fixtures.PRO), "at": None, "accepted": False, "email": "x@example.test"})),
        )
        for scenario, told, change in cases:
            with self.subTest(told, scenario=scenario):
                state = view(scenario[1:]) if scenario.startswith("@") else example_state(scenario)
                change(state)
                problems = validate_state(state)
                self.assertTrue(any(told in problem for problem in problems), problems)

    def test_the_notice_restored_names_what_was_put_away_or_what_asks_or_both(self):
        """§0A A31 point 2: `labels` (put away) or `signin` (asking for a new sign-in) may be empty, but not both, and
        `signin` is always there."""
        def restored(state):
            return next(notice for notice in state["link"]["notice"] if notice["kind"] == "restored")["args"]
        for labels, signin, good in ((["Delta"], [], True), ([], ["Zeta"], True), (["Delta"], ["Zeta"], True),
                                     ([], [], False)):
            with self.subTest(labels=labels, signin=signin):
                state = example_state("link-restored")
                restored(state).update(labels=labels, signin=signin)
                self.assertEqual(validate_state(state) == [], good, validate_state(state))
        state = example_state("link-restored")
        del restored(state)["signin"]
        self.assertNotEqual(validate_state(state), [])

    def test_the_link_settings_and_who_keeps_each_setting(self):
        engine = self.make_engine()
        for minutes in (9, 241):
            with self.assertRaises(DeckError):
                engine.update_settings({"link_return_minutes": minutes})
        engine.update_settings({"link_return_minutes": 10, "link_auto_borrow": True})
        block = engine.snapshot()["link"]
        self.assertEqual((block["return_minutes"], block["auto_borrow"]), (10, True))
        public = {key for key, setting in SETTINGS_SCHEMA.items() if not setting.internal}
        self.assertLessEqual(LOCAL_SETTINGS, public)
        # What decides for every Mac is the Main Mac's alone; what a Mac does by itself is its own.
        self.assertFalse(LOCAL_SETTINGS & {"cli_autoswitch", "cli_threshold", "auto_reset", "confirm_when_idle",
                                           "refresh_paused", "link_return_minutes"})
        self.assertIn("link_auto_borrow", LOCAL_SETTINGS)
        # The Main Mac's own, and on: no request from afar changes whether it asks (§0A A18 point 1 h).
        self.assertIn("link_accept_new", LOCAL_SETTINGS)
        self.assertIs(SETTINGS_SCHEMA["link_accept_new"].default, True)
        # Two copies, as contract imports no service; `brought` is the row's own mark and stands on any Mac (A21).
        self.assertEqual({**contract._LINK_ACCOUNT_DEFAULTS, "brought": None}, ACCOUNT_DEFAULTS)


class NotePayloadTests(unittest.TestCase):
    KEY = base64.b64encode(b"k" * 32).decode()

    def ctl(self, **changes):
        return {**protocol.base(mac=PRO, name="MacBook Pro", app="2.4.0"), "pv_range": [1, 1], "hello": "0d" * 16,
                "hello_echo": None, "floor": 7, "echo": {"ctl": 7, "deck": 0}, "otk": {"id": "0f" * 8, "pub": self.KEY},
                "presence": {"watching": True, "idle_s": 1.5}, "moves": [], "answers": [], "holdings": [], **changes}

    def refused(self, slot, payload):
        with self.assertRaises(protocol.ProtocolError) as caught:
            protocol.check(slot, payload)
        return caught.exception

    def test_a_note_is_read_whole_or_not_at_all(self):
        move = {"id": "c3" * 16, "kind": "lend", "provider": "codex", "identity": "acct-1", "main_id": None, "epoch": 3,
                "swap_for": None, "fingerprint": None, "otk": "0e" * 8,
                "sealed": base64.b64encode(b"sealed").decode()}
        good = self.ctl(moves=[move], requests=[{"id": "1a" * 8, "action": "refresh", "body": {}}], added_in_2_5="x")
        self.assertIs(protocol.check("ctl", good), good)     # a key a newer build adds is ignored
        for path, change in (("payload", lambda p: p.pop("holdings")),
                             ("payload", lambda p: p.pop("hello")),
                             ("payload", lambda p: p.pop("floor")),
                             ("payload.floor", lambda p: p.update(floor=-1)),
                             ("payload.moves[0].epoch", lambda p: p["moves"][0].update(epoch=True)),
                             ("payload.moves[0].provider", lambda p: p["moves"][0].update(provider="antigravity")),
                             ("payload.moves[0].id", lambda p: p["moves"][0].update(id="C3" * 16)),
                             ("payload.moves[0]", lambda p: p["moves"][0].pop("otk")),     # which key opens `sealed`
                             ("payload.otk.pub", lambda p: p["otk"].update(pub=base64.b64encode(b"short").decode())),
                             ("payload.presence.idle_s", lambda p: p["presence"].update(idle_s=float("nan"))),
                             # Beyond what the database can keep, and beyond what Python turns into a float:
                             ("payload.floor", lambda p: p.update(floor=protocol.SEQ_MAX + 1)),
                             ("payload.pv_range", lambda p: p.update(pv_range=[1, 10 ** 30])),
                             ("payload.presence.idle_s", lambda p: p["presence"].update(idle_s=10 ** 400)),
                             ("payload.requests[0].body", lambda p: p["requests"][0].update(body=None))):
            with self.subTest(path):
                payload = copy.deepcopy(good)
                change(payload)
                error = self.refused("ctl", payload)
                self.assertEqual((error.path, error.code), (path, "payload"))
                self.assertNotIn(move["sealed"], str(error))
        self.assertEqual(self.refused("ctl", self.ctl(pv=protocol.PV_MAX + 1)).code, "version")

    def test_a_deck_says_who_has_each_sign_in_that_can_move(self):
        # `refused`: the holder's look was refused, while its access token had more than an hour left (§0A A29 point 1).
        link = {"ref": "0c" * 8, "holder": PRO, "status": "lent", "epoch": 3, "sure": None, "keep": False,
                "recall": None, "returns_at": None, "lend_block": None, "refused": False}
        nothing = {"pick": None, "why": None}
        good = {**protocol.base(mac=MAIN, name="Mac Studio", app="2.4.0"), "rev": 3, "at": 1.5, "ready": True,
                "main": {"mac": MAIN, "name": "Mac Studio", "kind": "desktop"}, "settings": {},
                "accounts": [{"id": "cli_work", "provider": "claude_cli", "label": "Work", "link": link},
                             {"id": "acc_1", "provider": "claude", "label": "Desk"}],
                "providers": {"claude": {}, "claude_cli": {}, "codex": {}, "antigravity": {}},
                "pending": None, "report": None, "recovery": {}, "needs": {"count": 0, "items": []}, "alerts": [],
                "events": [], "banners": [], "macs": [], "lend": {"claude_cli": nothing, "codex": nothing},
                "in_use": MAIN, "recommender": {}}
        self.assertIs(protocol.check("deck", good), good)
        # Without `link` a Linked Mac couldn't tell whether it may use the row; a Claude Desktop one has nothing to say.
        for index, change in ((0, lambda account: account.pop("link")), (1, lambda account: account.update(link=link))):
            payload = copy.deepcopy(good)
            change(payload["accounts"][index])
            self.assertEqual(self.refused("deck", payload).path, f"payload.accounts[{index}].link")

    def test_a_pairing_note_is_checked_for_its_own_step(self):
        base = protocol.base(mac=PRO, name="MacBook Pro", app="2.4.0")
        reveal = {**base, "step": 2, "nonce": self.KEY}
        self.assertIs(protocol.check("join", reveal), reveal)
        for step in (1, 3, True, [2], None):                 # step 1 commits to a nonce; nothing else is a step
            with self.subTest(step=step):
                self.refused("join", {**reveal, "step": step})

    def test_two_macs_speak_the_highest_version_both_know(self):
        self.assertEqual([protocol.common_version([1, 3], theirs) for theirs in ([1, 1], [2, 5], [4, 5])], [1, 3, None])
        with mock.patch.object(protocol, "PV_MAX", 3):
            notes = [protocol.base(mac=PRO, name="MacBook Pro", app="2.6.0", pv=pv) for pv in (1, None)]
        self.assertEqual([note["pv"] for note in notes], [1, 3])


if __name__ == "__main__":
    unittest.main()
