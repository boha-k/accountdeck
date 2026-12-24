"""The deck the Main Mac builds (SPEC §5.1), the requests a Linked Mac sends it (§5.3), the `link-*` actions (§8.3), and
which Mac tells the owner what (§6.6, §7.3, §8.3), on the real LinkService in the rig of made-up Macs
(tests/link_rig.py)."""
from tests.link_rig import RELAY, SETUP_TOKEN, RigTestCase        # first: it turns safe mode on

import copy
import json
import threading
import time
import unittest
import uuid
from unittest import mock

from accountdeck import __version__, alerts, cli_accounts, cli_auto, contract, fixtures
from accountdeck.core import DeckError
from accountdeck.link import carrier as carrier_module, deck, merge, protocol, service as service_module, words
from accountdeck.link.moves import Moves
from accountdeck.link.service import LinkService
from accountdeck.platform.credstore import SERVICE
from accountdeck.providers import fake
from accountdeck.switch_cli import CLISwitch
from tests import test_link_copied, test_link_merge
from tests.test_link_rig import CODEX, SmallMoves

WORK_EMAIL = test_link_copied.WORK


class RefusedMoves(SmallMoves):
    """A Linked Mac whose look at the Codex sign-in in its own auth.json the provider refused, while its access token had
    more than an hour left: its holdings say `refused` (§0A A29 point 1)."""

    def holdings(self):
        return [{**one, "health": "refused"} if one["provider"] == "codex" else one for one in super().holdings()]


class DeadMoves(SmallMoves):
    """A Linked Mac whose Codex sign-in no longer works: its holdings say so (§5.1)."""

    def holdings(self):
        return [{**one, "health": "needs_signin"} if one["provider"] == "codex" else one for one in super().holdings()]


class DeckTests(RigTestCase):
    service = LinkService

    def test_dead_is_what_the_mac_that_has_the_account_says(self):
        """§5.1, §0A A11: `dead` is true for a Linked Mac's account when that Mac says its sign-in no longer works, and
        for one of the Main Mac's own when its own row says so (Codex `reauth_required`, Claude Code `needs_signin`)."""
        rig = self.rig(moves=DeadMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        codex = main.add("codex", CODEX)
        rig.lend(codex, laptop)
        laptop.link.send_soon()
        rig.run()
        ref = protocol.account_ref(*codex.account)
        self.assertEqual((main.link.dead(ref), main.link.refused(ref)), (True, False))
        main.engine.snapshot()
        made = deck.build_deck(main.engine, main.engine.raw, laptop.link.store.meta("mac"))
        row, = (one for one in made["accounts"] if one["provider"] == "codex")
        self.assertEqual((row["link"]["dead"], row["link"]["holder"]), (True, laptop.link.store.meta("mac")))
        for provider, email, change in (
                ("codex", "own@example.test", lambda row: {"credential_state": "reauth_required"}),
                ("claude_cli", "own@example.test", lambda row: {"flags": {**row["flags"], "health": "needs_signin"}})):
            own = main.add(provider, email)
            key, mine = main.account(own)["id"], protocol.account_ref(*own.account)
            self.assertIs(main.link.dead(mine), False, provider)
            main.engine.store.update(key, **change(main.engine.store.account(key)))
            self.assertIs(main.link.dead(mine), True, provider)

    def test_a_usable_row_without_its_record_needs_a_sign_in_in_the_deck_and_in_holdings(self):
        """P8-14's second line (REVIEW-END-CODE F1): a `v2` row whose vault record is missing has no sign-in behind it,
        whatever its stored state says; Stop Linking leaves the rows that the link froze so. Such a row of the Main
        Mac's own is dead, and the deck says it needs a sign-in, so a Linked Mac's merge plan puts nothing away for it
        (rule 1, `merge._healthy`). On a Linked Mac its holdings say it needs a sign-in, and the Main Mac's deck then
        says so of the account that Mac has. A row with its record says what it said."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        work, codex = main.add("claude_cli", WORK_EMAIL), main.add("codex", CODEX)
        rig.lend(codex, laptop)
        rig.run()
        rig.may_lose(work, codex)               # the test takes their records away

        def said():
            main.engine.bump()
            main.engine.snapshot()
            made = {one["provider"]: one for one in deck.build_deck(main.engine, main.engine.raw, laptop.id)["accounts"]}
            held, = main.link.said[laptop.id]
            return [(main.link.dead(protocol.account_ref(*work.account)), made["claude_cli"]["health"],
                     made["claude_cli"]["credential"]["state"], made["claude_cli"]["link"]["dead"],
                     merge._healthy(made["claude_cli"], laptop.id)), (held["health"], made["codex"]["health"])]
        before = said()
        main.engine.vault.remove(main.account(work)["id"])
        laptop.engine.vault.remove(laptop.account(codex)["id"])
        laptop.link.send_soon()
        laptop.turn()
        main.turn()
        self.assertEqual((main.engine.store.account(main.account(work)["id"])["credential_state"], before, said()), (
            "fresh", [(False, "ok", "fresh", False, True), ("ok", "ok")],
            [(True, "needs_signin", "reauth_required", True, False), ("needs_signin", "needs_signin")]))

    def test_a_row_whose_record_is_put_back_from_the_app_says_what_it_says(self):
        """§0A A40 point 1's exception (REVIEW-CODE-2 R2-6, reports/P3.md 65): a `v2` row whose record is missing while
        the app on that Mac is signed in to that account has its sign-in, as the record is being put back from it:
        where the moves name the row as `repairing`, the deck, `dead`, rule 1 and the holdings say what the row says.
        Where they don't, P8-14's second line holds. The moves here are a stand-in that names the rows given; P3's
        walk runs the real `Moves.repairing`."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        work, codex = main.add("claude_cli", WORK_EMAIL), main.add("codex", CODEX)
        rig.lend(codex, laptop)
        rig.run()
        rig.may_lose(work, codex)               # the test takes their records away
        main.engine.vault.remove(main.account(work)["id"])
        laptop.engine.vault.remove(laptop.account(codex)["id"])

        def said(*names):
            ids = {mac.account(one)["id"] for mac, one in names}
            with mock.patch.object(SmallMoves, "repairing", lambda _moves, row: row["id"] in ids, create=True):
                laptop.link.send_soon()
                laptop.turn()
                main.turn()
                main.engine.bump()
                main.engine.snapshot()
                made = {one["provider"]: one
                        for one in deck.build_deck(main.engine, main.engine.raw, laptop.id)["accounts"]}
                held, = main.link.said[laptop.id]
                return (main.link.dead(protocol.account_ref(*work.account)), made["claude_cli"]["health"],
                        merge._healthy(made["claude_cli"], laptop.id), held["health"], made["codex"]["health"])
        self.assertEqual((said((main, work), (laptop, codex)), said()), (
            (False, "ok", True, "ok", "ok"), (True, "needs_signin", False, "needs_signin", "needs_signin")))

    def test_a_deck_says_who_brought_each_account_and_whether_the_main_mac_asks_first(self):
        """§0A A18, A19 point 7: an account another Mac brought carries `link.brought` in each deck; it is lent only to
        the Mac that brought it, and every other one is told "Accept … first."; `accept_new` is the Main Mac's own."""
        rig = self.rig(moves=SmallMoves)
        main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
        rig.link(main, laptop, air)
        main.add("codex", CODEX)
        key = main.account(CODEX)["id"]
        row, at = main.engine.store.account(key), main.engine.clock()
        main.engine.store.update(key, flags={**row["flags"], service_module.BROUGHT_FLAG: {
            "mac": laptop.id, "name": "Laptop", "at": at, "accepted": None}})
        main.engine.snapshot()

        def made(mac):
            deck_ = deck.build_deck(main.engine, main.engine.raw, mac.id)
            one, = (one for one in deck_["accounts"] if one["id"] == key)
            return deck_["accept_new"], one["link"]["brought"], one["link"]["lend_block"]
        brought = {"mac": protocol.short_ref("mac", laptop.id), "at": at, "accepted": False}
        self.assertEqual(made(laptop), (main.engine.prefs.get("link_accept_new"), brought, None))
        self.assertEqual(made(air), (main.engine.prefs.get("link_accept_new"), brought, "accept"))
        rig.pass_time(protocol.DECK_GAP)
        air.link.send_soon()
        rig.run()
        label = main.account(CODEX)["label"]
        shown, = (one for one in air.engine.snapshot()["accounts"] if one["provider"] == "codex")
        self.assertEqual(shown["lend_block"], f"Accept {label} on Main first.")
        for value in (False, True):
            main.engine.update_settings({"link_accept_new": value})
            main.engine.snapshot()
            self.assertIs(made(laptop)[0], value)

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

    NEVER = {"sessions", "setup", "health", "build", "update", "service", "platform", "cwd", "login", "notices",
             "move_import", "last_manifest", "link"}

    def test_nothing_that_never_travels_is_in_a_deck(self):
        """§5.1, "Never in it": unsaved rows of Claude Code, Codex and Claude Desktop, `sessions`, `setup`, `health`,
        `build`, `update`, `service`, `platform`, `cwd`, `login`, `notices`, `move_import`, `last_manifest`, the `link`
        block and its banners, and a key of contract.FORBIDDEN_KEYS at any depth: not in a deck made from a state that
        has them all, nor in the one the Linked Mac got."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        main.add("claude_cli", "work@example.test")
        main.add("codex", CODEX)
        rig.pass_time(protocol.DECK_GAP)
        main.engine.bump()
        rig.run()
        main.engine.snapshot()
        raw = copy.deepcopy(main.engine.raw)
        unsaved = [{**copy.deepcopy(one), "id": f"unsaved_{one['provider']}", "saved": False}
                   for one in raw["accounts"] if one["provider"] in ("claude_cli", "codex")]
        raw.update({key: {"token": "never"} for key in self.NEVER}, sessions=[{"title": "A conversation"}],
                   accounts=[*raw["accounts"], *unsaved],
                   banners=[*raw["banners"], {"kind": "link_offline", "title": "Can’t reach Main", "message": ""}])
        made = deck.build_deck(main.engine, raw, laptop.id)
        sent = laptop.link.deck
        for one in (made, sent):
            self.assertEqual(set(one) & self.NEVER, set())
            self.assertEqual([account["id"] for account in one["accounts"] if not account.get("saved")], [])
            self.assertEqual([banner["kind"] for banner in one["banners"] if banner["kind"].startswith("link")], [])
            self.assertEqual(self.keys(one) & contract.FORBIDDEN_KEYS, set())
        self.assertEqual({account["provider"] for account in made["accounts"]}, {"claude_cli", "codex"})

    @classmethod
    def keys(cls, value):
        """Every key of a dict at any depth."""
        if isinstance(value, dict):
            return set(value) | {key for item in value.values() for key in cls.keys(item)}
        if isinstance(value, list):
            return {key for item in value for key in cls.keys(item)}
        return set()

    def test_what_the_main_mac_shows_reaches_a_linked_mac_whole(self):
        """§0A A50: how deep it lies cuts nothing of an honest state from the deck, neither the deepest there is (the limits
        of an Antigravity account) nor the accounts a Needs-you button is for, which a press on a Linked Mac asks for."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        store, now = main.engine.store, rig.clock()
        store.agy_record_usage(store.agy_add("ada@example.test", saved_at=now), fixtures.agy_reading(now), at=now)
        for email in ("one@example.test", "two@example.test"):
            key = main.account(main.add("claude_cli", email))["id"]
            store.update(key, flags={**store.account(key)["flags"], "health": "needs_signin"})
        rig.pass_time(protocol.DECK_GAP)
        main.engine.bump()
        rig.run()
        own, view = main.engine.snapshot(), laptop.engine.snapshot(main=True)
        self.assertEqual(contract.validate_state(view), [])

        def said(state):
            return ([one["usage"] for one in state["providers"]["antigravity"]["accounts"]],
                    [action["args"]["ids"] for item in state["needs"]["items"] for action in item["actions"]
                     if "ids" in (action.get("args") or {})])
        self.assertEqual(said(view), said(own))
        self.assertEqual((len(own["providers"]["antigravity"]["accounts"][0]["usage"]["groups"][0]["buckets"]) > 0,
                          [len(ids) for ids in said(own)[1]]), (True, [2]))

    def test_an_account_in_use_that_is_not_saved_leaves_the_view_whole(self):
        """§5.1: an unsaved row never travels, so `active` is null in the deck where the account in use isn't saved. Claude
        Desktop on the Main Mac is on one, and Codex after `codex login` in a terminal. The deck named those rows, the
        Linked Mac's view of the Main Mac broke the contract, and its page said AccountDeck isn't responding."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        main.add("codex", "work@example.test", live=True)
        fake.build_fake_home(main.paths, claude_identity=str(uuid.UUID(int=1)), claude_org=str(uuid.UUID(int=2)),
                             codex_identity=str(uuid.UUID(int=3)), now=rig.clock())
        main.type_login("codex", "new@example.test")
        rig.pass_time(protocol.DECK_GAP)
        main.tick()
        rig.run()

        def in_use(state):
            self.assertEqual(contract.validate_state(state), [])
            return [state["providers"][app]["active"] for app in ("claude", "codex")]
        self.assertEqual(in_use(main.engine.snapshot()), ["unsaved-claude", "unsaved-codex"])
        self.assertEqual(in_use(laptop.engine.snapshot(main=True)), [None, None])

    def test_a_deck_is_cut_exactly_where_its_reader_would_refuse_it(self):
        """§0A A50: in each free part of a deck (protocol.DECK) stays what protocol.check allows there, to the last level."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        main.add("claude_cli", "work@example.test")
        main.engine.snapshot()
        raw, deep = main.engine.raw, {"in": None}
        for _ in range(2 * protocol.FREE_DEPTH_MAX):
            deep = {"in": deep}
        made = deck.build_deck(main.engine, {
            **raw, "settings": deep, "pending": deep, "report": deep, "recovery": deep,
            "accounts": [{**raw["accounts"][0], "new": deep}], "providers": {**raw["providers"], "codex": deep},
            "needs": {"count": 1, "items": [deep]}, "alerts": [{"id": "new", "at": rig.clock(), **deep}],
            "events": [deep], "banners": [{"kind": "paused", **deep}]}, laptop.id)
        made.update(protocol.base(mac=main.id, name="Main", app=__version__))
        protocol.check("deck", copy.deepcopy(made))
        for at in (("settings",), ("pending",), ("report",), ("recovery",), ("accounts", 0, "new"), ("providers", "codex"),
                   ("needs", "items", 0), ("alerts", 0), ("events", 0), ("banners", 0)):
            with self.subTest(at):
                longer = copy.deepcopy(made)
                inside = longer
                for part in at:
                    inside = inside[part]
                while inside["in"] is not None:
                    inside = inside["in"]
                inside["in"] = {}                       # one level more
                with self.assertRaises(protocol.ProtocolError):
                    protocol.check("deck", longer)

    def test_while_nothing_changes_a_deck_goes_only_with_the_heartbeat_and_says_the_same(self):
        """§5.1 and §5.4: over ten minutes of ticks in which nothing changes, the Main Mac sends no deck between two
        heartbeats (HEARTBEAT), and what each heartbeat's deck says (`deck.comparable`) is what the one before said."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        main.add("claude_cli", "work@example.test")
        rig.live(protocol.DECK_GAP + 10)                       # its first reading, so the runway has a basis, and its deck
        sent = []
        put = main.link._put

        def told(carrier, peer, slot, number, payload):
            if slot == "deck":
                sent.append((rig.clock(), deck.comparable(payload)))
            return put(carrier, peer, slot, number, payload)
        with mock.patch.object(main.link, "_put", side_effect=told), \
                mock.patch.object(main.engine, "_schedule"):    # no reading comes: nothing changes, and none ages out
            rig.live(600)
        self.assertEqual(len(sent), 2, [at for at, _ in sent])
        self.assertGreaterEqual(sent[1][0] - sent[0][0], protocol.HEARTBEAT)
        self.assertEqual(sent[0][1], sent[1][1])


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

    def test_none_of_the_five_alerts_about_a_mac_is_silenced_from_afar(self):
        """§5.3, §0A A18 point 4, A25: neither dismissed nor snoozed from another Mac, whichever of the five; and the
        Needs you items `claimed` and `added` are decided at the Main Mac alone (`link-dismiss` and `link-accept` are
        not asked from afar)."""
        rig, main, laptop, _key = self.linked()
        there = protocol.short_ref("mac", main.id)
        for window in ("claimed", "added", "wrong_account", "removed_afar", "mac_quiet"):
            alert = main.engine.store.add_alert({"kind": "link", "window": window, "level": "warning",
                                                 "title": f"About Laptop: {window}", "message": "What it did."})
            for action, body in (("dismiss-alert", {"alert": alert}), ("snooze-alert", {"alert": alert, "hours": 1})):
                _answer, error = self.ask(rig, laptop, lambda: laptop.engine.action(action, {**body, "mac": there}))
                self.assertEqual((error.code, str(error)), ("unsupported", "Do this on Main."), (window, action))
            kept, = (one for one in main.engine.store.alerts(include_dismissed=True) if one["id"] == alert)
            self.assertFalse(kept["dismissed"], window)
        for name in ("link-dismiss", "link-accept"):
            with self.assertRaises(DeckError) as refused:
                main.link.serve(name, {"kind": "claimed", "provider": "codex", "ids": []}, laptop.id)
            self.assertEqual((refused.exception.code, str(refused.exception)), ("unsupported", "Do this on Main."))

    def test_a_switch_from_afar_that_remembers_the_idle_choice_says_so_in_a_second_line(self):
        """§4.9, §5.3, §0A A18 point 5: each request from afar that changes something leaves a line with that Mac's
        name, and a `switch` with `remember_idle` one more, for the shared setting it changes."""
        rig, main, laptop, key = self.linked()
        with mock.patch.object(main.engine, "action", return_value={}):
            for remember, lines in ((False, 1), (True, 2)):
                before = len(main.engine.store.events(200))
                main.link._serve_one(laptop.id, {"id": f"{lines:016x}", "action": "switch", "body": {
                    "provider": "codex", "id": key, **({"remember_idle": True} if remember else {})}})
                told = [event["message"] for event in main.engine.store.events(200)][:len(main.engine.store.events(200))
                                                                                      - before]
                self.assertEqual(len(told), lines, told)
                self.assertTrue(all(line.startswith("Laptop ") for line in told), told)
        self.assertEqual(told[0], words.idle_off("Laptop"))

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
        # REVIEW-SECURITY-2 V1, §0A A34 point 1: the same alert in another spelling, a leading zero or a digit of
        # another script, names no alert. Dismissed or snoozed for a day, it stays as it was.
        number = claim[len("al_"):]
        arabic = "".join(chr(0x0660 + int(digit)) for digit in number)         # the same number in Arabic-Indic digits
        for name, minutes in (("dismiss-alert", {}), ("snooze-alert", {"minutes": 1440})):
            for spelling in ("al_0" + number, "al_" + arabic):
                with self.subTest(action=name, alert=spelling):
                    self.ask(rig, laptop, lambda: laptop.engine.action(name, {"alert": spelling, "mac": there,
                                                                              **minutes}))
                    alert, = (one for one in main.engine.store.alerts(include_dismissed=True) if one["id"] == claim)
                    self.assertEqual((alert["dismissed"], alert["snoozed_until"]), (False, None))
        self.assertEqual([main.engine.store.update_alert(spelling, dismissed=True)          # also in the store itself
                          for spelling in ("al_0" + number, "al_" + arabic)], [False, False])
        # REVIEW-SECURITY-3 C5, §0A A38 point 6: an id of more than 18 digits names no alert, where sqlite's integer
        # would fail inside. From afar it is answered as any other id that names none.
        long, store = "al_" + "9" * 19, main.engine.store        # above sqlite's largest integer
        with store.lock:                                            # an alert whose id has 18 digits is still one
            store.db.execute("INSERT INTO alerts(id, kind, level, title, at) VALUES(?, 'low', 'warning', 'Big', ?)",
                             (10 ** 17, main.engine.clock()))
            store.db.commit()
        self.assertEqual((store.update_alert(long, dismissed=True), service_module._alert_number(long),
                          store.update_alert("al_" + "9" * 18, dismissed=True),
                          store.update_alert(f"al_{10 ** 17}", dismissed=True)), (False, None, False, True))
        self.assertEqual(self.ask(rig, laptop, lambda: laptop.engine.action("dismiss-alert", {"alert": long,
                                                                                             "mac": there})), ({}, None))

    def test_a_cancel_from_afar_stops_only_the_job_it_names(self):
        """REVIEW-SECURITY-3 C1, §0A A38 point 6: here a `cancel` without its `op` stops whatever job runs. From afar
        one without it, or with an `op` that is no text, is refused (`invalid`) and stops nothing; one that names its
        job runs as before."""
        rig, main, laptop, _key = self.linked()
        with mock.patch.object(main.engine.runner, "cancel", return_value=True) as cancel:
            for body in ({}, {"op": None}, {"op": 7}):
                with self.subTest(body=body), self.assertRaises(DeckError) as refused:
                    main.link.serve("cancel", body, laptop.id)
                self.assertEqual(refused.exception.code, "invalid")
            main.link.serve("cancel", {"op": "op_1"}, laptop.id)
        self.assertEqual(cancel.call_args_list, [mock.call("op_1")])

    def test_one_mac_s_requests_cannot_push_the_other_lines_out_of_the_history(self):
        """REVIEW-SECURITY-2 V2, §0A A34 point 2, the review's steps: the Laptop removes an account from afar, then sends
        512 requests that find nothing to do (`dismiss` of a notice that isn't there), 32 in each ctl. None leaves a
        line, so the removal's line stays among the newest the page shows. Requests that change something write at
        most AFAR_LINES lines of one Mac in AFAR_HOUR, then one line that it asked for more, and none after it in that
        hour; every one of them runs."""
        rig, main, laptop, key = self.linked()
        main.add("codex", "other@example.com")
        there, label = protocol.short_ref("mac", main.id), main.account(CODEX)["label"]
        planned, _error = self.ask(rig, laptop, lambda: laptop.engine.action("remove-plan", {"id": key, "mac": there}))
        rig.may_lose(self.codex)
        self.ask(rig, laptop, lambda: laptop.engine.action("remove", {"id": key, "mac": there,
                                                                       "plan_id": planned["plan"]["plan_id"]}))
        main.turn()

        def shown():
            return [event["message"] for event in main.engine.store.events(protocol.DECK_EVENTS)]
        lines = shown()
        self.assertIn(f"Laptop removed {label}.", lines)
        numbers = iter(range(1, 1_000_000))

        def asking(action, bodies):                 # one ctl of the Laptop's that asks for these
            NoteTests.send(laptop, lambda note: {**note, "requests": [
                {"id": f"{next(numbers):016x}", "action": action, "body": body} for body in bodies]})
            NoteTests.take(main)
        for _ in range(512 // protocol.LIST_MAX):
            asking("dismiss", [{"notice": "gone"}] * protocol.LIST_MAX)
        self.assertEqual(shown(), lines)
        rig.pass_time(service_module.AFAR_HOUR)       # the removal's line is in an hour that is over
        laptop.link.send_soon()
        rig.run()
        target, cap = main.account("other@example.com")["id"], service_module.AFAR_LINES
        renames = [{"id": target, "label": f"Name {number}"} for number in range(cap + 10)]
        for start in range(0, len(renames), protocol.LIST_MAX):
            asking("rename", renames[start:start + protocol.LIST_MAX])
        told = [event["message"] for event in main.engine.store.events(cap + 20) if event["message"].startswith("Laptop ")]
        self.assertEqual((told[0], len([line for line in told if " renamed " in line])),
                         (words.asked_for_more("Laptop"), cap))
        self.assertEqual(main.account("other@example.com")["label"], f"Name {cap + 9}")      # each one ran
        rig.pass_time(service_module.AFAR_HOUR)
        laptop.link.send_soon()
        rig.run()
        asking("rename", [{"id": target, "label": "Again"}])
        self.assertEqual(main.engine.store.events(1)[0]["message"], f"Laptop renamed Name {cap + 9} to Again.")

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

    def test_a_verify_from_afar_runs_at_most_as_often_as_the_page_asks(self):
        """The same limit for `verify`, kept apart from `refresh` and from other Macs (§0A A18 point 5)."""
        rig, main, laptop, key = self.linked()
        ran = []
        with mock.patch.object(main.engine, "action", side_effect=lambda name, body: ran.append(name) or {}):
            for _ in range(3):
                self.assertEqual(main.link.serve("verify", {"id": key}, laptop.id), {})
            main.link.serve("refresh", {"id": key}, laptop.id)
            main.link.serve("verify", {"id": key}, "a" * 32)        # another Mac's own limit
            self.assertEqual(ran, ["verify", "refresh", "verify"])
            rig.pass_time(service_module.READ_GAP)
            main.link.serve("verify", {"id": key}, laptop.id)
            self.assertEqual(ran, ["verify", "refresh", "verify", "verify"])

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
        every other one is refused, also one that contract.ACTIONS gains later. A borrow goes to the moves instead. A
        `cancel` names its job (C1)."""
        rig, main, laptop, _key = self.linked()
        ran = []
        with mock.patch.object(main.engine, "action", side_effect=lambda name, body: ran.append((name, body)) or {}), \
                mock.patch.object(main.engine, "history", return_value={}), \
                mock.patch.object(main.engine, "update_settings", return_value={}):
            for name in contract.ACTIONS:
                if name in protocol.REMOTE_ACTIONS and name != "link-borrow":
                    main.link.serve(name, {"patch": {}} if name == "settings" else {"op": "op_1"} if name == "cancel" else {},
                                    laptop.id)
                else:
                    with self.assertRaises(DeckError) as refused:
                        main.link.serve(name, {}, laptop.id)
                    self.assertEqual(refused.exception.code, "unsupported", name)
        self.assertEqual({name for name, _body in ran}, set(protocol.REMOTE_ACTIONS) - {"link-borrow", "history",
                                                                                         "settings"})
        self.assertEqual({body["via"] for _name, body in ran}, {laptop.id})



class RemovingMoves(SmallMoves):
    """Remove This Mac's part of the moves engineer's (§6.9), until it is there, in short: M2 marks the peer removed;
    `was_removed` writes down which Mac heard it (`heard`, across restarts)."""
    heard = []

    def remove(self, mac):
        self.store.remove_peer(mac)

    def was_removed(self):
        RemovingMoves.heard.append(self.store.meta("mac"))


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
        for name in ("", "   ", "x" * (protocol.NAME_MAX + 1), None, "\u3164\u3164", "\u2800"):     # fillers draw nothing
            self.refused(laptop, "link-rename-mac", {"name": name}, "invalid")
        self.assertEqual(laptop.link.name(), "Studio Two")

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

    def test_lately_and_back_go_with_the_plan_of_remove_this_mac(self):
        """§6.9, §8.3, §0A A9 and A10: what that Mac had within LATELY_DAYS and has no more (`lately`, with `until`) and
        what comes back here (`back`) reach the sheet as the moves wrote them, beside `holds` and `brought`."""
        rig, main, laptop = self.linked()
        codex = main.add("codex", CODEX)
        key, label, there = main.account(codex)["id"], main.account(codex)["label"], protocol.short_ref("mac", laptop.id)
        one = {"account": key, "label": label, "provider": "codex"}
        fields = {"mac": there, "holds": [one], "lately": [{**one, "until": main.engine.clock() - 3600}],
                  "back": [{**one, "account": None, "label": "Work", "provider": "claude_cli"}],
                  "brought": [{**one, "accepted": False}], "moves": []}
        with mock.patch.object(main.link.moves, "remove_plan", return_value=copy.deepcopy(fields)):
            plan = self.act(main, "link-remove-plan", {"mac": there})["plan"]
        self.assertEqual({key: value for key, value in plan.items() if key not in ("plan_id", "expires")}, fields)

    def test_an_account_a_removed_mac_had_says_so_on_the_main_mac_in_each_app_s_words(self):
        """§6.9 and §0A A20 point 1: M2 leaves each account the removed Mac had to nobody and names it in that Mac's
        `info.had` (the moves engineer's, written here as M2 would); until somebody has it again, its row says which
        Mac had it and what to do, for Codex what is true: ChatGPT can't end one sign-in."""
        rig, main, laptop = self.linked()
        accounts = {provider: main.add(provider, f"{provider}@example.test") for provider in protocol.LINK_PROVIDERS}
        for who in accounts.values():
            rig.lend(who, laptop)
        rig.run()
        laptop.tick()
        refs = [protocol.account_ref(*who.account) for who in accounts.values()]
        store = main.link.store
        with store.transaction():
            for who in accounts.values():
                store.set_account(*who.account, holder=None, status="signin")
            store.note_peer(laptop.id, had=refs)
        store.remove_peer(laptop.id)
        rig.may_lose(*accounts.values())
        main.engine.bump()
        state = main.engine.snapshot()
        self.assertEqual(contract.validate_state(state), [])
        said = {one["provider"]: one["place_text"] for one in state["accounts"] if one["provider"] in accounts}
        self.assertEqual(said, {
            "claude_cli": "Sign in again. Laptop was removed while it had this account: end that Mac’s session in your "
                          "Claude account settings.",
            "codex": "Sign in again. Laptop was removed while it had this account. ChatGPT can’t end just that "
                     "sign-in. Logging out of all devices in your ChatGPT account settings is the closest, and OpenAI "
                     "doesn’t say whether that reaches Codex."})

    def test_a_removed_mac_that_was_off_learns_it_when_it_starts_also_after_the_main_mac_restarted(self):
        """§6.9 M3: the ctl to a removed Mac says `removed`, sent again after every start of the Main Mac; the removed
        Mac acts on it in a fresh note, so a start of its own, with a new hello, hears it from the ctl that answers that
        hello. That is the next heartbeat's, as a removed Mac's new hello makes no ctl at once (§0A A34 point 7)."""
        rig, main, laptop = self.linked(moves=RemovingMoves)
        rig.run()
        there = protocol.short_ref("mac", laptop.id)
        with mock.patch.object(RemovingMoves, "heard", []):
            laptop.stop()
            fields = {"mac": there, "holds": [], "lately": [], "back": [], "brought": [], "moves": []}
            with mock.patch.object(main.link.moves, "remove_plan", return_value=fields):
                plan = self.act(main, "link-remove-plan", {"mac": there})["plan"]
            self.assertEqual(self.act(main, "link-remove", {"mac": there, "plan_id": plan["plan_id"]}), {})
            rig.run()
            main.restart()
            rig.run()
            self.assertEqual(RemovingMoves.heard, [])
            laptop.start()
            rig.run()
            self.assertEqual(RemovingMoves.heard, [])
            rig.live(protocol.HEARTBEAT + 30)
            self.assertEqual(set(RemovingMoves.heard), {laptop.id})
            self.assertIsNotNone(main.link.store.peers(removed=True)[0]["removed"])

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

    def test_a_swap_none_can_give_is_told_once_more_when_the_account_starts_to_cost_money(self):
        """§11, P4's tests, and P5's report, section 6: `swap_blocked` is told once, and once more when the borrowed
        account starts to cost money (cli_auto.pays), which the alert and the notice `keeping` then say."""
        rig, main, laptop, work = self.linked()

        def blocked(seconds):
            for _ in range(int(seconds // 10)):                     # auto-switch's ticks
                rig.pass_time(10)
                laptop.link.swap_needed("claude_cli", "out")
            return [(alert["title"], alert["message"]) for alert in self.windows(laptop, "swap_blocked")]

        def keeping():
            notice, = [one for one in laptop.engine.snapshot()["link"]["notice"] if one["kind"] == "keeping"]
            return notice["args"]["pays"]
        with mock.patch.dict(laptop.engine.active_identity, {"claude_cli": work.identity}):
            self.offer(laptop, None, "Every account of Main is in use or out of room.")
            (title, said), = blocked(cli_auto.SWAP_GRACE + 30)
            self.assertNotIn("usage credits", title)
            self.assertFalse(keeping())
            self.assertEqual(len(blocked(60)), 1)                   # told once while nothing changes
            with mock.patch.object(cli_auto, "pays", return_value=True):
                (title, said), _first = blocked(30)                 # the newest first
                self.assertTrue(title.endswith("now spends usage credits"), title)
                self.assertIn("spends real money", said)
                self.assertTrue(keeping())
                self.assertEqual(len(blocked(120)), 2)              # and once more only
        self.assertEqual(contract.validate_state(laptop.engine.snapshot()), [])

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

    def test_a_silent_desktop_is_told_after_an_hour_of_listening(self):
        """§8.3: a Main Mac that is a desktop is missed after ALERT_DESKTOP_UNHEARD, once, but only by a Mac that listened
        long enough to hear it (`there`): not by one that just woke, nor when the Main Mac is a laptop or unknown."""
        for kind, told in (("laptop", 0), (None, 0), ("desktop", 1)):
            with self.subTest(kind=kind):
                rig, main, laptop, _work = self.linked()
                laptop.link.store.note_peer(main.id, kind=kind)
                rig.pass_time(protocol.ALERT_DESKTOP_UNHEARD + 1)
                laptop.link._listen_anew()                              # it woke just now
                laptop.link._tell_silence(laptop.engine.clock())
                self.assertEqual(self.windows(laptop, "link_down"), [])
                rig.pass_time(protocol.OFFLINE_AFTER + 1)
                for _ in range(2):
                    laptop.link._tell_silence(laptop.engine.clock())
                down = self.windows(laptop, "link_down")
                self.assertEqual(len(down), told)
                if told:
                    self.assertIn("Last heard 1 hour ago. Look whether it is on", down[0]["message"])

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
        store.note_peer(main.id, swap=take)                          # auto-switch asked for it (Moves._take)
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
        self.assertIsNone(laptop.link._swap(laptop.engine.clock() + service_module.SWAP_NOTICE + 1))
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


class CadenceTests(RigTestCase):
    """§5.4 on the rig's clock: how long each Mac waits on its carrier, how often a Linked Mac's ctl goes, and when a
    Linked Mac takes its Main Mac for offline."""
    service = LinkService

    def linked(self):
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        rig.run()
        return rig, main, laptop

    @staticmethod
    def idle_for(seconds):
        return mock.patch.object(service_module.idle, "seconds_since_input", return_value=seconds)

    def watch(self, mac):
        """The page of `mac` polls visible, as it does every POLL_MS_LINKED while it is in front (§5.4)."""
        with self.idle_for(0.0):
            mac.link.watched(True)

    def test_each_mac_waits_on_its_carrier_as_long_as_section_5_4_says(self):
        rig, main, laptop = self.linked()
        with self.idle_for(3600.0):
            self.assertEqual(main.link._cadence(), (protocol.WAIT, 0.0))                 # a Linked Mac to serve
            self.assertEqual(laptop.link._cadence(), (0.0, protocol.LINKED_IDLE_POLL))   # nobody there, nothing open
            with mock.patch.object(main.link.store, "peers", return_value=[]):
                self.assertEqual(main.link._cadence(), (0.0, protocol.LINKED_IDLE_POLL))
            with mock.patch.object(laptop.link, "_open_requests", return_value=["rq"]):
                self.assertEqual(laptop.link._cadence(), (protocol.WAIT, 0.0))           # an answer is awaited
        with self.idle_for(protocol.ACTIVE_HOLD):
            self.assertEqual(laptop.link._cadence(), (protocol.WAIT, 0.0))               # its user is active
        self.watch(laptop)
        with self.idle_for(3600.0):
            self.assertEqual(laptop.link._cadence(), (protocol.WAIT, 0.0))               # its page is in front
            with mock.patch.object(laptop.link.carrier, "kind", "folder", create=True):
                self.assertEqual(laptop.link._cadence(), (0.0, protocol.FOLDER_POLL_BUSY))   # a folder can't wait
            rig.pass_time(protocol.WATCH_HOLD + 1)
            self.assertEqual(laptop.link._cadence(), (0.0, protocol.LINKED_IDLE_POLL))
            with mock.patch.object(laptop.link.carrier, "kind", "folder", create=True):
                self.assertEqual(laptop.link._cadence(), (0.0, protocol.FOLDER_POLL_IDLE))
            laptop.link.slowed_until = laptop.engine.real_time() + 3600       # over the day's budget (§4.13)
            self.assertEqual(laptop.link._cadence(), (0.0, protocol.SLOW_POLL))

    def test_a_linked_mac_speaks_more_often_while_it_is_watched_or_used(self):
        """Its ctl goes every PRESENCE_EVERY while its page is in front, every ACTIVE_EVERY while its user is active, and
        otherwise with the HEARTBEAT only."""
        rig, main, laptop = self.linked()

        def ctls(seconds, idle_s, *, watched=False):
            before = len(rig.notes)
            with self.idle_for(idle_s):
                for _ in range(int(seconds // 2)):
                    if watched:
                        self.watch(laptop)
                    rig.pass_time(2)
                    for mac in (laptop, main):
                        mac.turn()
            return [note.at for note in rig.notes[before:] if note.mac == "Laptop" and note.slot == "ctl"]
        self.assertEqual(ctls(120, 3600.0), [])
        active = ctls(180, 30.0)
        self.assertEqual([round(b - a) for a, b in zip(active, active[1:])], [protocol.ACTIVE_EVERY] * (len(active) - 1))
        self.assertGreaterEqual(len(active), 2)
        watched = ctls(120, 3600.0, watched=True)
        self.assertTrue(all(b - a <= protocol.PRESENCE_EVERY for a, b in zip(watched, watched[1:])), watched)
        self.assertGreaterEqual(len(watched), 120 // protocol.PRESENCE_EVERY)
        rig.pass_time(protocol.HEARTBEAT)
        self.assertEqual(len(ctls(4, 3600.0)), 1)                                 # the heartbeat

    def test_a_watched_linked_mac_takes_its_main_mac_for_offline_after_a_minute(self):
        """§5.4: nothing fresh for OFFLINE_HOT while its page has been in front that long: `offline`, and the banner; not
        watched, only after OFFLINE_AFTER."""
        rig, main, laptop = self.linked()
        rig.partition(main, laptop)

        def state(seconds, *, watched):
            """The state the page gets after `seconds` of turns, a tick every PACE as the engine ticks."""
            for step in range(int(seconds // 2)):
                if watched:
                    self.watch(laptop)
                rig.pass_time(2)
                laptop.turn()
                main.turn()
                if step % 5 == 4:
                    laptop.tick()
            with self.idle_for(3600.0):
                return laptop.engine.snapshot()["link"]["connection"]["state"]
        self.assertEqual(state(protocol.OFFLINE_HOT + 10, watched=False), "ok")
        self.assertEqual(state(protocol.OFFLINE_HOT - 10, watched=True), "ok")           # not watched long enough yet
        self.assertEqual(state(20, watched=True), "offline")
        self.assertIn("link_offline", [banner["kind"] for banner in laptop.engine.snapshot()["banners"]])
        rig.partition(main, laptop, on=False)
        self.watch(laptop)
        rig.run()
        self.assertEqual(state(2, watched=True), "ok")


class CarrierFaultTests(RigTestCase):
    """§4.10 and §0A A4 on the real service: what a carrier's errors and its early empty answers do to the link."""
    service = LinkService

    def linked(self):
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        rig.run()
        return rig, main, laptop

    def test_after_auth_or_gone_a_new_carrier_reads_from_the_start_and_nothing_is_deleted(self):
        """`auth` or `gone`: the state says `relay_lost`; after BACKOFF the next try opens a new carrier, whose first fetch
        starts at 0, so a stale read position can't starve it; the link, its peers, its rows and its keys stay."""
        rig, main, laptop = self.linked()
        link, original = laptop.link, carrier_module.MemoryCarrier.fetch
        for kind in ("auth", "gone"):
            with self.subTest(kind=kind):
                old = link.carrier
                self.assertGreater(old._after, 0)
                kept = (link.store.all_meta(), link.store.peers(), link.store.accounts(), laptop.keyring().load())
                with mock.patch.object(old, "fetch", side_effect=carrier_module.CarrierError(kind, status=401)):
                    laptop.turn()
                self.assertEqual(link.retry_at, link._uptime() + protocol.BACKOFF_FIRST)     # `ad2-link` waits
                laptop.engine.bump()
                self.assertEqual(laptop.engine.snapshot()["link"]["connection"]["state"], "relay_lost")
                fetched = []

                def fetch(carrier, wait):
                    fetched.append((carrier, carrier._after))
                    return original(carrier, wait)
                rig.pass_time(protocol.BACKOFF_FIRST)
                with mock.patch.object(carrier_module.MemoryCarrier, "fetch", fetch):
                    laptop.turn()
                (carrier, after), = fetched
                self.assertIsNot(carrier, old)
                self.assertEqual((link.carrier, after), (carrier, 0))
                self.assertEqual((link.store.all_meta(), link.store.peers(), link.store.accounts(),
                                  laptop.keyring().load()), kept)
                rig.run()
                laptop.engine.bump()
                self.assertEqual(laptop.engine.snapshot()["link"]["connection"]["state"], "ok")
        with mock.patch.object(link.carrier, "fetch", side_effect=carrier_module.CarrierError("gone")):
            laptop.turn()
        link.connect(link.carrier)                  # as pairing does once the relay is set up again (relay-again)
        laptop.turn()
        laptop.engine.bump()
        self.assertEqual(laptop.engine.snapshot()["link"]["connection"]["state"], "ok")

    def test_the_pause_after_auth_or_gone_doubles_from_one_new_carrier_to_the_next(self):
        """A relay that goes on saying `gone` is asked again after BACKOFF_FIRST, then twice that, and so on, each time
        with a new carrier; Try Again asks at once and starts the count anew."""
        rig, main, laptop = self.linked()
        link, waits, tried = laptop.link, [], []
        with mock.patch.object(carrier_module.MemoryCarrier, "fetch", side_effect=carrier_module.CarrierError("gone")):
            for _ in range(4):
                laptop.turn()
                tried.append(link.carrier)
                waits.append(link.retry_at - link._uptime())
                rig.pass_time(waits[-1])
            self.assertEqual(waits, [protocol.BACKOFF_FIRST * 2 ** n for n in range(4)])
            self.assertEqual(len({id(carrier) for carrier in tried}), 4)        # a new carrier for each try after one
            self.assertEqual(laptop.engine.action("link-retry", {}), {})
            self.assertEqual((link.failures, link.retry_at), (0, 0.0))
            laptop.turn()
            self.assertEqual(link.retry_at - link._uptime(), protocol.BACKOFF_FIRST)

    def test_an_empty_answer_in_under_a_second_is_followed_by_a_pause(self):
        """A fetch that may wait but comes back empty at once is followed by EMPTY_PAUSE, so `ad2-link` doesn't spin; one
        that brought something, or that waited, goes on at once."""
        rig, main, laptop = self.linked()
        link = laptop.link

        def run(fetched, seconds):
            pauses, turns = [], []

            def turn(wait):
                turns.append(wait)
                link.fetched = fetched
                if len(turns) == 3:
                    link._stopping.set()
                return bool(fetched)
            clock = iter([step * seconds for step in range(100)])
            with mock.patch.object(link, "_cadence", return_value=(protocol.WAIT, 0.0)), \
                    mock.patch.object(link, "turn", side_effect=turn), \
                    mock.patch.object(link, "_pause", side_effect=lambda pause, **_: pauses.append(pause)), \
                    mock.patch.object(service_module.time, "monotonic", side_effect=lambda: next(clock)):
                link._fetching()
            link._stopping.clear()
            return turns, pauses
        self.assertEqual(run(0, 0), ([protocol.WAIT] * 3, [protocol.EMPTY_PAUSE] * 3))
        self.assertEqual(run(2, 0), ([protocol.WAIT] * 3, []))
        self.assertEqual(run(0, 2), ([protocol.WAIT] * 3, []))


class NoteTests(RigTestCase):
    """§4.3 steps 2 and 3 on the real service: a note in a wire version this build doesn't speak, and numbers beyond
    reason. The sender's own check of safe mode (decision 23) is off for the notes no honest build sends."""
    service = LinkService

    def linked(self):
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        rig.run()
        return rig, main, laptop

    @staticmethod
    def send(mac, change):
        """`mac` sends its next ctl to each peer with `change` made to it."""
        made = mac.link._ctl
        with mock.patch.object(mac.link, "_ctl", side_effect=lambda peer, number=None: change(made(peer, number))), \
                mock.patch.object(service_module, "safe_mode", return_value=False):
            mac.link.unsent = True
            mac.turn()

    @staticmethod
    def take(mac):
        """`mac` takes what came, and sends nothing meanwhile."""
        with mock.patch.object(mac.link, "_send", return_value=False):
            mac.turn()

    def test_a_note_in_a_wire_version_this_build_does_not_speak_changes_only_its_mac_s_line(self):
        """Its versions and app are written to that Mac's line in link_peers, which then says that one of the two needs
        an update; nothing else of it is read, and one line of the log says it was dropped."""
        rig, main, laptop = self.linked()
        store, link = main.link.store, main.link
        line = store.peer(laptop.id)
        kept = (store.accounts(), store.moves(), store.epoch_floor(), link.heard.get(laptop.id), link.counter._last)
        self.send(laptop, lambda note: {**note, "pv": 3, "pv_range": [2, 3], "app": "2.9.0"})
        with mock.patch.object(service_module.diagnostics, "log") as logged:
            self.take(main)
        self.assertEqual([(call.args[0], call.kwargs) for call in logged.call_args_list],
                         [("link.note_dropped", {"reason": "version", "slot": "ctl"})])
        changed = store.peer(laptop.id)
        self.assertEqual((changed["pv_min"], changed["pv_max"], changed["app"]), (2, 3, "2.9.0"))
        self.assertEqual({key: value for key, value in changed.items() if key not in ("pv_min", "pv_max", "app")},
                         {key: value for key, value in line.items() if key not in ("pv_min", "pv_max", "app")})
        self.assertEqual((store.accounts(), store.moves(), store.epoch_floor(), link.heard.get(laptop.id),
                          link.counter._last), kept)
        main.engine.bump()
        mac, = (one for one in main.engine.snapshot()["link"]["macs"] if one["name"] == "Laptop")
        self.assertEqual(mac["state"], "update_needed")

    def test_an_echo_beyond_reason_is_dropped_and_one_within_it_lifts_the_counter(self):
        """A Linked Mac that says it took a note of the Main Mac's numbered more than ECHO_STEP_MAX past the Main Mac's
        own counter is not believed: the note is dropped whole and the counter stays. One within reason is what a Mac
        put back whole, keychain and all, hears (§0A A2): its next number is past it."""
        rig, main, laptop = self.linked()
        counter = main.link.counter
        last = counter._last
        self.send(laptop, lambda note: {**note, "echo": {**note["echo"], "ctl": last + protocol.ECHO_STEP_MAX + 1}})
        self.take(main)
        self.assertEqual((main.link.dropped[-1:], counter._last), (["beyond"], last))
        self.send(laptop, lambda note: {**note, "echo": {**note["echo"], "ctl": last + 50}})
        self.take(main)
        self.assertEqual(counter._last, last + 50)
        self.assertEqual(main.link.next_seq(), last + 51)

    def test_an_epoch_beyond_reason_in_a_linked_mac_s_holdings_drops_its_note(self):
        """§4.3 step 3: no Mac can use the epochs up in one jump. What it holds at an epoch within reason is taken."""
        rig, main, laptop = self.linked()
        codex = main.add("codex", CODEX)
        rig.lend(codex, laptop)
        rig.run()
        laptop.tick()
        floor, said = main.link.store.epoch_floor(), main.link.said.get(laptop.id)
        self.assertEqual([one["identity"] for one in said], [codex.identity])
        self.send(laptop, lambda note: {**note, "holdings": [{**one, "epoch": floor + protocol.EPOCH_STEP_MAX + 1}
                                                             for one in note["holdings"]]})
        self.take(main)
        self.assertEqual((main.link.dropped[-1:], main.link.said.get(laptop.id), main.link.store.epoch_floor()),
                         (["beyond"], said, floor))
        self.send(laptop, lambda note: {**note, "holdings": [{**one, "epoch": floor + 7} for one in note["holdings"]]})
        self.take(main)
        self.assertEqual([one["epoch"] for one in main.link.said.get(laptop.id)], [floor + 7])

    def test_a_floor_beyond_reason_from_a_linked_mac_is_dropped_and_the_main_mac_s_is_believed(self):
        """The Main Mac drops a ctl whose floor is more than EPOCH_STEP_MAX above its own; a Linked Mac takes the Main
        Mac's floor as it comes; the first note of a Mac just added may bring a high one (a link that had one)."""
        rig, main, laptop = self.linked()
        floor = main.link.store.epoch_floor()
        high = floor + protocol.EPOCH_STEP_MAX + 1
        self.send(laptop, lambda note: {**note, "floor": high})
        self.take(main)
        self.assertEqual((main.link.dropped[-1:], main.link.store.epoch_floor()), (["beyond"], floor))
        self.send(main, lambda note: {**note, "floor": high})
        self.take(laptop)
        self.assertEqual(laptop.link.store.epoch_floor(), high)
        air = rig.mac("Air")
        made = air.link._ctl
        with mock.patch.object(air.link, "_ctl", side_effect=lambda peer, number=None: {
                **made(peer, number), "floor": max(made(peer, number)["floor"], 2 * high)}):
            rig.link(main, air)
        self.assertTrue(main.link.fresh(air.id))
        self.assertGreaterEqual(main.link.store.epoch_floor(), 2 * high)

    @staticmethod
    def asking(laptop, main, asked, numbers):
        """The Laptop sends one ctl that asks for these (action, body), with new ids; the Main Mac takes it."""
        NoteTests.send(laptop, lambda note: {**note, "requests": [
            {"id": f"{next(numbers):016x}", "action": action, "body": body} for action, body in asked]})
        NoteTests.take(main)

    def test_a_mac_s_readings_are_kept_only_for_what_it_holds_and_go_with_the_holding(self):
        """REVIEW-SECURITY-2 V4, §0A A34 point 4: a ctl with readings of an account the Main Mac holds itself and of 62
        ids that name none leaves only the reading of the one the Laptop holds; that one goes when it gives it back."""
        rig, main, laptop = self.linked()
        codex = main.add("codex", CODEX)
        main.add("codex", "spare@example.com")
        held, other = main.account(CODEX)["id"], main.account("spare@example.com")["id"]
        rig.lend(codex, laptop)
        rig.run()
        laptop.link.send_soon()
        rig.run()
        self.assertEqual((rig.where(codex)["on"], set(main.link.readings)), (["Laptop"], {(laptop.id, held)}))
        own, = laptop.link._readings()
        made_up = [{**own, "main_id": f"acct_{number:04d}"} for number in range(protocol.READINGS_MAX - 2)]
        self.send(laptop, lambda note: {**note, "readings": [own, {**own, "main_id": other}, *made_up]})
        self.take(main)
        self.assertEqual((set(main.link.readings), main.link.reading(other)), ({(laptop.id, held)}, None))
        rig.give_back(codex)
        rig.run()
        laptop.link.send_soon()
        rig.run()
        self.assertEqual((rig.where(codex)["on"], main.link.readings), (["Main"], {}))

    def test_reads_are_kept_for_read_gap_and_only_for_an_id_that_names_an_account(self):
        """REVIEW-SECURITY-2 V4, §0A A34 point 4: `refresh` from afar of 30 ids that name no account leaves no entry in
        `reads`; one of an account, and one of every account, do, until READ_GAP is over."""
        rig, main, laptop = self.linked()
        main.add("codex", CODEX)
        key, numbers = main.account(CODEX)["id"], iter(range(1, 1_000_000))
        self.asking(laptop, main, [("refresh", {"id": f"acct_{number:04d}"}) for number in range(protocol.LIST_MAX - 2)]
                    + [("verify", {"id": key}), ("refresh", {})], numbers)
        self.assertEqual(set(main.link.reads), {(laptop.id, "verify", key), (laptop.id, "refresh", None)})
        rig.pass_time(service_module.READ_GAP)
        laptop.link.send_soon()
        rig.run()
        self.asking(laptop, main, [("refresh", {"id": key})], numbers)
        self.assertEqual(set(main.link.reads), {(laptop.id, "refresh", key)})

    def test_at_most_asked_max_requests_of_one_mac_wait_and_the_rest_are_answered_busy(self):
        """REVIEW-SECURITY-2 V4, §0A A34 point 4: while what was asked can't run, the Main Mac keeps ASKED_MAX of one
        Mac's requests waiting; the next ones are answered `busy` and never run."""
        rig, main, laptop = self.linked()
        main.add("codex", CODEX)
        key, numbers, cap = main.account(CODEX)["id"], iter(range(1, 1_000_000)), service_module.ASKED_MAX
        with mock.patch.object(main.link, "_run_asked"):           # `ad2-link-act` is busy with something long
            for start in range(0, cap + protocol.LIST_MAX, protocol.LIST_MAX):
                self.asking(laptop, main, [("rename", {"id": key, "label": f"Name {number}"})
                                           for number in range(start, start + protocol.LIST_MAX)], numbers)
        waiting = [one["body"]["label"] for mac, one in main.link.asked if mac == laptop.id]
        busy = [result for result, _sizes in main.link.results.get(laptop.id, {}).values()]
        self.assertEqual((len(waiting), waiting[-1], len(busy)), (cap, f"Name {cap - 1}", protocol.LIST_MAX))
        self.assertEqual({(one["ok"], one["code"], one["error"]) for one in busy},
                         {(False, "busy", words.wait_for_answers("Main"))})
        main.link._run_asked()
        self.assertEqual((main.account(CODEX)["label"], len(main.link.asked)), (f"Name {cap - 1}", 0))

    def lent_to_the_laptop(self):
        """Main, Laptop and Air linked; the Main Mac's Codex account lent to the Laptop, whose newest holdings name it.
        `says(mac, health)` sends `mac`'s ctl with that one holding (none without `health`), which the moves don't read
        here (what they make of it is theirs, V3), and answers (`refused`, `dead`) on the Main Mac."""
        rig = self.rig(moves=SmallMoves)
        main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
        rig.link(main, laptop, air)
        codex = main.add("codex", CODEX)
        rig.lend(codex, laptop)
        rig.run()
        ref, (holding,) = protocol.account_ref(*codex.account), main.link.said[laptop.id]

        def says(mac, health=None):
            with mock.patch.object(main.link.moves, "on_holdings"):
                self.send(mac, lambda note: {**note, "holdings": [{**holding, "health": health}] if health else []})
                self.take(main)
            return main.link.refused(ref), main.link.dead(ref)
        return rig, main, laptop, air, codex, says

    def test_refused_and_dead_come_only_from_the_mac_the_account_was_given_to(self):
        """§0A A35 point 6 (P8-12), which words REVIEW-SECURITY-2 V8 (A34 point 6) anew. While the Laptop holds the
        account the Main Mac lent it, and once it is nobody's at that lend's epoch (as `_holders` leaves it when the
        Laptop says its sign-in died), the Laptop's holdings say whether it is refused or dead. The Air, which never
        held it, says so in vain; and the Laptop too, once it is removed."""
        rig, main, laptop, air, codex, says = self.lent_to_the_laptop()
        held = [says(air, "refused"), says(air, "needs_signin"), says(laptop, "refused"), says(laptop, "needs_signin")]
        main.link.store.set_account(*codex.account, holder=None, status="signin")
        nobodys = [says(laptop, "refused"), says(laptop, "needs_signin"), (says(laptop), says(air, "needs_signin"))[1]]
        says(laptop, "needs_signin")
        main.link.store.remove_peer(laptop.id)
        self.assertEqual((held, nobodys, (main.link.refused(protocol.account_ref(*codex.account)),
                                          main.link.dead(protocol.account_ref(*codex.account)))),
                         ([(False, False), (False, False), (True, False), (False, True)],
                          [(True, False), (False, True), (False, False)], (False, False)))

    def test_past_the_epoch_of_the_give_nobody_s_word_counts_and_a_frozen_row_says_nothing(self):
        """§0A A35 point 6: the account is nobody's at an epoch above the lend to the Laptop, so no give at the row's
        epoch is on record: the Laptop's word that its sign-in died counts for nothing, and the Main Mac's own row,
        frozen since the lend, says nothing either, whatever it holds. Whether a give is on record is kept only once
        no such move is open: one `sent` may yet come back declined."""
        rig, main, laptop, air, codex, says = self.lent_to_the_laptop()
        epoch = main.link.store.account(*codex.account)["epoch"]
        main.link.store.set_account(*codex.account, holder=None, status="signin", epoch=epoch + 1)
        main.engine.store.update(main.account(CODEX)["id"], credential_state="reauth_required")
        self.assertEqual((says(laptop, "refused"), says(laptop, "needs_signin")), ((False, False), (False, False)))
        store, move, later = main.link.store, "cd" * 16, epoch + 2
        store.add_move(move, kind="lend", provider="codex", identity=codex.identity, giver=main.id, receiver=air.id,
                       epoch=later, side="giver", state="freezing")
        store.set_move(move, "sent")
        given = [main.link._given_to(air.id, codex.account, later)]
        store.set_move(move, "returned")            # the Air declined it: the giver's side says `returned`
        self.assertEqual([*given, main.link._given_to(air.id, codex.account, later)], [True, False])

    def test_a_holder_that_only_a_claim_named_says_nothing(self):
        """§0A A38 point 3, which widens A35 point 6 from an account nobody holds to every account (REVIEW-SECURITY-3's
        note on V8). While the lend to the Laptop is the row's, the Laptop's word and reading count. A claim that the
        Main Mac believed writes the row anew: first the Laptop's own at an epoch above that lend, from which moment its
        reading kept from before counts no more either; then the Air's, which is named there (`info.named`). No give at
        the row's epoch went to the Air: what its holdings say of a refused or dead sign-in counts for nothing, nor does
        its health in a deck. What it reads is only shown (§0A A42 point 3): the deck has its time, but not its
        credential, and `reading`, which T5 and T7 go by, has none of it. One reading is kept for each row."""
        rig, main, laptop, air, codex, says = self.lent_to_the_laptop()
        key, ref, (holding,) = main.account(CODEX)["id"], protocol.account_ref(*codex.account), main.link.said[laptop.id]
        reading = main.link.reading(key)
        reading = {**reading, "at": 4321.0, "credential": {**(reading["credential"] or {}), "expires_at": 9876.0}}

        def told(mac, health):
            """`mac`'s ctl with the account's holding and reading, which the moves don't read here; and what counts."""
            with mock.patch.object(main.link.moves, "on_holdings"):
                self.send(mac, lambda note: {**note, "holdings": [{**holding, "health": health}], "readings": [reading]})
                self.take(main)
            main.engine.snapshot()
            made, = (one for one in deck.build_deck(main.engine, main.engine.raw, laptop.id)["accounts"]
                     if one["id"] == key)
            return (main.link.dead(ref), main.link.refused(ref), made["health"], main.link.reading(key) is not None,
                    made["checked"], made["credential"].get("expires_at") == 9876.0)

        lent = told(laptop, "needs_signin")
        epoch = main.link.store.account(*codex.account)["epoch"]
        main.link.store.set_account(*codex.account, holder=laptop.id, status="lent", epoch=epoch + 1)
        higher = main.link.dead(ref), main.link.reading(key) is not None, (laptop.id, key) in main.link.readings
        main.link.store.set_account(*codex.account, holder=air.id, status="lent", epoch=epoch + 2)
        main.link.store.note_peer(air.id, named={ref: epoch + 2})
        claimed = [told(air, "needs_signin"), told(air, "refused")]
        self.assertEqual((lent, higher, claimed), ((True, False, "needs_signin", True, 4321.0, True), (False, False, True),
                                                   [(False, False, "ok", False, 4321.0, False)] * 2))
        self.assertEqual([mac for mac, _key in main.link.readings], [air.id])

    def test_a_lent_account_is_as_old_as_the_reading_of_the_mac_that_has_it(self):
        """The Main Mac can't read an account it lent. On its own page and in the deck the account has the numbers of the
        Mac that has it, as old as that Mac's reading: not the age of the Main Mac's own last one, by which it was stale
        for good after a quarter of an hour, its limits looked refilled, and no Mac told that it ran low. A look that
        failed there is newer than the numbers it left. Numbers older than the Main Mac's own change nothing."""
        rig, main, laptop, _air, codex, _says = self.lent_to_the_laptop()
        key, before = main.account(CODEX)["id"], main.engine.clock()
        week = {"id": "seven_day", "kind": "weekly", "label": "Weekly", "used": 40.0, "known": True, "minutes": 10080,
                "reset": before + 9 * 86400, "started": True}
        main.engine.store.observe(key, {"checked": before, "windows": [week]}, at=before)
        rig.pass_time(8 * 86400)
        now = main.engine.clock()
        usage = {"checked": now - 60, "windows": [{**week, "used": 90.0}]}
        reading = {"main_id": key, "at": now - 60, "usage": usage, "error": None, "credential": None}

        def shown(**parts):
            main.link.readings[laptop.id, key] = {**reading, **parts}
            main.engine.bump()
            here = next(one for one in main.engine.snapshot()["accounts"] if one["id"] == key)
            self.assertEqual(contract.validate_state(main.engine.snapshot()), [])
            there = next(one for one in deck.build_deck(main.engine, main.engine.raw, laptop.id)["accounts"]
                         if one["id"] == key)
            self.assertEqual((there["last_good_at"], there["checked"]), (here["last_good_at"], here["checked"]))
            return here["last_good_at"], here["checked"], here["age_tier"] == "stale", (here["error"] or {}).get("code")
        own = main.account(CODEX)["last_good_at"]
        self.assertEqual(shown(), (now - 60, now - 60, False, None))
        failed = {"code": "network", "message": "No answer.", "since": now - 10}
        self.assertEqual(shown(at=now - 5, error=failed), (now - 60, now - 5, False, "network"))
        self.assertEqual(shown(usage={**usage, "checked": now + 900}), (now, now - 60, False, None))
        self.assertEqual(shown(usage=None), (own, now - 60, True, None))
        self.assertEqual(shown(usage={**usage, "checked": own - 60}), (own, now - 60, True, None))

    def test_remove_this_mac_forgets_what_that_mac_said_and_read_and_no_longer_answers_its_hello(self):
        """§0A A34 point 7, the service's half: Remove This Mac drops what the removed Mac said it holds (`said`), its
        readings and its reads at once, beside `asked`, `lending` and `results`. A new hello of that Mac is kept, so
        the next heartbeat's ctl echoes it and that Mac can still hear of its removal (§6.9 M3), but it makes no ctl
        at once."""
        rig = self.rig(moves=Moves)                 # the real one, with Remove This Mac
        main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
        rig.link(main, laptop, air)
        codex = main.add("codex", CODEX)
        rig.lend(codex, laptop)
        rig.run()
        key, link, ref = main.account(CODEX)["id"], main.link, protocol.short_ref("mac", laptop.id)
        for mac in (laptop.id, air.id):
            link.readings[mac, key], link.reads[mac, "refresh", key] = {"main_id": key}, 0.0
        self.assertIn(laptop.id, link.said)
        plan = main.engine.action("link-remove-plan", {"mac": ref})["plan"]
        main.engine.action("link-remove", {"mac": ref, "plan_id": plan["plan_id"]})
        self.assertIsNotNone(link.store.peer(laptop.id)["removed"])
        self.assertEqual((laptop.id in link.said, list(link.readings), list(link.reads)),
                         (False, [(air.id, key)], [(air.id, "refresh", key)]))
        link.unsent = False
        self.send(laptop, lambda note: {**note, "hello": "cd" * 16})
        self.take(main)
        self.assertEqual((link.hellos[laptop.id], link.unsent), ("cd" * 16, False))

    def test_a_removed_macs_notes_make_the_main_mac_send_nothing_before_the_heartbeat(self):
        """§0A A41 point 3 (REVIEW-END-SECURITY E3), the service's half: the notes of a removed Mac that ignores its
        removal make the Main Mac send nothing, to it or to another Mac: not a new hello, not `presence.watching` (of a
        removed Mac only hello, echo, unlinked and moves are read, §4.3 step 2). The removed Mac gets its ctl, with
        `removed`, by the heartbeat only."""
        rig = self.rig(moves=Moves)                 # the real one, with Remove This Mac
        main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
        rig.link(main, laptop, air)
        rig.run()
        ref = protocol.short_ref("mac", laptop.id)
        plan = main.engine.action("link-remove-plan", {"mac": ref})["plan"]
        with mock.patch.object(laptop.link.moves, "was_removed"):      # a thief's Mac doesn't leave
            main.engine.action("link-remove", {"mac": ref, "plan_id": plan["plan_id"]})
            rig.run()
            rig.pass_time(protocol.DECK_GAP)        # the deck that says so reaches Air first, by itself
            rig.run()
            since = len(rig.notes)
            for n in range(1, 5):
                rig.pass_time(protocol.PRESENCE_EVERY + 5)
                self.send(laptop, lambda note, n=n: {**note, "hello": f"{n:032x}",
                                                     "presence": {**note["presence"], "watching": True}})
                main.turn()
            quiet = [(note.recipient, note.slot) for note in rig.notes[since:] if note.mac == "Main"]
            rig.pass_time(protocol.HEARTBEAT)
            main.turn()
        later = [(note.recipient, note.slot) for note in rig.notes[since:] if note.mac == "Main"]
        self.assertEqual((len(rig.notes) > since, quiet, (laptop.id, "ctl") in later),
                         (True, [], True))
        self.assertEqual((main.link.hellos[laptop.id], laptop.id in main.link.watchers, laptop.id in main.link.owed),
                         (f"{4:032x}", False, False))

    def test_a_return_that_a_removal_overtakes_is_answered_before_unlink_anyway_is_offered(self):
        """§0A A51: the Laptop unlinks and gives the account it borrowed back, and the Main Mac removes it before it has
        read that. Its answer, `removed`, goes at once: the Laptop keeps the account, and never comes to offer Unlink
        Anyway, which would give it up. A removed Mac that only makes moves up gets REMOVED_ANSWERS such answers at most;
        after that, and once REMOVED_SOON is over, its answers come by the heartbeat (A41 point 3)."""
        for provider in protocol.LINK_PROVIDERS:
            with self.subTest(provider):
                rig = self.rig(moves=Moves)
                main, laptop = rig.mac("Main"), rig.mac("Laptop")
                rig.link(main, laptop)
                main.add(provider, "home@example.test", live=True)
                work = main.add(provider, WORK_EMAIL)
                rig.live(60)
                self.assertIn("move", rig.lend(work, laptop))
                rig.run()
                laptop.add(provider, "own@example.test", live=True)
                laptop.link.moves.unlink()
                laptop.tick()
                laptop.turn()
                self.assertEqual((laptop.move_state(work), main.account(work)["owner"]), ("sent", "moved"))
                main.link.moves.remove(laptop.id)
                rig.live(protocol.UNLINK_WAIT / 2)
                self.assertEqual((laptop.link.store.role(), rig.where(work)["on"]), ("standalone", ["Laptop"]))
                rig.check()
        rig = self.rig(moves=Moves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        with mock.patch.object(laptop.link.moves, "was_removed"):       # a thief's Mac doesn't leave
            main.link.moves.remove(laptop.id)
            rig.run()

            def answers(tries, seconds):
                since = len(rig.notes)
                for n in range(tries):
                    rig.pass_time(seconds)
                    self.send(laptop, lambda note, n=n: {**note, "moves": [{
                        "id": f"{since + n:032x}", "kind": "return", "provider": "codex", "identity": "made-up",
                        "main_id": None, "epoch": 1, "swap_for": None, "fingerprint": None, "otk": "0a" * 8,
                        "sealed": "eHh4eA=="}]})
                    for _ in range(2):
                        main.turn()
                return sum(note.mac == "Main" for note in rig.notes[since:])
            self.assertEqual(answers(12, 5), protocol.REMOVED_ANSWERS)
            rig.pass_time(protocol.REMOVED_SOON)
            main.link.answered_removed.clear()
            main.turn()
            self.assertEqual(answers(4, 5), 0)

    def test_a_mac_without_a_computer_name_or_host_name_calls_itself_mac(self):
        """The lead, after P1's c9f6912 (§0A A38 point 6): the name a Mac gives itself when it finds no computer name and
        no host name goes to the other Macs, where "This Mac" is no Mac's name and would get a number. It is "Mac". No
        command runs here: the command fails and the host name is empty."""
        with mock.patch.object(service_module, "safe_mode", return_value=False), mock.patch.object(
                service_module.subprocess, "run", side_effect=OSError) as run, mock.patch.object(
                service_module.socket, "gethostname", return_value=""):
            self.assertEqual(service_module.computer_name(), "Mac")
        self.assertEqual(run.call_count, 1)

    def test_a_goodbye_that_comes_again_does_nothing(self):
        """REVIEW-SECURITY-2 V9, §0A A34 point 6: the last ctl of the Laptop's Unlink is taken once (`info.goodbye`, then
        Moves.left). The same note, played again from the carrier, is dropped as an old one: Moves.left doesn't run
        again, and `info.goodbye` stays as it was."""
        rig, main, laptop = self.linked()
        laptop.link.unlinked = True
        laptop.link.send_soon()
        laptop.turn()
        goodbye = [note for note in rig.notes if note.mac == "Laptop" and note.slot == "ctl"][-1]
        with mock.patch.object(main.link.moves, "left") as left:
            main.turn()
            told = main.link.store.peer(laptop.id)["info"]["goodbye"]
            main.link.store.update_peer(laptop.id, info={**main.link.store.peer(laptop.id)["info"], "goodbye": {}})
            rig.replay(goodbye)
            main.turn()
        self.assertEqual((left.call_count, main.link.dropped[-1:]), (1, ["seq"]))
        self.assertEqual((told.keys(), main.link.store.peer(laptop.id)["info"]["goodbye"]), ({"answers", "holdings"}, {}))

    def test_a_mac_that_renames_itself_from_afar_leaves_a_line(self):
        """REVIEW-SECURITY-2 V5's line, §0A A18 point 6, A34 point 6: "{old name} now calls itself {new name}." in the
        Main Mac's history, with the name the Main Mac shows, also when that one needs a number; a ctl with the same
        name again leaves none, nor one with a name that reads as the one shown (pairing.same_name), which is kept as
        that Mac spells it."""
        rig, main, laptop = self.linked()

        def calls_itself(name):
            self.send(laptop, lambda note: {**note, "name": name})
            self.take(main)
            return main.link.store.peer(laptop.id)["name"]
        self.assertEqual([calls_itself(name) for name in ("Air", "Main", "Main", "\u041cain")],     # a Cyrillic Em
                         ["Air", "Main 2", "Main 2", "\u041cain 2"])
        self.assertEqual([event["message"] for event in main.engine.store.events(2)],
                         [words.calls_itself("Air", "Main 2"), words.calls_itself("Laptop", "Air")])
        self.assertEqual(words.calls_itself("Laptop", "Air"), "Laptop now calls itself Air.")


class SleepTests(RigTestCase):
    """§0A A10 and A11 on the real service, with the clock that goes on while a Mac sleeps (Engine.real_uptime, which
    the rig passes in as Mac.uptime): what is recent, whether a Linked Mac's deck is the current one, whether another
    Mac is there, and a request that lay at the carrier over a sleep."""
    service = LinkService

    def linked(self, carrier="memory"):
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop, carrier=carrier)
        self.codex = main.add("codex", CODEX)
        rig.pass_time(protocol.DECK_GAP)
        laptop.link.send_soon()
        rig.run()
        return rig, main, laptop

    def asleep(self, rig, mac, seconds):
        """`mac` sleeps `seconds`: the clock of time.monotonic() stands still there, the one that goes on in sleep
        doesn't. Its engine's next tick sees the sleep and tells the link (Engine._check_resume)."""
        awake, up = mac.monotonic(), mac.link._uptime()
        mac.sleep()
        rig.pass_time(seconds)
        mac.wake()
        self.assertEqual((mac.monotonic(), mac.link._uptime() - up), (awake, seconds))
        mac.tick()

    @staticmethod
    def nobody_looks():
        return mock.patch.object(service_module.idle, "seconds_since_input", return_value=3600.0)

    @staticmethod
    def exchange(first, then):
        """One round trip: `first` sends a ctl, `then` takes it and answers with one that echoes it, `first` takes that."""
        first.link.send_soon()
        first.turn()
        then.turn()
        then.link.send_soon()
        then.turn()
        first.turn()

    def test_what_is_recent_and_the_current_deck_go_by_the_clock_that_goes_on_in_sleep(self):
        """A ctl is recent when it echoes one sent within RECENT by that clock, so a sleep of the Linked Mac or of the
        Main Mac ends it; a Linked Mac that asks in vain whether its deck is the current one says so, not that its Main
        Mac can't be reached, and the next round trip makes it so."""
        rig, main, laptop = self.linked()
        with self.nobody_looks():
            self.exchange(laptop, main)
            self.assertEqual((laptop.link.recent(main.id), laptop.link.deck_is_current(), main.link.recent(laptop.id)),
                             (True, True, True))
            self.asleep(rig, laptop, protocol.RECENT + 1)
            link = laptop.link
            self.assertEqual((link.recent(main.id), link.deck_is_current()), (False, False))
            self.assertTrue(link._ctl(link.store.peer(main.id))["presence"]["watching"])
            self.assertEqual(link._connection("linked", laptop.engine.clock())[0], "ok")
            self.exchange(laptop, main)
            self.assertEqual((link.recent(main.id), link.deck_is_current()), (True, True))
            self.assertFalse(link._ctl(link.store.peer(main.id))["presence"]["watching"])
            self.asleep(rig, main, protocol.RECENT + 1)
            self.assertFalse(main.link.recent(laptop.id))
            self.exchange(main, laptop)
            self.assertTrue(main.link.recent(laptop.id))

    def test_after_the_main_mac_s_own_sleep_or_outage_another_mac_is_not_known_to_be_there_or_not(self):
        """§5.4, §0A A10 point 11: `there` is None until a note comes (True) or this Mac has been awake and has reached
        its carrier for OFFLINE_AFTER since its wake, or since its carrier failed for OFFLINE_HOT or longer (False). A
        note that lay at the carrier over such a gap comes in the carrier's first answer after it, and says nothing of
        now: its Mac may have slept ever since."""
        rig, main, laptop = self.linked()
        link = main.link
        self.assertIs(link.there(laptop.id), True)
        with self.nobody_looks():
            laptop.link.send_soon()
            laptop.turn()                                           # a ctl that lies at the carrier while the Main Mac
            laptop.sleep()                                          # sleeps, and the Laptop sleeps on
            self.asleep(rig, main, protocol.OFFLINE_AFTER + 60)
            main.turn()
            self.assertEqual(link.heard.get(laptop.id), link._uptime())     # taken now, and fresh ...
            self.assertIsNone(link.there(laptop.id))                # ... but it may be from before the sleep
            laptop.wake()
            laptop.link.send_soon()
            rig.run()
            self.assertIs(link.there(laptop.id), True)              # one written since
            laptop.sleep()
            rig.live(protocol.OFFLINE_AFTER - 30)
            self.assertIs(link.there(laptop.id), True)              # heard within OFFLINE_AFTER
            rig.live(60)
            self.assertIs(link.there(laptop.id), False)             # silent while the Main Mac listened all along
            with mock.patch.object(link.carrier, "fetch", side_effect=carrier_module.CarrierError("unreachable")):
                for _ in range(4):
                    rig.pass_time(protocol.OFFLINE_HOT / 3)
                    main.turn()
                self.assertIsNone(link.there(laptop.id))            # its own carrier fails: it can't tell
            main.turn()
            self.assertIsNone(link.there(laptop.id))                # back after OFFLINE_HOT: it listens anew
            rig.live(protocol.OFFLINE_AFTER - 30)
            self.assertIsNone(link.there(laptop.id))
            rig.live(60)
            self.assertIs(link.there(laptop.id), False)
            laptop.wake()
            laptop.link.send_soon()
            rig.run()
            self.assertIs(link.there(laptop.id), True)

    def ask(self, laptop, main, label, email=CODEX):
        """The Laptop's page renames the account on the Main Mac's view; nobody waits for the answer."""
        there = protocol.short_ref("mac", main.id)
        with mock.patch.object(protocol, "ACTION_WAIT", 0.01):
            answer = laptop.engine.action("rename", {"id": main.account(email)["id"], "label": label, "mac": there})
        self.assertIs(answer["queued"], True)

    def test_a_request_that_lay_at_the_carrier_over_a_sleep_never_runs(self):
        """§0A A10 point 7, A11: the Main Mac runs a request only from a ctl that echoes one of its own of the last
        RECENT by its clock, sleep included, and the Linked Mac names it for REQUEST_TTL by its own. So a request that
        lay at the carrier while the Main Mac slept, or while the Linked Mac slept and the relay held it back, never
        runs; over a shared folder both are ten minutes, and one that lay five minutes still runs."""
        for carrier, sleeper, seconds, runs in (("memory", "Main", protocol.RECENT + 30, False),
                                                ("memory", "Laptop", protocol.REQUEST_TTL + 30, False),
                                                ("folder", "Main", 300, True),
                                                ("folder", "Main", protocol.RECENT_FOLDER + 30, False)):
            with self.subTest(carrier=carrier, sleeper=sleeper, seconds=seconds):
                rig, main, laptop = self.linked(carrier)
                with self.nobody_looks():
                    label = main.account(CODEX)["label"]
                    if sleeper == "Main":
                        main.sleep()
                    else:
                        rig.partition(main, laptop)             # the relay holds the Laptop's notes back
                    self.ask(laptop, main, "Later")
                    laptop.turn()
                    self.asleep(rig, rig[sleeper], seconds) if sleeper == "Laptop" else rig.pass_time(seconds)
                    if sleeper == "Main":
                        main.wake()
                        main.tick()
                    else:
                        rig.partition(main, laptop, on=False)
                    rig.run()
                    rig.live(120)
                    self.assertEqual(main.account(CODEX)["label"], "Later" if runs else label)

    def test_an_auto_borrow_with_nobody_watching_takes_one_round_trip_more(self):
        """§5.4: the last ctl a Linked Mac has can be minutes old, so the Main Mac answers the first note of a swap with
        a ctl, and the Laptop sends the same request again with it, which runs and is answered; one sent within RECENT
        of the last runs at once. (Which account the Main Mac lends for a swap is the moves': the rig's stand-in for
        them picks none, and answers that it failed.)"""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        work, spare = main.add("claude_cli", TellingTests.WORK), main.add("claude_cli", TellingTests.SPARE)
        rig.lend(work, laptop)
        rig.run()
        seen, real = [], main.link._requests

        def requests(mac, listed):
            if listed:
                seen.append(main.link.recent(mac))
            return real(mac, listed)
        with self.nobody_looks(), mock.patch.object(main.link, "_requests", side_effect=requests):
            rig.live(protocol.RECENT * 3)
            with mock.patch.dict(laptop.engine.active_identity, {"claude_cli": work.identity}):   # until a tick
                TellingTests.offer(laptop, main.account(spare)["id"])
                laptop.link.swap_needed("claude_cli", "out")
                self.assertEqual(len(TellingTests.swaps(laptop)), 1)
                rig.run()
            self.assertEqual((seen, TellingTests.swaps(laptop)), ([False, True], []))      # asked twice, answered once
            self.assertEqual(len([key for key in main.link.served if key[0] == laptop.id]), 1)
            seen.clear()
            self.exchange(laptop, main)
            self.ask(laptop, main, "Later", TellingTests.SPARE)
            rig.run()
            self.assertEqual((seen, main.account(spare)["label"]), ([True], "Later"))


class CopiedMacTests(test_link_copied.CopiedTestCase):
    """§0A A12 point 1 on the real service, in the copied-Mac engineer's rig (the real Moves since 9441550, with their
    stand-ins for asks 5 and 12 of reports/P3-copied.md): a copy opens no carrier, sends no note and reads none; its
    state; the notice `copied` with and without an app that is still signed in; the plan of Use Them Here on a copy of
    a Linked Mac and of a Main Mac; and a start on a locked keychain, which says `keys_missing` until it can tell that
    this is a copy."""
    service = LinkService
    USE = ("use_here", "join")

    def shown(self, mac):
        state = mac.engine.snapshot()
        self.assertEqual(contract.validate_state(state), [])
        link = state["link"]
        return (link["role"], link["connection"]["state"],
                [(one["kind"], one["level"], one["args"], one["actions"]) for one in link["notice"]])

    def planned(self, mac):
        answer = mac.engine.action("link-copy-use-plan", {})
        self.assertEqual(contract.validate_answer("link-copy-use-plan", answer), [])
        plan = answer["plan"]
        return plan["mac"], plan["was_main"], [one["account"] for one in plan["keeps"]], [
            one["account"] for one in plan["signin"]]

    def test_a_copy_of_a_linked_mac_speaks_to_nobody_and_says_what_it_is(self):
        rig, main, laptop, work, codex = self.lent()
        air = rig.mac("Air", copy_of=laptop.copy())
        air.tick()
        self.assertSignedOut(air, work, codex)
        self.assertEqual(self.shown(air), ("standalone", "copied", [
            ("copied", "bad", {"mac": "Laptop", "signed_in": []}, list(self.USE))]))
        self.assertEqual(self.planned(air), ("Laptop", False, [air.account(who)["id"] for who in (work, codex)], []))
        rig.live(120)
        self.assertEqual((air.link.carrier, air.link.role, self.said(rig, air)), (None, "standalone", []))
        self.assertEqual(air.link.store.role(), "linked")         # its database still names the link it came with

    def test_a_login_made_by_hand_on_a_copy_is_its_own_and_one_that_came_along_goes_out(self):
        """reports/P3-copied.md ask 8: the mirror finds a login of a frozen row's account in Claude Code, and
        LinkService.frozen_live has Moves.turned_up judge it by its fingerprint (§0A A12 point 1)."""
        rig, main, laptop, work, codex = self.lent()
        air = rig.mac("Air", copy_of=laptop.copy())
        air.tick()
        session = air.session()                 # it ran on the Air before the copy and remembers Work's login
        session.login = laptop.live_login()
        session.write_back(name=False)
        rig.live(60)
        self.assertSignedOut(air, work, codex)  # it came along: out again
        session.end()
        air.type_login("claude_cli", WORK_EMAIL)     # /login in a terminal of the Air
        rig.live(120)
        row = air.account(work)
        self.assertEqual((row["owner"], row["flags"].get("copied"), air.live("claude_cli")), ("v2", None, work.identity))
        self.assertTrue(air.link.copied)        # Codex's account still has the mark: only the owner decides
        self.assertEqual(self.said(rig, air), [])

    def test_a_copy_of_a_main_mac_plans_a_sign_in_for_what_another_mac_had(self):
        rig, main, laptop, home, work, codex = self.main_lent()
        mini = rig.mac("Mini", copy_of=main.copy())
        mini.tick()
        self.assertEqual(self.shown(mini)[:2], ("standalone", "copied"))
        there, was_main, keeps, signin = self.planned(mini)
        self.assertEqual((there, was_main, sorted(keeps), signin),
                         ("Main", True, sorted(mini.account(who)["id"] for who in (home, codex)), [mini.account(work)["id"]]))
        rig.live(60)
        self.assertEqual((mini.link.carrier, self.said(rig, mini)), (None, []))

    def test_an_account_this_mac_only_shows_is_the_main_macs_also_on_a_copy_of_it(self):
        """§5.2, §5.3: a row of the deck is where the deck says, the Main Mac has its history, and what is asked here
        without naming that Mac is refused. A copy of the Main Mac that joined has the same ids: its own rows, put away
        when it joined, say nothing."""
        rig, main, laptop, home, work, codex = self.main_lent()
        air = rig.mac("Air", copy_of=main.copy())
        air.tick()
        rig.link(main, air)
        rig.live(120)
        key, label = main.account(home)["id"], main.account(home)["label"]
        self.assertEqual(air.account(home)["id"], key)
        for mac in (laptop, air):
            with self.subTest(mac=mac.name):
                state = mac.engine.snapshot()
                self.assertEqual(contract.validate_state(state), [])
                shown, = (one for one in state["accounts"] if one["id"] == key)
                self.assertEqual((shown["place"], shown["remote"], shown["in_use_on"]), ("main", True, "Main"))
                for action in ("rename", "remove-plan", "switch-plan", "refresh"):
                    with self.assertRaises(DeckError) as refused:
                        mac.engine.action(action, {"id": key, "label": "Mine"})
                    self.assertEqual((refused.exception.code, str(refused.exception)),
                                     ("unsupported", f"Choose Main at the top right to change {label}."))
                with mock.patch.object(mac.link, "remote", return_value={}) as asked:
                    mac.engine.history(key)
                self.assertEqual(asked.call_args.args[0], "history")

    def test_the_notice_says_which_app_is_still_signed_in_with_what_came_along(self):
        """An API key in Codex's auth.json and a Claude Code login that can't be read stay where they are (§6.11)."""
        rig, main, laptop = self.linked()
        laptop.add("claude_cli", WORK_EMAIL, live=True)
        (laptop.paths.codex_home / "auth.json").write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "x"}))
        air = rig.mac("Air", copy_of=laptop.copy(), start=False)
        rig.keychains.put_item(air.keychain, SERVICE, "casey", b"[]")
        air.start()
        air.tick()
        (kind, level, args, actions), = self.shown(air)[2]
        self.assertEqual((kind, args), ("copied", {"mac": "Laptop", "signed_in": ["claude_cli", "codex"]}))
        text, = (one["text"] for one in air.engine.snapshot()["link"]["notice"])
        self.assertEqual(text, "This AccountDeck was copied from Laptop. Its sign-ins work on one Mac at a time. Claude "
                               "Code is still signed in with a copied sign-in. Codex is still signed in with a copied "
                               "sign-in.")

    def test_a_copy_that_starts_on_a_locked_keychain_says_keys_missing_until_it_can_tell(self):
        """Its items are in that keychain, so nothing tells it that it is a copy: its start waits, reads nothing, opens
        no carrier and does nothing in either app. Meanwhile the logins that came along are in both apps, as they came
        (excused until the first pass after the keychain opens, as test_link_copied does for N42)."""
        rig, main, laptop, work, codex = self.lent()
        air = rig.mac("Air", copy_of=laptop.copy(), start=False)
        air.lock()
        rig.excused.update((work, codex))
        air.start()
        self.assertFalse(air.engine.started or air.link.ready)
        name = air.link.name()
        self.assertEqual(self.shown(air), ("linked", "keys_missing", [
            ("keys_missing", "bad", {"mac": name, "waiting": True}, ["open_macs"])]))
        rig.live(30)
        self.assertEqual((air.link.carrier, self.said(rig, air)), (None, []))
        air.unlock()
        air.tick()
        air.tick()
        rig.excused.difference_update((work, codex))
        rig.check()
        self.assertTrue(air.engine.started and air.link.copied)
        self.assertSignedOut(air, work, codex)
        self.assertEqual(self.shown(air)[:2], ("standalone", "copied"))
        rig.live(60)
        self.assertEqual((air.link.carrier, self.said(rig, air)), (None, []))


class ClaimTests(RigTestCase):
    """A Linked Mac says it has an account that no move gave it (§0A A10 point 8, A12 point 4), on the real service and
    the real moves: one line in the Main Mac's history, one alert, the notice `claimed`, which has no end of its own,
    and the deck's `link.claimed`; only the Main Mac puts the notice away."""
    service = LinkService
    DAY = 24 * 3600

    def claimed(self):
        rig = self.rig(moves=Moves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add("claude_cli", test_link_copied.HOME, live=True)
        work = main.add("claude_cli", WORK_EMAIL)
        main.engine.update_settings({"quiet_hours": None})     # the rig's hours are the quiet ones, which it waits out
        rig.link(main, laptop)
        for mac in (main, laptop):
            mac.tick()
        rig.run()
        rig.may_lose(work)                      # the Laptop has no sign-in of it: the claim is false (S22)
        key = main.account(work)["id"]
        held = laptop.link.moves.holdings
        claim = {"provider": "claude_cli", "identity": work.identity, "main_id": key, "epoch": 5, "status": "held",
                 "keep": False, "idle_s": 0.0, "login_ends_at": None, "health": "ok"}
        patch = mock.patch.object(laptop.link.moves, "holdings", lambda: [*held(), claim])
        patch.start()
        self.addCleanup(patch.stop)
        laptop.link.send_soon()
        rig.run()
        rig.live(alerts.HOLD + 30)              # the alert engine's quiet period after a start (P5)
        return rig, main, laptop, work

    @staticmethod
    def notices(mac):
        state = mac.engine.snapshot()
        assert contract.validate_state(state) == [], contract.validate_state(state)
        return [(one["kind"], one["args"]) for one in state["link"]["notice"] if one["kind"] == "claimed"]

    @staticmethod
    def told(mac, but=()):
        """The history lines of claims, and the alerts `claimed` apart from those with an id in `but`."""
        return ([event["message"] for event in mac.engine.store.events(50) if "says it has" in event["message"]],
                [alert["title"] for alert in mac.engine.store.alerts(include_dismissed=True, limit=1000)
                 if alert["window"] == "claimed" and alert["id"] not in but])

    @staticmethod
    def in_deck(laptop, work):
        entry, = (one for one in laptop.link.deck["accounts"] if one["provider"] == "claude_cli"
                  and one["link"]["ref"] == protocol.account_ref("claude_cli", work.identity))
        return entry["link"]["claimed"]

    def test_a_claim_is_said_once_and_its_notice_stands_until_the_main_mac_puts_it_away(self):
        rig, main, laptop, work = self.claimed()
        label = main.account(work)["label"]
        said = (["Laptop says it has " + label + ". This Mac put its own sign-in for it away."],
                ["Laptop says it has " + label])
        self.assertEqual(self.told(main), said)
        first = {alert["id"] for alert in main.engine.store.alerts(include_dismissed=True, limit=1000)}
        ref = protocol.short_ref("mac", laptop.id)                     # what its Dismiss names (§0A A41 point 5)
        self.assertEqual(self.notices(main), [("claimed", {"mac": "Laptop", "ref": ref, "labels": [label]})])
        self.assertEqual((self.notices(laptop), self.told(laptop)), ([], ([], [])))
        rig.pass_time(protocol.DECK_GAP)
        laptop.link.send_soon()
        rig.run()
        self.assertEqual(self.in_deck(laptop, work), {"gone": None})
        rig.pass_time(8 * self.DAY)              # no end of its own: a week later it still stands, said once
        rig.live(120)
        self.assertEqual((self.notices(main), self.told(main, first)), (
            [("claimed", {"mac": "Laptop", "ref": ref, "labels": [label]})], (said[0], [])))
        with self.assertRaises(DeckError) as refused:
            laptop.engine.action("link-dismiss", {"kind": "claimed"})
        self.assertEqual(refused.exception.code, "invalid")
        self.assertEqual(main.engine.action("link-dismiss", {"kind": "claimed"}), {})
        self.assertEqual(self.notices(main), [])
        rig.pass_time(protocol.DECK_GAP)
        laptop.link.send_soon()
        rig.run()
        gone = self.in_deck(laptop, work)["gone"]
        self.assertIsInstance(gone, (int, float))
        rig.live(120)
        self.assertEqual((self.notices(main), self.told(main, first)), ([], (said[0], [])))     # it doesn't come back

    def test_a_claim_that_put_nothing_away_has_a_notice_of_its_own(self):
        """§0A A38 points 1 and 4: the moves write `info.claimed` for every claim, also where this Mac had no sign-in of
        its own to put away. The moves say which claims put one away (`back_from`); the others
        have a notice of their own, `away` false, with its own Needs-you item and alert: "Main has no record of
        lending it to Laptop." Where the moves can't say, every claim keeps the put-away words, as before. The moves
        don't write such a claim yet (P3's part of A38), so it is written here. Then the Main Mac restarts, while the
        Laptop is quiet: a fresh ctl that no longer names an account would end its claim (`Moves._holders`)."""
        rig, main, laptop, work = self.claimed()
        laptop.stop()
        spare = main.add("claude_cli", "spare@example.test")
        work_label, spare_label = main.account(work)["label"], main.account(spare)["label"]
        claimed = main.link.store.peer(laptop.id)["info"]["claimed"]
        main.link.store.note_peer(laptop.id, claimed={**claimed, protocol.account_ref(*spare.account): None})
        main.restart()
        ref = protocol.short_ref("mac", laptop.id)
        unlent = "Main has no record of lending it to Laptop. If Laptop shouldn’t have it, remove Laptop in Settings › Macs."
        main.engine.bump()
        self.assertEqual(self.notices(main), [
            ("claimed", {"mac": "Laptop", "ref": ref, "labels": [work_label]}),
            ("claimed", {"mac": "Laptop", "ref": ref, "labels": [spare_label], "away": False})])
        rig.live(alerts.HOLD + 30)
        state = main.engine.snapshot()
        texts = [one["text"] for one in state["link"]["notice"] if one["kind"] == "claimed"]
        self.assertEqual(texts[1], f"Laptop says it has {spare_label}. {unlent}")
        self.assertEqual([(item["key"], item["args"].get("away")) for item in state["needs"]["items"]
                          if item["kind"] == "claimed"], [(f"claimed:{ref}", None), (f"claimed:unlent:{ref}", False)])
        self.assertEqual([alert["message"] for alert in main.engine.store.alerts(include_dismissed=True, limit=1000)
                          if alert["window"] == "claimed" and spare_label in alert["title"]], [unlent])
        unlent_notice = next(one for one in state["link"]["notice"] if one["args"].get("away") is False)
        flagged, twice = copy.deepcopy(state), copy.deepcopy(state)     # `away` is a flag; one of each kind for each Mac
        flagged["link"]["notice"] = [{**unlent_notice, "args": {**unlent_notice["args"], "away": "no"}}]
        twice["link"]["notice"].append(unlent_notice)
        self.assertEqual([bool(contract.validate_state(one)) for one in (state, flagged, twice)], [False, True, True])
        self.assertEqual((alerts._claimed("Main", "Laptop", ["A", "B"], away=False),
                          alerts._claimed("Main", "Laptop", ["A"], away=False, left=True)), (
            "Main has no record of lending them to Laptop. If Laptop shouldn’t have them, remove Laptop in Settings › "
            "Macs.", "Main has no record of lending it to Laptop."))

    def test_a_claim_names_the_app_where_two_of_its_accounts_share_a_label(self):
        """§0A A41 point 6 (REVIEW-END-SECURITY E7): where two accounts in a claim's list have the same label, each says
        its app, in the notice and so in its Needs-you item and its alert; a label that is there once doesn't. The
        claims are written here as in the test before, and the Main Mac restarts while the Laptop is quiet. The moves
        can't say here which claims put a sign-in away (`back_from` raises NotImplementedError), so all five keep the
        put-away words in one list, as before A38 (`_put_away_for`)."""
        rig, main, laptop, work = self.claimed()
        laptop.stop()
        work_label = main.account(work)["label"]           # put away for the claim: it keeps its label
        accounts = [work, main.add("claude_cli", "home2@example.test"), main.add("codex", "work2@example.test"),
                    main.add("codex", "home3@example.test"), main.add("claude_cli", "spare@example.test")]
        for one, label in zip(accounts[1:], ("home", work_label, "home", "spare")):
            self.assertEqual(main.engine.action("rename", {"id": main.account(one)["id"], "label": label}), {})
        main.link.store.note_peer(laptop.id, claimed={protocol.account_ref(*one.account): None for one in accounts})
        main.restart()
        with mock.patch.object(main.link.moves, "back_from", mock.Mock(side_effect=NotImplementedError), create=True):
            rig.live(alerts.HOLD + 30)
            (notice,), (item,), said = self.found(main)
        names = [f"{work_label} (Claude Code)", "home (Claude Code)", f"{work_label} (Codex)", "home (Codex)", "spare"]
        self.assertEqual((notice["args"]["labels"], item["args"]["labels"], "away" in notice["args"]),
                         (names, names, False))
        self.assertEqual(said[0], (                                                             # the newest alert
            f"Laptop says it has {work_label} (Claude Code), home (Claude Code), {work_label} (Codex), home (Codex) "
            "and spare", "Main put its own sign-ins for them away. If that’s wrong, remove Laptop in Settings › Macs."))
        self.assertEqual((words.apart([("work", "codex")]), words.apart([("a", "codex"), ("b", "codex")])),
                         (["work"], ["a", "b"]))

    def goodbye(self):
        """(rig, Main, Laptop, Air, Work): the Laptop's last word keeps Work at an epoch that no give explains, so it
        is a claim made in a goodbye (§0A A34 point 3), played as P3's GoodbyeTests.last_word does. The Laptop has gone
        then; the Air stays."""
        rig = self.rig(moves=Moves)
        main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
        main.add("claude_cli", test_link_copied.HOME, live=True)
        work = main.add("claude_cli", WORK_EMAIL)
        main.engine.update_settings({"quiet_hours": None})
        rig.link(main, laptop, air)
        for mac in (main, laptop, air):
            mac.tick()
        rig.run()
        rig.may_lose(work)                      # the Laptop has no sign-in of it
        kept = {"provider": "claude_cli", "identity": work.identity, "main_id": None, "epoch": 5, "status": "kept",
                "keep": False, "idle_s": 0.0, "login_ends_at": None, "health": "ok"}
        main.link.store.note_peer(laptop.id, goodbye={"holdings": [kept], "answers": []})
        main.link.moves.left(laptop.id, [], [])
        laptop.stop()
        rig.live(alerts.HOLD + 30)
        self.assertIsNotNone(main.link.store.peer(laptop.id)["removed"])
        return rig, main, laptop, air, work

    @staticmethod
    def found(mac):
        """What the Main Mac shows of claims: the notices and the Needs-you items `claimed`, and the alerts."""
        state = mac.engine.snapshot()
        assert contract.validate_state(state) == [], contract.validate_state(state)
        return ([one for one in state["link"]["notice"] if one["kind"] == "claimed"],
                [one for one in state["needs"]["items"] if one["kind"] == "claimed"],
                [(alert["title"], alert["message"]) for alert in mac.engine.store.alerts(include_dismissed=True,
                                                                                        limit=1000)
                 if alert["window"] == "claimed"])

    def deck_of(self, rig, air, work):
        rig.pass_time(protocol.DECK_GAP)
        air.link.send_soon()
        rig.run()
        return self.in_deck(air, work)

    def test_a_claim_made_in_a_goodbye_stands_after_that_mac_has_gone(self):
        """§0A A36 points 1 and 2: the notice carries `left` and only Dismiss, the Needs-you item is keyed by the gone
        Mac's name, one alert says it in the same words, and the deck's `link.claimed` names it."""
        rig, main, laptop, air, work = self.goodbye()
        label = main.account(work)["label"]
        detail = "Main put its own sign-in for it away when Laptop was unlinked. To use it on Main, sign in again."
        (notice,), (item,), said = self.found(main)
        self.assertEqual((notice["args"], notice["actions"], notice["text"]), (
            {"mac": "Laptop", "ref": protocol.short_ref("mac", laptop.id), "labels": [label], "left": True}, ["dismiss"],
            f"Laptop says it has {label}. {detail}"))
        self.assertEqual((item["key"], item["args"]["left"], [button["id"] for button in item["actions"]]),
                         ("claimed:Laptop", True, ["dismiss"]))
        self.assertEqual(said, [(f"Laptop says it has {label}", detail)])
        # The Air's claim of Work was put away long ago: it doesn't hide the one that stands.
        air_claimed = {protocol.account_ref("claude_cli", work.identity): main.engine.clock() - self.DAY}
        main.link.store.note_peer(air.id, claimed=air_claimed)
        self.assertEqual(self.deck_of(rig, air, work), {"gone": None})
        rig.live(120)
        self.assertEqual(len(self.found(main)[2]), 1)                   # said once

    def test_putting_it_away_writes_the_time_on_the_removed_mac(self):
        rig, main, laptop, air, work = self.goodbye()
        ref = protocol.account_ref("claude_cli", work.identity)
        self.assertEqual(main.engine.action("link-dismiss", {"kind": "claimed"}), {})
        self.assertIsInstance(main.link.store.peer(laptop.id)["info"]["claimed"][ref], (int, float))
        self.assertEqual(self.found(main)[:2], ([], []))
        self.assertIsNone(self.deck_of(rig, air, work))
        rig.live(120)
        self.assertEqual(len(self.found(main)[2]), 1)                   # and not again

    def test_putting_one_claim_away_puts_only_that_one_away(self):
        """§0A A41 point 5 (REVIEW-END-SECURITY E7): the Dismiss of a Needs-you item names its notice, the Mac and the
        kind (`mac`, `away`), and only those claims get their time. The Laptop, gone with a goodbye, has two notices
        (for Work this Mac put a sign-in away, for Spare none); the Air, still linked, claims Work. A request without
        `mac` puts every claim away, as before; one that names a Mac the link doesn't have, none."""
        rig, main, laptop, air, work = self.goodbye()
        spare = main.add("claude_cli", "spare@example.test")
        work_ref, spare_ref = (protocol.account_ref(*one.account) for one in (work, spare))
        laptop_mac, air_mac = (protocol.short_ref("mac", one.id) for one in (laptop, air))
        store = main.link.store
        store.note_peer(laptop.id, claimed={**store.peer(laptop.id)["info"]["claimed"], spare_ref: None})
        store.note_peer(air.id, claimed={work_ref: None})
        back = {laptop.id: [(work.account, None, None)]}         # what this Mac put away on that Mac's word

        def standing():
            return [sorted(ref for ref, gone in store.peer(mac)["info"]["claimed"].items() if gone is None)
                    for mac in (laptop.id, air.id)]

        def press(key):
            item, = (one for one in self.found(main)[1] if one["key"] == key)
            button, = (one for one in item["actions"] if one["id"] == "dismiss")
            return button["args"], main.engine.action(button["name"], button["args"])

        with mock.patch.object(main.link.moves, "back_from", lambda mac: back.get(mac, []), create=True):
            self.assertEqual((standing(), sorted(item["key"] for item in self.found(main)[1])), (
                [sorted([work_ref, spare_ref]), [work_ref]],
                ["claimed:Laptop", "claimed:unlent:Laptop", f"claimed:unlent:{air_mac}"]))
            state = main.engine.snapshot()                      # the notice's `ref` is a Mac's ref
            state["link"]["notice"][0]["args"]["ref"] = "Laptop"
            self.assertEqual([problem.split(":")[0] for problem in contract.validate_state(state)],
                             ["link.notice[0].args.ref"])
            self.assertEqual(press("claimed:unlent:Laptop"),
                             ({"kind": "claimed", "mac": laptop_mac, "away": False}, {}))
            self.assertEqual(standing(), [[work_ref], [work_ref]])
            self.assertIsInstance(store.peer(laptop.id)["info"]["claimed"][spare_ref], (int, float))
            self.assertEqual(press(f"claimed:unlent:{air_mac}"), ({"kind": "claimed", "mac": air_mac, "away": False}, {}))
            self.assertEqual(standing(), [[work_ref], []])
            self.assertEqual(main.engine.action("link-dismiss", {"kind": "claimed", "mac": "mac_000000", "away": True}),
                             {})
            for wrong in ({"mac": laptop_mac, "away": "yes"}, {"mac": 7, "away": True}, {"mac": laptop_mac}):
                with self.assertRaises(DeckError) as refused:
                    main.engine.action("link-dismiss", {"kind": "claimed", **wrong})
                self.assertEqual(refused.exception.code, "invalid")
            self.assertEqual(standing(), [[work_ref], []])
            store.note_peer(air.id, claimed={work_ref: None})
            self.assertEqual(main.engine.action("link-dismiss", {"kind": "claimed"}), {})
            self.assertEqual((standing(), self.found(main)[:2]), ([[], []], ([], [])))

    def test_a_claim_of_a_mac_the_owner_removed_shows_nothing(self):
        """§0A A36 point 3: Remove This Mac gives each claim of that Mac that stands its time as it removes it (P3's
        Moves.remove, set by hand here). Nothing of that claim is found after: no notice, no item, no alert again."""
        rig, main, laptop, work = self.claimed()
        ref, said = protocol.account_ref("claude_cli", work.identity), self.found(main)[2]
        with main.link.store.transaction():
            main.link.store.note_peer(laptop.id, claimed={ref: main.engine.clock()})
            main.link.store.remove_peer(laptop.id)
        laptop.stop()
        rig.live(120)
        self.assertEqual(self.found(main), ([], [], said))
        self.assertEqual(deck._claimed(main.link), {})


class HolderWordTests(test_link_merge.MergeTestCase):
    """§0A A42 point 1 (A38 point 3 on a third Mac, after `1707339`): the deck says `link.refused` for a holder that
    is neither the Main Mac nor the one `speaker` names. Its sign-in is then nobody's word, so the Air's own sign-in of
    the account is not put away on it, by the plan's rule 1 or by hand, nor does T1 let it go: it goes to the Main Mac
    by rule 2, which loses nothing."""

    def three(self):
        """(rig, Main, Laptop, Air, Work): the Main Mac has Work; both other Macs are linked, their plans done."""
        rig = self.rig(moves=Moves)
        main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
        main.add("claude_cli", test_link_merge.HOME, live=True)
        work = main.add("claude_cli", test_link_merge.WORK)
        main.engine.update_settings({"quiet_hours": None})
        rig.link(main, laptop, air, review=True)
        for mac in (main, laptop, air):
            mac.tick()
        rig.run()
        self.over(rig, laptop)
        self.over(rig, air)
        return rig, main, laptop, air, work

    def judged(self, air, who):
        """The Air's deck on account `who` (holder, status, refused), and what its rules say of its own sign-in: the
        plan's, the one by hand, and T1's healthy one elsewhere."""
        link = self.entry(air, who)["link"]
        row, = [one for one in air.engine.store.accounts() if one["identity"] == who.identity]
        return ((link["holder"], link["status"], link["refused"]), merge._judge(air.link, air.link.deck, row)[0],
                merge._judge_later(air.link, air.link.deck, row)[:2],
                air.link.moves._healthy_elsewhere("claude_cli", who.identity))

    def test_a_claimers_word_puts_no_other_macs_sign_in_away(self):
        """The Laptop claims Work, which the Main Mac believes: it puts its own away (A38 point 2). The Air's own Work,
        signed in by hand, goes to the Main Mac, which holds the account again; without `refused` it was put away too,
        and no Mac had a working one."""
        rig, main, laptop, air, work = self.three()
        rig.may_lose(work)                      # the Laptop has no sign-in of it: the claim is false (S22)
        held = laptop.link.moves.holdings
        claim = {"provider": "claude_cli", "identity": work.identity, "main_id": main.account(work)["id"], "epoch": 5,
                 "status": "held", "keep": False, "idle_s": 0.0, "login_ends_at": None, "health": "ok"}
        with mock.patch.object(laptop.link.moves, "holdings", lambda: [*held(), claim]):
            laptop.link.send_soon()
            rig.run()
            rig.live(60)
            typed = air.type_login("claude_cli", test_link_merge.WORK)
            air.tick()
            rig.live(30)
            self.assertEqual(self.judged(air, work), ((laptop.id, "lent", True), "coming", ("coming", None), False))
            rig.live(test_link_merge.SETTLE + 60)
        self.assertEqual((rig.where(typed)["on"], self.link_row(main, work)["holder"]), (["Main"], main.id))

    def test_an_adopted_holders_word_puts_no_other_macs_sign_in_away_either(self):
        """The Laptop's own Solo (`adopted`, which the Main Mac shows) has no give either. While a session on the Laptop
        uses it, the Air's own Solo goes to the Main Mac; once that session has ended for OWN_SETTLE, the Laptop's is put
        away by rule 1, as the Main Mac has a working one now."""
        rig, main, laptop, air, work = self.three()
        theirs = laptop.type_login("claude_cli", test_link_merge.SOLO)
        session = laptop.session()
        laptop.tick()
        rig.live(30)
        typed = air.type_login("claude_cli", test_link_merge.SOLO)
        air.tick()
        rig.live(30)
        self.assertEqual(self.judged(air, theirs), ((laptop.id, "adopted", True), "coming", ("coming", None), False))
        rig.live(test_link_merge.SETTLE + 60)
        self.assertEqual((rig.where(typed)["on"], rig.where(theirs)["on"], self.link_row(main, theirs)["holder"]),
                         (["Main"], ["Laptop"], main.id))
        session.end()
        rig.live(test_link_merge.SETTLE + 60)
        self.assertEqual((rig.where(typed)["on"], rig.where(theirs)["on"], self.put_away_on(rig, theirs)),
                         (["Main"], [], ["Laptop"]))
        rig.nothing_lost()


class EndOfLinkTests(RigTestCase):
    """§6.8 and §6.9: the end of a Linked Mac's link leaves one line in its own history, from `link_meta.left`, which
    the moves write (reports/P3.md, "For the lead" 44)."""
    service = LinkService

    @staticmethod
    def lines(mac):
        return [event["message"] for event in mac.engine.store.events(50) if "this Mac" in event["message"]]

    def test_unlink_and_a_removal_each_leave_one_line_on_the_mac_that_leaves(self):
        rig = self.rig(moves=Moves)
        main, laptop, air = rig.mac("Main"), rig.mac("Laptop"), rig.mac("Air")
        rig.link(main, laptop, air)
        laptop.link.moves.unlink()
        ref = protocol.short_ref("mac", air.id)
        plan = main.engine.action("link-remove-plan", {"mac": ref})["plan"]
        main.engine.action("link-remove", {"mac": ref, "plan_id": plan["plan_id"]})
        for _ in range(6):
            for mac in rig.macs:
                mac.tick()
            rig.run()
        laptop.link.connect(None)               # once: the link's end is not told again
        self.assertEqual([(mac.link.store.role(), self.lines(mac)) for mac in (laptop, air)], [
            ("standalone", ["Unlinked this Mac from Main."]),
            ("standalone", ["Main removed this Mac from the link. What it held stays here."])])
        self.assertEqual(self.lines(main), [])
        self.assertEqual(words.ended("removed", words.THE_MAIN),
                         "The Main Mac removed this Mac from the link. What it held stays here.")


class SettingsTests(RigTestCase):
    """What the Engine reads of its settings when it starts."""
    service = LinkService

    def test_quiet_hours_saved_as_off_are_off_after_a_restart(self):
        """The lead, on P4's note of 20:58: Quiet hours off is saved as null, and the next Engine on the same data folder
        read that as a setting never saved, so the hours were back at 22 to 8 after every start (2.2.0 and 2.3.0 did the
        same). Off stays off now, and hours that were set stay those hours."""
        rig = self.rig(moves=SmallMoves)
        main = rig.mac("Main")
        said = []
        for hours in (None, [21, 7], None):
            main.engine.update_settings({"quiet_hours": hours})
            main.restart()
            said.append(main.engine.prefs.get("quiet_hours"))
        self.assertEqual(said, [None, [21, 7], None])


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

    def test_a_state_holds_together_while_an_account_comes_into_use(self):
        """A state looks at who is signed in for its accounts, and the link's part of it looks again. A borrow or a switch
        that ends between the two gave one that contradicts itself (once in CI, on December 15, 2026): it is put together
        again. A fault that stays stops safe mode, as before."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        work = main.add("claude_cli", self.WORK)
        rig.lend(work, laptop)
        rig.run()
        engine, key, looks = laptop.engine, laptop.account(work)["id"], []
        links = engine.link.state

        def ends_meanwhile(now):
            looks.append(now)
            engine.active_identity["claude_cli"] = work.identity
            return links(now)

        with mock.patch.dict(engine.active_identity, {"claude_cli": None}), (
                mock.patch.object(engine.link, "state", ends_meanwhile)):
            engine.bump()
            row = next(one for one in engine.snapshot()["accounts"] if one["id"] == key)
            self.assertEqual((row["active"], row["in_use_on"], len(looks)), (True, "Laptop", 2))
        with mock.patch.object(engine.link, "state", lambda now: {**links(now), "role": "nobody"}):
            engine.bump()
            with self.assertRaisesRegex(AssertionError, "Invalid engine snapshot"):
                engine.snapshot()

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


class NoticeWordsTests(unittest.TestCase):
    """Words of `link.notice` that no walk of the rig shows."""

    def test_a_linked_mac_the_relay_no_longer_knows_may_have_been_removed(self):
        """§0A A40 point 10 (REVIEW-END-CODE F9): a Linked Mac removed while it was off for more than 30 days finds that
        the relay doesn't know the link, though the Main Mac's relay is fine. Its notice names both ways out, and opens
        Settings › Macs, where it says to unlink (`open_macs`, §0A A45 point 3). The Main Mac's own words stay."""
        def text(role):
            return words.notice("relay_lost", role=role, me="Laptop", now=0, main="Studio", deleted=False)["text"]
        self.assertEqual((text("linked"), text("main")), (
            "The relay doesn’t know this link any more. Every account stays where it is. If you removed this Mac on "
            "Studio, unlink it in Settings › Macs. If not, set the relay up again on Studio.",
            "The relay doesn’t know this link any more. Every account stays where it is until the relay is set up again."))
        buttons = [words.notice("relay_lost", role=role, me="Laptop", now=0, main="Studio", deleted=gone)["actions"]
                   for role in ("linked", "main") for gone in (False, True)]
        self.assertEqual(buttons, [["open_macs"], ["open_macs"], ["relay_again"], ["stop"]])


class MergeWordsTests(RigTestCase):
    """The words of a row of the merge plan (§7.4, `link.merge.rows[].text`): a `retired` row whose sign-in here no
    longer works keeps nothing, and says so (the lead, after P8-12, from the merge engineer's fourth task)."""
    service = LinkService
    KEPT, GONE = "Main already has work. The sign-in here is put away for now.", (
        "Main already has work. The sign-in here no longer works, so nothing is kept.")

    def test_a_retired_row_that_does_not_work_here_says_nothing_is_kept_whatever_it_waits_for(self):
        said = {(works, waits): words.merge_row("retired", "work", "codex", "Main", waits=waits, works=works)
                for works in (True, False) for waits in (None, "session", "mac")}
        self.assertEqual(said, {
            (True, None): self.KEPT,
            (True, "session"): "Codex is running here with work. Its sign-in is put away for now when that session ends.",
            (True, "mac"): "work’s sign-in here is put away for now once the Mac that has it was heard from.",
            (False, None): self.GONE, (False, "session"): self.GONE, (False, "mac"): self.GONE})
        self.assertEqual([words.merge_row(outcome, "work", "codex", "Main", works=False) for outcome in ("coming", "signin")],
                         [words.merge_row(outcome, "work", "codex", "Main") for outcome in ("coming", "signin")])

    def test_the_plan_says_so_for_a_row_whose_sign_in_here_no_longer_works(self):
        """The Laptop's own Work goes by rule 1, as the Main Mac has a healthy one. Once the Laptop's no longer works
        (`reauth_required`, as `merge._works` reads it), the row in its state says that nothing is kept."""
        rig = self.rig(moves=Moves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        main.add("codex", "home@example.test", live=True)
        main.add("codex", "work@example.test")
        laptop.add("codex", "work@example.test")
        rig.link(main, laptop, review=True)
        for mac in (main, laptop):
            mac.tick()
        rig.run()

        def row():
            found, = laptop.engine.snapshot()["link"]["merge"]["rows"]
            return found["outcome"], found["waits"], found["text"]
        before = row()
        laptop.engine.store.update(laptop.account("work@example.test")["id"], credential_state="reauth_required")
        laptop.engine.bump()
        self.assertEqual((before, row()), (("retired", False, self.KEPT), ("retired", False, self.GONE)))


if __name__ == "__main__":
    unittest.main()
