"""What linking changes where AccountDeck decides and tells (SPEC §7): a Linked Mac asks for another account instead of
switching by itself, the Main Mac alone lends and alone decides about limit resets, and an alert is shown on one Mac.
The link's service is a small stand-in here (`Link`), over the real link tables."""
import datetime as dt
from pathlib import Path
import re
import time
import types
import unittest
from unittest import mock

from tests.helpers import SyntheticTestCase, new_uuid, terminal_login
from tests.test_cli_policy import HOUR, NOW, account, decide
from tests.test_resets import cedar, weekly_grant

from accountdeck import alerts, cli_auto, cli_policy, notify, reset_auto
from accountdeck.core import DeckError
from accountdeck.link import protocol
from accountdeck.platform import idle
from accountdeck.providers.fake import ResetLedger
from accountdeck.usage import claude_usage

DAY = 24 * HOUR
STUDIO, BOOK, AIR = "a" * 32, "b" * 32, "c" * 32            # the Main Mac and two Linked Macs
NAMES = {STUDIO: "Mac Studio", BOOK: "MacBook Pro"}
# What fills in the words of each alert of the link (alerts.link_alert).
WORDS = {"me": "MacBook Pro", "main": "Mac Studio", "mac": "MacBook Pro", "other": "Mac Studio", "holder": "Mac Studio",
         "giver": "Mac Studio", "label": "Work", "old": "Work", "new": "Home", "uses": None, "names": ["Work", "Home"],
         "labels": ["Work"], "minutes": 30, "age": 2 * DAY, "days": 3, "leave": "threshold", "reachable": False,
         "why": None, "outcome": "retired", "email": "beta@example.test", "accepted": False}
# What another Mac did or holds, told on the Main Mac (SPEC §0A A18 point 4).
ABOUT_A_MAC = {"claimed", "added", "wrong_account", "removed_afar", "mac_quiet"}


class Link:
    """LinkService as the policy, the alerts and the limit resets see it."""

    def __init__(self, engine, role):
        self.role, self.store, self.asked, self.refs = role, engine.link.store, [], set()
        self.waiting = engine.link.waiting               # the real one: it reads the rows' marks (`flags.brought`)
        me, other = (STUDIO, BOOK) if role == "main" else (BOOK, STUDIO)
        self.store.set_meta(role=role, mac=me, main=STUDIO)
        self.store.add_peer(other, name=NAMES[other], role="linked" if role == "main" else "main",
                            x25519=b"x" * 32, ed25519=b"e" * 32, pv_min=1, pv_max=1)

    def swap_needed(self, provider, leave):
        self.asked.append((provider, leave))

    def deck_refs(self):
        return self.refs


class RoleTestCase(SyntheticTestCase):
    """One Mac whose terminals use Work and which also has a sign-in of Home."""

    def setUp(self):
        super().setUp()
        self.clock, self.ledger = [time.time()], ResetLedger()
        self.work, self.home = new_uuid(), new_uuid()
        self.sign_in_terminal(*self.login("Work", self.work))
        self.engine = self.make_engine(owners={"refresh-Work": self.work, "refresh-Home": self.home},
                                       clock=lambda: self.clock[0])
        self.terminal.ledger = self.ledger
        self.keys = {"Work": self.engine.store.find("claude_cli", self.work)["id"],
                     "Home": self.save_terminal(self.engine, *self.login("Home", self.home))}
        for label, key in self.keys.items():
            self.engine.store.update(key, label=label)

    def login(self, label, identity):
        credentials, owner = terminal_login(identity, f"{label}@example.test", now=self.clock[0], token=label)
        credentials["claudeAiOauth"]["expiresAt"] = int((self.clock[0] + 3 * DAY) * 1000)
        return credentials, owner

    def link(self, role):
        """Links this Mac. Undone before the engine stops."""
        link = Link(self.engine, role)
        patch = mock.patch.object(self.engine, "link", link)
        patch.start()
        self.addCleanup(patch.stop)
        return link

    def week(self, label, used, credits=False):
        """The newest reading of an account: so much of its week used, and whether its usage credits are turned on."""
        now = self.clock[0]
        self.engine.store.observe(self.keys[label], claude_usage({"five_hour": None, "seven_day": {
            "utilization": used, "resets_at": "2099-01-01T00:00:00+00:00"},
            "extra_usage": {"is_enabled": credits, "monthly_limit": 10000, "used_credits": 120}}, now=now), at=now)


class SwapTests(RoleTestCase):
    def test_auto_switch_never_goes_to_an_account_that_waits_for_the_owner(self):
        """SPEC §0A A18 point 1 a: an account that another Mac added is no target until the owner accepts it, on the
        Main Mac and on one that is on its own since (A21 point 3). Once accepted it is an account like any other."""
        self.week("Work", 96)
        self.week("Home", 10)                                     # the only account with room
        home = self.keys["Home"]

        def mark(accepted):
            flags = self.engine.store.account(home)["flags"]
            self.engine.store.update(home, flags={**flags, "brought": {"mac": BOOK, "name": "MacBook Pro",
                                                                       "at": self.clock[0], "accepted": accepted}})

        def decided():
            decision = cli_auto.decision(self.engine)
            return decision["target"], {row["label"]: row["skip"] for row in decision["next_up"]}["Home"]
        self.assertEqual(decided(), (home, None))                  # before anything marked it
        mark(None)
        self.assertEqual(decided(), (None, "not accepted yet"))    # on a Mac on its own: Stop Linking left it waiting
        self.link("main")
        self.assertEqual(decided(), (None, "not accepted yet"))
        mark(self.clock[0])                                        # accepted here
        self.assertEqual(decided(), (home, None))

    def test_a_linked_mac_asks_for_another_account_instead_of_switching_by_itself(self):
        self.week("Work", 96)
        self.week("Home", 10)
        self.assertEqual(cli_auto.decision(self.engine)["target"], self.keys["Home"])          # what it does unlinked
        link = self.link("linked")
        link.store.set_account("claude_cli", self.work, status="held", holder=BOOK, epoch=2)      # Work is borrowed
        cli_auto.tick(self.engine)
        self.assertEqual((link.asked, self.engine.runner.busy), ([("claude_cli", "threshold")], False))
        self.assertEqual({row["label"]: row["skip"] for row in cli_auto.state(self.engine)["next_up"]},
                         {"Work": "in use by your terminals", "Home": "Mac Studio picks the next account"})
        # Nor does this Mac say that every account is out: it can't know, and the link has words of its own.
        self.week("Work", 100)
        self.week("Home", 100)
        before = list(self.engine.notices)
        cli_auto.tick(self.engine)
        self.assertEqual((link.asked[-1], self.engine.store.alerts(), self.engine.notices),
                         (("claude_cli", "out"), [], before))
        # One that it was not lent it may leave by itself, but never for one that the Main Mac lent it.
        link.store.set_account("claude_cli", self.work, status="unmerged")
        link.store.set_account("claude_cli", self.home, status="held", holder=BOOK, epoch=3)
        self.week("Home", 10)
        self.assertEqual([row["skip"] for row in cli_auto.decision(self.engine)["next_up"] if row["label"] == "Home"],
                         ["from Mac Studio"])

    def test_the_main_mac_says_so_once_when_every_account_is_out(self):
        self.week("Work", 100)
        self.week("Home", 100)
        link = self.link("main")
        cli_auto.tick(self.engine)
        cli_auto.tick(self.engine)
        [alert] = self.engine.store.alerts()
        self.assertEqual((alert["title"], alert["level"]), ("Every Claude Code account is out", "critical"))
        # An account that a Linked Mac has may well have room: it is said to be there, and not that every one is out.
        link.store.set_account("claude_cli", self.home, status="lent", holder=BOOK, epoch=1)
        self.engine.store.update(self.keys["Home"], owner="moved")
        found = cli_auto.decision(self.engine)
        self.assertEqual(found["title"], "No Claude Code account can take over")
        self.assertTrue(found["reason"].startswith("1 is on another Mac."), found["reason"])
        self.assertIn("on MacBook Pro", [row["skip"] for row in found["next_up"]])

    def test_a_swap_is_asked_for_once_a_minute_and_at_once_when_it_can_work_again(self):
        need = cli_auto.SwapNeed()

        def looks(start, end, can):
            said = [(at, *need.look(at, "work", can=can)) for at in range(start, end, 5)]
            return [at for at, ask, _ in said if ask], [at for at, _, tell in said if tell]
        self.assertEqual(looks(0, 125, True), ([0, 60, 120], []))
        self.assertEqual(looks(125, 400, False), ([], [125]))            # blocked: said once ...
        self.assertEqual(looks(700, 900, False), ([], []))               # ... also when a job held auto-switch meanwhile
        self.assertEqual(looks(900, 965, True), ([900, 960], []))
        self.assertEqual(looks(3000, 3200, False), ([], [3120]))         # a new need: not in its first two minutes
        # Each swap it asks for is refused 45 s later: it goes on asking, and the owner hears of it once all the same.
        need = cli_auto.SwapNeed()
        said = [(at, *need.look(at, "work", can=at % 105 == 0, trying=0 < at % 105 < 50), need.keeping(at))
                for at in range(0, 400, 5)]
        self.assertEqual([[at for at, *answers in said if answers[which]] for which in range(3)],
                         [[0, 105, 210, 315], [155], list(range(155, 400, 5))])
        self.assertFalse(need.keeping(440))                              # the account was left, or has room again

    def test_a_blocked_swap_is_told_once_more_when_it_starts_to_cost_money(self):
        link, need, work = self.link("linked"), cli_auto.SwapNeed(), self.keys["Work"]
        link.store.set_account("claude_cli", self.work, status="held", holder=BOOK, epoch=2)          # Work is borrowed

        def swap_needed(provider, leave):                    # LinkService's, while the Main Mac can't be reached
            now, pays = self.clock[0], cli_auto.pays(self.engine, provider, leave)
            if need.look(now, work, can=False, pays=pays)[1]:
                self.engine.store.add_alert(alerts.link_alert("swap_blocked", now, label="Work", main="Mac Studio",
                                                              leave=leave, reachable=False, why=None, pays=pays))
        link.swap_needed = swap_needed

        def told(used, credits):
            """What the owner is told in the three minutes after this reading."""
            known = {alert["id"] for alert in self.engine.store.alerts()}
            self.week("Work", used, credits)
            for _ in range(9):
                self.clock[0] += 20
                cli_auto.tick(self.engine)
            return [(alert["title"], alert["level"]) for alert in self.engine.store.alerts() if alert["id"] not in known]
        blocked, money = ("Work is almost out", "critical"), ("Work now spends usage credits", "critical")
        self.assertEqual(told(96, True), [blocked])
        self.assertFalse(cli_auto.pays(self.engine, "claude_cli", "out"))        # on hold, say: no limit is used up
        self.assertEqual(told(100, False), [])                                   # it just stops: there is nothing to pay
        self.assertEqual(told(100, True), [money])
        self.assertFalse(cli_auto.pays(self.engine, "claude_cli", "login"))      # signed out, it can spend nothing
        self.assertEqual(told(100, False) + told(100, True), [])                 # at most twice ...
        self.clock[0] += HOUR
        self.assertEqual(told(96, True) + told(100, True), [blocked, money])     # ... until it was left or had room again
        self.clock[0] += HOUR
        self.assertEqual(told(100, True), [money])                               # and once if it costs money from the start

    def test_leave_is_there_only_when_no_account_of_this_mac_can_take_over(self):
        def leave(used, *others, history=None, **fields):
            result = decide([account("work", used, 40, active=True, **fields), *others], history=history)
            self.assertEqual(result["action"], "none")
            return result["leave"]
        away = account("home", 0, 10, apart=("Mac Studio picks the next account", "away"))
        self.assertEqual([leave(90, away), leave(96, away), leave(99, away), leave(100, away)],
                         [None, "threshold", "threshold", "out"])
        self.assertEqual(leave(10, away, login_ends_at=NOW + 60), "login")
        # It waits on purpose: for a refill within minutes, for the owner's own choice, for another reading.
        self.assertIsNone(leave(96, away, five_reset=300))
        self.assertIsNone(leave(96, away, history={"manual_for": "work", "manual_at": NOW - HOUR}))
        self.assertIsNone(leave(96, away, live_expired=True))
        self.assertIsNone(leave(96, account("home", 10, 10, age=HOUR)))


class LimitResetTests(RoleTestCase):
    def plan(self, key):
        return self.engine.resets.plan(key)

    def test_a_lent_account_and_a_desktop_row_of_the_main_macs_use_no_reset_here(self):
        work, store = self.keys["Work"], self.engine.store
        self.ledger.claude[self.work] = cedar(weekly_grant("a_weekly"))
        self.assertEqual(self.engine._refresh(work), "ok")
        plan = self.plan(work)
        self.assertEqual(plan["blockers"], [])
        link = self.link("main")
        link.store.set_account("claude_cli", self.work, status="lent", holder=BOOK, epoch=1)
        store.update(work, owner="moved")
        with self.assertRaises(DeckError) as caught:               # planned before it was lent, confirmed after
            self.engine.resets.use(work, plan["plan_id"], plan["default"])
        self.assertEqual(str(caught.exception), "Work is in use on MacBook Pro. Ask for it back to use a limit reset.")
        self.assertEqual(self.plan(work)["blockers"][0]["message"], str(caught.exception))
        self.assertEqual(self.ledger.uses, [])

    def test_a_linked_mac_leaves_the_resets_of_the_main_macs_accounts_to_it(self):
        org = new_uuid()
        self.fake_home(claude_identity=self.work, claude_org=org, now=self.clock[0])        # Claude Desktop, as Work
        self.engine.providers["claude"].identities[self.work] = {"org": org}
        desktop = self.engine.accounts.capture("claude", claude_running=False)
        link = self.link("linked")
        words = "Use this account's limit resets from Mac Studio."
        self.assertNotIn(words, [blocker["message"] for blocker in self.plan(desktop)["blockers"]])
        link.refs = {protocol.account_ref("claude", f"{self.work}|{org}")}
        self.assertEqual(self.plan(desktop)["blockers"][0], {"code": "read_only", "message": words})
        link.refs = {protocol.account_ref("claude_cli", self.work)}
        self.assertEqual(self.plan(self.keys["Work"])["blockers"][0]["message"], words)

    def test_only_the_main_mac_uses_a_reset_by_itself(self):
        self.ledger.claude[self.work] = cedar(weekly_grant("a_weekly"))
        self.engine._refresh(self.keys["Work"])
        self.week("Work", 99)
        self.week("Home", 99)
        self.engine.update_settings({"auto_reset": True})
        link = self.link("linked")
        reset_auto.tick(self.engine)
        self.assertFalse(self.engine.runner.busy)
        link.role = "main"                                          # the same accounts, decided by the Main Mac
        reset_auto.tick(self.engine)
        self.assertTrue(self.engine.runner.wait(10))
        self.assertEqual([grant for _, grant, _ in self.ledger.uses], ["a_weekly"])


def saved(key, left, **fields):
    """An enriched Claude Code account of the Main Mac with `left` % of its week."""
    window = {"kind": "weekly", "used": 100 - left, "left": left, "reset": NOW + DAY, "state": "out" if left <= 0 else "ok"}
    return {"id": key, "label": key, "provider": "claude_cli", "owner": "v2", "active": False, "excluded": False,
            "health": "ok", "switchable": True, "credential": {"state": "fresh"}, "login_ends_at": None,
            "windows": [window], **fields}


def pick(*rows, **asked):
    return cli_policy.lend_pick("claude_cli", rows, {"pinned_model": ""}, NOW, **asked)


def added(key, left, mac="mac_b00b00", **fields):
    """An account that the Mac `mac` brought and the owner hasn't accepted yet: not switchable for that alone, as the
    engine's state has it (SPEC §0A A18 point 1, A21 point 1)."""
    return saved(key, left, switchable=False, brought={"mac": mac, "at": NOW - HOUR, "accepted": False}, **fields)


class LendingTests(unittest.TestCase):
    def test_one_that_waits_for_the_owner_reads_as_no_lost_sign_in(self):
        """SPEC §0A A18 point 1 c: an account that waits is read, renewed and shown like any other, so `switchable` false
        for that alone says nothing of its sign-in. One whose sign-in is lost says so as before."""
        self.assertIsNone(cli_policy.lend_block(added("Lambda", 90), NOW))
        self.assertEqual([cli_policy.lend_block(row, NOW) for row in (
            added("Lambda", 90, health="needs_signin"), added("Lambda", 90, credential={"state": "reauth_required"}),
            added("Lambda", 90, provider="codex", credential={"state": "reauth_required"}),
            saved("Work", 90, switchable=False))], ["signin"] * 4)
        self.assertEqual(cli_policy.lend_block(added("Lambda", 90, login_ends_at=NOW + HOUR), NOW), "ending")

    def test_one_that_waits_for_the_owner_is_lent_only_to_the_mac_that_brought_it(self):
        """SPEC §0A A18 point 1 b: to the Mac its mark names now (A24 point 4: a later move may name another one). Every
        other Mac, and a caller that doesn't say which Mac asks, passes it over as an account that Mac has."""
        lam, some = added("Lambda", 90), saved("Some", 30)
        self.assertEqual(pick(lam, some, to="mac_b00b00"), ("Lambda", None))
        self.assertEqual([pick(lam, some, to="mac_a1a1a1"), pick(lam, some)], [("Some", None)] * 2)
        moved = added("Lambda", 90, mac="mac_a1a1a1")
        self.assertEqual([pick(moved, some, to="mac_a1a1a1"), pick(moved, some, to="mac_b00b00")],
                         [("Lambda", None), ("Some", None)])
        unknown = added("Lambda", 90, mac=None)                   # the link no longer knows that Mac (§0A A23)
        self.assertEqual(pick(unknown, some, to="mac_b00b00"), ("Some", None))
        accepted = saved("Lambda", 90, brought={"mac": "mac_b00b00", "at": NOW - HOUR, "accepted": True})
        self.assertEqual(pick(accepted, some, to="mac_a1a1a1"), ("Lambda", None))

    def test_a_mac_that_brought_none_of_the_accounts_that_wait_is_told_that_they_wait(self):
        """SPEC §7.2 with §0A A18 point 1 b: when every other account waits for the owner and the asking Mac brought none
        of them, the Main Mac says that they wait, not that no other account is saved. With an account beside them that
        it may lend, or that it can't lend for a reason of its own, the answer is the ordinary one."""
        lam, mu, work = added("Lambda", 90), added("Mu", 60), saved("Work", 40, active=True)

        def answer(*rows, **asked):
            key, why = pick(*rows, **asked)
            return key or cli_policy.LEND_WHY[why].format(main="Mac Studio")
        self.assertEqual([answer(lam, mu, work, to="mac_a1a1a1"), answer(lam, mu)],
                         ["The other accounts wait for you to accept them on Mac Studio."] * 2)
        self.assertEqual([answer(lam, work, to="mac_a1a1a1"),
                          answer(lam, saved("Some", 30), to="mac_a1a1a1", has={"Some"})],        # Some is that Mac's
                         ["The other account waits for you to accept it on Mac Studio."] * 2)
        self.assertEqual(answer(lam, mu, work, saved("Some", 30), to="mac_a1a1a1"), "Some")
        self.assertEqual(answer(lam, mu, saved("Out", 0), to="mac_a1a1a1"), "Every other account is in use or out of room.")
        self.assertEqual(answer(lam, mu, to="mac_b00b00"), "Lambda")               # the Mac that brought them
        self.assertEqual(answer(work), "No other account is saved.")

    def test_the_main_mac_lends_the_one_with_the_most_room_that_it_can_spare(self):
        spared = [saved("in use", 90, active=True), saved("lent", 90, owner="moved"),
                  saved("left out", 90, excluded=True), saved("on hold", 90, health="on_hold", switchable=False),
                  saved("ending", 90, login_ends_at=NOW + 12 * HOUR), saved("signed out", 90, health="needs_signin",
                                                                          switchable=False), saved("out", 0)]
        self.assertEqual(pick(*spared, saved("some", 30), saved("more", 60)), ("more", None))
        self.assertEqual(pick(*spared, saved("some", 30), saved("more", 60), has={"more"}), ("some", None))
        self.assertEqual(pick(*spared), (None, "full"))
        self.assertEqual(pick(spared[0], spared[4]), (None, "ending"))
        self.assertEqual(pick(spared[0]), (None, "none"))
        self.assertEqual(pick(*spared, saved("some", 30), busy=True), (None, "busy"))
        self.assertEqual(pick(saved("some", 30), no_answer=True), (None, "no_answer"))
        # One that the owner names may be left out or out of room, like a switch they choose.
        self.assertEqual([cli_policy.lend_block(row, NOW) for row in spared],
                         ["in_use", "away", None, "on_hold", "ending", "signin", None])


def in_use(left, active=False, spent=None, **fields):
    """An enriched Claude Code account with a 5-hour limit; `spent`: $ of usage credits this month, of $100."""
    state = "out" if left <= 0 else "ok"
    window = {"id": "five_hour", "kind": "session", "label": "5-hour", "primary": True, "used": 100 - left, "left": left,
              "state": state, "severity": state, "reset": NOW + HOUR, "reset_state": "scheduled", "refilled": None,
              "binding": True}
    credits = [] if spent is None else [{"label": "Usage credits", "enabled": True, "used": spent * 100, "limit": 10000}]
    return {"id": "work", "label": "Work", "provider": "claude_cli", "owner": "v2", "active": active, "excluded": False,
            "health": "ok", "credential": {"state": "fresh"}, "login_ends_at": NOW + 2 * DAY, "switchable": False,
            "email": None, "age_tier": "fresh", "last_good_at": NOW, "error": None, "windows": [window],
            "credits": credits, **fields}


class AlertTests(RoleTestCase):
    def test_the_main_mac_speaks_for_the_accounts_it_lent_and_a_linked_mac_for_none_of_them(self):
        link = self.link("main")
        link.store.set_account("claude_cli", self.work, status="lent", holder=BOOK, epoch=1)
        link.store.set_account("claude_cli", self.home, status="held", holder=STUDIO, epoch=1)
        self.assertEqual(alerts.link_parts(self.engine), ({self.keys["Work"]}, set()))
        link.role = "linked"                                   # as the Linked Mac has them: one borrowed, one its own
        link.store.set_meta(mac=BOOK)
        link.store.set_account("claude_cli", self.work, status="held")
        link.store.set_account("claude_cli", self.home, status="unmerged", holder=BOOK)
        self.assertEqual(alerts.link_parts(self.engine), (set(), {self.keys["Work"]}))

        def shown(left, active=False):
            return in_use(left, active, owner="moved", in_use_on="MacBook Pro", place_text="In use on MacBook Pro")

        def raised(active=False, **parts):
            engine, before, after = alerts.AlertEngine(started=NOW - HOUR), shown(20, active), shown(10, active)
            _, latches = engine.evaluate(None, {"accounts": [before]}, {}, NOW)
            found, _ = engine.evaluate({"accounts": [before]}, {"accounts": [after]}, latches, NOW + 60, **parts)
            return [(alert["title"], alert["message"]) for alert in found]
        self.assertEqual(raised(lent={"work"}), [("Work’s 5-hour limit is running low",
                                                  "In use on MacBook Pro. 10% left. It resets in 59m.")])
        self.assertEqual((len(raised(active=True)), raised(active=True, elsewhere={"work"})), (1, []))
        # The end of its sign-in is the one that Mac reports, so a renewal is still asked for in time.
        self.assertEqual(alerts.signin_due([shown(50)], NOW), [])
        self.assertEqual([(due["id"], due["state"]) for due in alerts.signin_due([shown(50)], NOW, {"work"})],
                         [("work", "soon")])

    def raised(self, *steps, latches=None, started=NOW - DAY):
        """What each step raises while the quiet hours are 10 PM to 8 AM (NOW is 8 AM), and the latches after the last.
        A step: when, % left of the account the terminals use, $ of credits it has spent, whether no other can take over."""
        engine, latches, found = alerts.AlertEngine(started=started), latches or {}, []
        for at, left, spent, stranded in steps:
            state = {"accounts": [in_use(left, True, spent)], "settings": {"quiet_hours": [22, 8]}}
            new, latches = engine.evaluate(None, state, latches, at, tz=dt.timezone.utc, stranded=stranded)
            found.append(new)
        return found, latches

    def test_in_quiet_hours_money_is_told_at_once_and_an_account_that_is_out_in_the_morning(self):
        night, before = NOW - 5 * HOUR, (NOW - 6 * HOUR, 50, 49, False)

        def told(*steps, **start):
            found, _ = self.raised(*steps, **start)
            return [[(alert["window"], alert["level"]) for alert in new] for new in found]
        self.assertEqual(told(before, (night, 50, 50, False)), [[], [("credits", "critical")]])
        self.assertEqual(told(before, (night, 50, 49.9, False)), [[], [("credits", "warning")]])     # under half its limit
        self.assertEqual(told(before, (night, 0, 49, True), (NOW, 0, 49, True)), [[], [("credits_only", "critical")], []])
        # One that is out waits for the morning, also when AccountDeck restarts just then, and is told if it still is.
        _, latches = self.raised(before, (night, 0, 49, False))
        self.assertEqual(told((NOW, 0, 49, False), (NOW + 60, 0, 49, False), latches=latches, started=NOW - 60),
                         [[], [("five_hour", "warning")]])
        found, latches = self.raised(before, (night, 0, 49, False), (NOW - HOUR, 90, 49, False), (NOW, 90, 49, False))
        self.assertEqual((found, latches["limit"]), ([[]] * 4, {}))

    def test_a_copied_mac_says_so_once_and_not_in_the_quiet_hours(self):
        copy = {"connection": {"state": "copied"},
                "notice": [{"kind": "copied", "args": {"mac": "Mac Studio", "signed_in": []}}]}
        unlinked = {"connection": {"state": "off"}, "notice": []}

        def told(started, *steps, latches=None):
            engine, found = alerts.AlertEngine(started=started), []
            for at, link in steps:
                new, latches = engine.evaluate(None, {"link": link, "settings": {"quiet_hours": [22, 8]}}, latches, at,
                                               tz=dt.timezone.utc)
                found.append([alert["window"] for alert in new])
            return found, latches
        # Not at the start itself: Claude Code and Codex are being signed out then.
        self.assertEqual(told(NOW, (NOW, copy), (NOW + 120, copy), (NOW + 180, copy))[0], [[], ["copied"], []])
        night = NOW - 5 * HOUR
        found, latches = told(night, (night, copy), (night + HOUR, copy), (NOW, copy), (NOW + 60, copy))
        self.assertEqual(found, [[], [], ["copied"], []])
        # Nor after a restart, whose first states may not know it yet; a copy made after this one was settled is news.
        found, latches = told(NOW + HOUR, (NOW + HOUR, unlinked), (NOW + 2 * HOUR, copy), (NOW + 3 * HOUR, unlinked),
                              latches=latches)
        self.assertEqual((found, latches["copied"]), ([[], [], []], {}))
        self.assertEqual(told(night, (night, copy), (NOW, unlinked))[0], [[], []])          # settled during the night

    def test_what_another_mac_did_is_told_when_the_quiet_hours_end_also_after_a_restart(self):
        """SPEC §0A A18 point 4 a: in the Main Mac's quiet hours (10 PM to 8 AM; NOW is 8 AM) what another Mac did waits
        for their end, never dropped. An account it brought and what it claims come from the state, once each; what the
        link service tells (`tell`) is kept with the latches, so a restart in the night loses none of it."""
        night = NOW - 5 * HOUR
        beta = in_use(50, id="beta", label="Beta", email="beta@example.test",
                      brought={"mac": "mac_b00b00", "at": night, "accepted": False})
        gamma = {**beta, "id": "gamma", "label": "Gamma", "email": "gamma@example.test",
                 "brought": {"mac": "MacBook Pro", "at": NOW, "accepted": True}}
        link = {"role": "main", "this_mac": {"ref": "mac_57d10a", "name": "Mac Studio"},
                "macs": [{"ref": "mac_57d10a", "name": "Mac Studio", "this": True, "heard_at": None},
                         {"ref": "mac_b00b00", "name": "MacBook Pro", "this": False, "heard_at": night - 600}],
                "notice": [{"kind": "claimed", "level": "warn", "provider": None, "account": None,
                            "args": {"mac": "MacBook Pro", "labels": ["Work"]}}]}

        def told(engine, *steps, latches=None):
            found = []
            for at, accounts in steps:
                state = {"accounts": accounts, "link": link, "settings": {"quiet_hours": [22, 8]}}
                new, latches = engine.evaluate(None, state, latches, at, tz=dt.timezone.utc)
                found.append(sorted(alert["title"] for alert in new))
            return found, latches
        engine = alerts.AlertEngine(started=night - HOUR)
        _, latches = told(engine, (night - HOUR, []), (night - HOUR + 300, []))
        with self.assertRaises(ValueError):                      # the alert engine finds this one in the state itself
            engine.tell("claimed", night, mac="MacBook Pro", labels=["Work"])
        engine.tell("removed_afar", night, provider="codex", mac="MacBook Pro", label="Spare")
        engine.tell("mac_quiet", night - DAY, mac="MacBook Pro", days=3, names=["Work"])    # heard again since
        found, latches = told(engine, (night, [beta]), latches=latches)
        self.assertEqual(found, [[]])
        engine = alerts.AlertEngine(started=night + 60)                                # a restart at 3 AM
        found, latches = told(engine, (night + 60, [beta]), (night + 300, [beta]), (NOW, [beta]), (NOW + 60, [beta]),
                              latches=latches)
        self.assertEqual(found, [[], [], ["MacBook Pro added beta@example.test", "MacBook Pro removed Spare",
                                          "MacBook Pro says it has Work"], []])
        # In the day at once, once for each account, also for one that was accepted as it came; a new claim is news,
        # and so is one made again after it ended. After a restart not before the quiet period is over.
        link["notice"][0]["args"]["labels"] = ["Work", "Home"]
        found, latches = told(engine, (NOW + 120, [beta, gamma]), (NOW + 180, [beta, gamma]), latches=latches)
        self.assertEqual(found, [["MacBook Pro added gamma@example.test", "MacBook Pro says it has Work and Home"], []])
        claim, link["notice"] = link["notice"], []
        found, latches = told(engine, (NOW + 240, [beta, gamma]), latches=latches)
        link["notice"], delta = claim, {**beta, "id": "delta", "email": "delta@example.test"}
        found, latches = told(alerts.AlertEngine(started=NOW + 300), (NOW + 300, [beta, gamma, delta]),
                              (NOW + 480, [beta, gamma, delta]), latches=latches)
        self.assertEqual(found, [[], ["MacBook Pro added delta@example.test", "MacBook Pro says it has Work and Home"]])
        # Not on a Linked Mac, where the deck's accounts are the Main Mac's business; and nothing for a Mac not linked.
        link["role"] = "linked"
        self.assertEqual(told(alerts.AlertEngine(started=NOW - DAY), (NOW, [beta]), (NOW + 60, [beta]))[0], [[], []])
        self.assertEqual(set(latches["told"]), set())

    def test_an_added_account_is_named_by_the_providers_email_and_never_by_its_label(self):
        """SPEC §0A A21 point 2: the e-mail of an account another Mac added is only what the provider said, and until it
        has said it the alert says "{mac} added an account", as the item and the history line do. The label may be the
        other Mac's word, so it is never shown. A Mac the link no longer knows is "Another Mac" (§8.6)."""
        link = {"role": "main", "this_mac": {"ref": "mac_57d10a", "name": "Mac Studio"},
                "macs": [{"ref": "mac_57d10a", "name": "Mac Studio", "this": True, "heard_at": None},
                         {"ref": "mac_b00b00", "name": "MacBook Pro", "this": False, "heard_at": NOW - 600}]}
        lam = in_use(50, id="lambda", label="Pay me back", email=None,
                     brought={"mac": "mac_b00b00", "at": NOW, "accepted": False})
        accounts = [lam, {**lam, "id": "mu", "email": "mu@example.test"},
                    {**lam, "id": "nu", "brought": {"mac": "mac_901e00", "at": NOW, "accepted": False}}]
        engine, latches, new = alerts.AlertEngine(started=NOW - DAY), None, []
        for at in (NOW, NOW + 180):
            found, latches = engine.evaluate(None, {"accounts": accounts, "link": link, "settings": {}}, latches, at,
                                             tz=dt.timezone.utc)
            new += found
        self.assertEqual(sorted((alert["account"], alert["title"], alert["message"]) for alert in new), [
            ("lambda", "MacBook Pro added an account", "Mac Studio doesn’t use this Claude Code account until you accept "
             "it. If you don’t know this account, remove MacBook Pro in Settings › Macs."),
            ("mu", "MacBook Pro added mu@example.test", "Mac Studio doesn’t use this Claude Code account until you accept "
             "it. If you don’t know this account, remove MacBook Pro in Settings › Macs."),
            ("nu", "Another Mac added an account", "Mac Studio doesn’t use this Claude Code account until you accept it. "
             "If you don’t know this account, remove it.")])

    def test_delivered_says_that_the_main_mac_uses_it_once_it_is_accepted_there(self):
        """SPEC §6.5 (§0A A18 point 1 f, A23 point 4): for an account the Main Mac had no row of, while its `accept_new` is
        on, `delivered` says besides what the Add sheet says, character for character (`signin.addedWaits`)."""
        said = {"label": "Work", "main": "Mac Studio", "provider": "codex"}
        plain, waits = (alerts.link_alert("delivered", NOW, **said, **extra) for extra in ({"waits": False}, {"waits": True}))
        sheet = re.search(r"addedWaits: '([^']*)'", (Path(alerts.__file__).parent / "web/js/copy.js").read_text()).group(1)
        self.assertEqual([(alert["level"], alert["title"], alert["message"]) for alert in (plain, waits)], [
            ("good", "Work’s sign-in reached Mac Studio", "It is kept there now."),
            ("good", "Work’s sign-in reached Mac Studio", "It is kept there now. " + sheet.format(main="Mac Studio"))])
        self.assertEqual(waits["message"], "It is kept there now. Mac Studio uses it once you accept it there.")
        self.assertEqual(alerts.link_alert("delivered", NOW, **said)["message"], "It is kept there now.")

    def test_each_alert_of_the_link_has_its_level_and_only_five_alerts_pass_quiet_hours(self):
        words = WORDS
        link = {window: alerts.link_alert(window, NOW, **words) for window in alerts.LINK}
        self.assertEqual({window: alert["level"] for window, alert in link.items()}, {
            "moved_here": "info", "took_one": "info", "went_back": "good", "swapped": "info", "swap_blocked": "critical",
            "link_down": "warning", "mac_quiet": "warning", "delivered": "good", "version_gap": "warning",
            "unusable": "warning", "ghost": "info", "restored": "warning", "claimed": "warning",
            "wrong_account": "warning", "by_hand": "info", "put_away": "info", "copied": "warning", "added": "warning",
            "removed_afar": "warning"})
        self.assertEqual((link["added"]["title"], link["added"]["message"]), (
            "MacBook Pro added beta@example.test", "Mac Studio doesn’t use this Claude Code account until you accept it. "
            "If you don’t know this account, remove MacBook Pro in Settings › Macs."))
        self.assertEqual(alerts.link_alert("added", NOW, **{**words, "accepted": True}, provider="codex")["message"],
                         "Mac Studio uses it like any other Codex account. If you don’t know this account, remove "
                         "MacBook Pro in Settings › Macs.")
        self.assertEqual((link["removed_afar"]["title"], link["removed_afar"]["message"]), (
            "MacBook Pro removed Work", "The Claude Code account is gone from AccountDeck, with its sign-in. If that wasn’t "
            "you, remove MacBook Pro in Settings › Macs."))
        self.assertEqual((link["swap_blocked"]["title"], link["swap_blocked"]["message"]), (
            "Work is almost out", "Mac Studio can’t be reached, so Claude Code here keeps using Work until 1% is left."))
        self.assertEqual(alerts.link_alert("swap_blocked", NOW, **{**words, "leave": "out", "pays": True})["message"],
                         "Mac Studio can’t be reached, so Claude Code here spends real money. To stop it, turn Work’s usage "
                         "credits off on claude.ai under Settings › Usage.")
        self.assertEqual((link["claimed"]["title"], link["claimed"]["message"]), (
            "MacBook Pro says it has Work", "Mac Studio put its own sign-in for it away. If that’s wrong, remove "
            "MacBook Pro in Settings › Macs."))
        self.assertEqual((link["copied"]["title"], link["copied"]["message"]), (
            "This AccountDeck was copied from MacBook Pro", "The sign-ins from MacBook Pro are off here, and Claude Code and "
            "Codex are signed out. Open AccountDeck to choose what to do."))
        nameless = alerts.link_alert("copied", NOW, mac=None, signed_in=["codex"])
        self.assertEqual((nameless["title"], nameless["message"]), (
            "This AccountDeck was copied from another Mac", "The sign-ins from that Mac are off here, and Claude Code is "
            "signed out. Codex is still signed in with a sign-in that came along. Open AccountDeck to choose what to do."))
        unknown = [alerts.link_alert(window, NOW, **{**words, "holder": None, "other": None})
                   for window in ("ghost", "restored")]
        self.assertNotIn("None", " ".join(alert["message"] for alert in (*link.values(), *unknown)))
        out = decide([account("work", 100, 40, active=True), account("home", 100, 40)])
        [_, [on_credits, spending]], _ = self.raised((NOW - HOUR, 50, 49, False), (NOW, 0, 50, True))
        raised = {**link, "all_out": alerts.all_out(out, NOW), "on_credits": on_credits, "spending": spending,
                  "switched": alerts.switch_result("Work", "codex", "verified", NOW),
                  "switch_failed": alerts.switch_result("Work", "codex", "failed", NOW, before="Home"),
                  **{kind: {"kind": kind, "level": level, "title": kind, "message": "", "at": NOW}
                     for kind, level in alerts.LEVELS.items()}}

        def passes(alert):
            at_night = notify.Notifier("desktop", started=NOW - HOUR,
                                       localtime=lambda _: types.SimpleNamespace(tm_hour=23))
            return at_night.poll([{"id": "al_1", **alert}], {"quiet_hours": [22, 8]}, NOW) is not None
        self.assertEqual({name for name, alert in raised.items() if passes(alert)},
                         {"all_out", "switch_failed", "swap_blocked", "on_credits", "spending"})


class NotificationTests(unittest.TestCase):
    SKEW = 3600.0                                  # the MacBook's clock is an hour ahead

    def shown(self, at, asleep=(), own=(), hour=12, alert=None):
        """What is shown and where, in order, as (the Mac, the alerts' ids): `al_1` (or `alert`), which the Main Mac
        raises after 200 s, and `own`, which the MacBook raises. `at(t)`: the Mac the owner uses at second `t`; the
        MacBook is not heard and hears nothing while `t` is in `asleep`. Both Macs have quiet hours, and it is `hour`."""
        studio, book = notify.Router(NOW), notify.Router(NOW + self.SKEW)
        screens = {mac: notify.Notifier("desktop", started=started, localtime=lambda _: types.SimpleNamespace(tm_hour=hour))
                   for mac, started in ((STUDIO, NOW), (BOOK, NOW + self.SKEW))}
        alert = alert or {"id": "al_1", "kind": "credential_expired", "level": "warning", "title": "Work is signed out",
                          "message": "", "at": NOW + 200}
        still, heard, deck, shown = {STUDIO: 900.0, BOOK: 900.0}, {}, (None, None), []
        for second in range(0, 900, 5):
            now, awake = NOW + second, second not in asleep
            still = {mac: 0.0 if at(second) == mac else idle_s + 5 for mac, idle_s in still.items()}
            if awake and second % 60 == 0:
                said, heard = still[BOOK], {BOOK: now}
            in_use = notify.mac_in_use(STUDIO, still[STUDIO], [(BOOK, said, heard[BOOK])], now)
            raised = [alert] if now >= alert["at"] else []
            aimed = studio.aim(raised, STUDIO, in_use, heard, now, names=NAMES)
            if awake and second % 30 == 0:
                deck = ({"at": now, "in_use": in_use, "alerts": [{**a, "for": aimed[a["id"]]} for a in raised]},
                        now + self.SKEW)
            mine = [a for a in own if now + self.SKEW >= a["at"]]
            given = {STUDIO: studio.main(raised, STUDIO, in_use, heard, now, names=NAMES),
                     BOOK: book.linked(mine, *deck, BOOK, now + self.SKEW, offline=False) if awake else []}
            shown += [(mac, *found.ids) for mac, clock in ((STUDIO, now), (BOOK, now + self.SKEW))
                      if (found := screens[mac].poll(given[mac], {"quiet_hours": [22, 8]}, clock))]
        return shown

    def shown_on(self, at, asleep=(), alert=None):
        """The Macs that show the Main Mac's alert, in order."""
        return [mac for mac, _ in self.shown(at, asleep, alert=alert)]

    def test_an_alert_is_shown_on_the_mac_in_use_and_on_no_other(self):
        self.assertEqual(self.shown_on(lambda t: STUDIO), [STUDIO])
        self.assertEqual(self.shown_on(lambda t: BOOK), [BOOK])
        # The owner walks over just as it is raised, either way.
        self.assertEqual(self.shown_on(lambda t: BOOK if t < 205 else STUDIO), [BOOK])
        self.assertEqual(self.shown_on(lambda t: STUDIO if t < 205 else BOOK), [STUDIO])
        # The MacBook was closed before it could show it, and after it had; opened again, it says nothing twice.
        self.assertEqual(self.shown_on(lambda t: BOOK, range(150, 400)), [STUDIO])
        self.assertEqual(self.shown_on(lambda t: BOOK, range(330, 600)), [BOOK])

    def test_what_is_critical_on_a_linked_mac_is_always_shown_there(self):
        """SPEC §0A A14: no other Mac knows of it."""
        def swap_blocked(after, **more):
            return alerts.link_alert("swap_blocked", NOW + self.SKEW + after, label="Work", main="Mac Studio", leave="out",
                                     reachable=True, why="Every other account is in use or out of room.", **more)
        failed = alerts.switch_result("Home", "claude_cli", "failed", NOW + self.SKEW + 400, before="Work")
        cancelled = {**failed, "level": "warning", "title": "Codex switch to Home cancelled", "at": failed["at"] + 200}
        own = [{"id": f"al_{n}", **alert} for n, alert in enumerate(
            (swap_blocked(300), failed, swap_blocked(500, pays=True), cancelled), 1)]
        critical = [(BOOK, "al_1"), (BOOK, "al_2"), (BOOK, "al_3")]
        self.assertEqual(self.shown(lambda t: STUDIO, own=own), [(STUDIO, "al_1"), *critical])
        self.assertEqual(self.shown(lambda t: BOOK, own=own), [(BOOK, "lk_al_1"), *critical, (BOOK, "al_4")])
        # In the quiet hours these and nothing else.
        self.assertEqual([self.shown(lambda t: mac, own=own, hour=2) for mac in (STUDIO, BOOK)], [critical] * 2)

    def test_a_linked_mac_shows_its_other_alerts_only_while_it_is_the_one_in_use_or_alone(self):
        own = [{"id": "al_1", "kind": "link", "level": "info", "title": "MacBook Pro uses Work now", "at": NOW}]
        theirs = {"id": "al_1", "kind": "service", "title": "AccountDeck restarted itself", "for": STUDIO,
                  "at": NOW - 10}

        def given(in_use, offline=False, **alert):
            deck = {"at": NOW - 5, "in_use": in_use, "alerts": [{**theirs, **alert}]}
            return [a["id"] for a in notify.Router(NOW - DAY).linked(own, deck, NOW, BOOK, NOW, offline=offline)]
        self.assertEqual([given(STUDIO), given(BOOK), given(STUDIO, offline=True)], [[], ["al_1"], ["al_1"]])
        self.assertEqual(given(STUDIO, **{"for": BOOK}), ["lk_al_1"])
        # What both Macs raise is said once, but a switch on one Mac is not the same switch on the other.
        same = {"for": BOOK, "kind": "link", "title": own[0]["title"]}
        self.assertEqual(given(BOOK, **same), ["al_1"])
        own[0]["level"] = "critical"
        self.assertEqual(given(STUDIO, **same), ["al_1"])
        own[0].update(kind="switch_result", title="Couldn’t switch Claude Code to Work")
        self.assertEqual(given(BOOK, **{"for": BOOK, "kind": "switch_result", "title": own[0]["title"]}),
                         ["al_1", "lk_al_1"])

    def test_a_notification_says_which_mac_it_is_about(self):
        switched = {"id": "al_1", **alerts.switch_result("Work", "claude_cli", "verified", NOW)}
        signed_out = {**switched, "kind": "credential_expired", "message": "Terminals skip it until you sign in again."}
        lent = {**switched, "kind": "limit_reached", "window": "five_hour",
                "message": "In use on MacBook Pro. Back at 9 AM."}
        self.assertEqual([alerts.of_mac(alert, "Mac Studio", NAMES.values())["message"]
                          for alert in (switched, signed_out, lent)],
                         ["On Mac Studio. It is signed in as Work.", signed_out["message"], lent["message"]])
        # One of the Main Mac's does not take the place of this Mac's own.
        shown = [notify.Notifier("desktop", started=NOW - HOUR).poll([{**switched, "id": key}], {}, NOW).key
                 for key in ("al_1", "lk_al_1")]
        self.assertEqual(shown, ["switch_result||claude_cli", "switch_result||claude_cli|lk"])

    def test_a_notification_leads_with_what_is_critical_and_shows_no_email_address(self):
        found = notify.Notifier("desktop", started=NOW - HOUR).poll([
            {"id": "al_2", "kind": "link", "level": "info", "title": "Newer", "message": "", "at": NOW - 5},
            {"id": "al_1", "kind": "switch_result", "level": "critical", "at": NOW - 9,
             "title": "Couldn’t switch Codex to jo.smith@example.test",
             "message": "ann+2@mail.example.test is still in use."}], {}, NOW)
        self.assertEqual((found.title, found.message, found.ids), (
            "Couldn’t switch Codex to jo.smith", "ann+2 is still in use. (+1 more)", ("al_1", "al_2")))

    def test_what_another_mac_did_comes_with_alerts_turned_off_from_afar(self):
        """SPEC §0A A18 point 4 a: `alerts_enabled` is shared, so a Linked Mac in the wrong hands can turn it off. What
        another Mac did comes all the same on the Main Mac; only its own switch for notifications stops it. The Mac in use
        shows its copy by the ordinary rule: not with alerts off, and not in its own quiet hours."""
        link = {window: {"id": window, **alerts.link_alert(window, NOW - 5, **WORDS)} for window in alerts.LINK}

        def shown(**settings):
            found = notify.Notifier("desktop", started=NOW - HOUR).poll(list(link.values()), settings, NOW)
            return set(found.ids) if found else set()
        self.assertEqual([shown(alerts_enabled=False), shown()], [ABOUT_A_MAC, set(link)])
        self.assertEqual([shown(notifications=False), shown(alerts_enabled=False, notifications=False)], [set(), set()])
        copies = [{**alert, "id": notify.THEIRS + window} for window, alert in link.items()]
        self.assertIsNone(notify.Notifier("desktop", started=NOW - HOUR).poll(copies, {"alerts_enabled": False}, NOW))
        night = notify.Notifier("desktop", started=NOW - HOUR,
                                localtime=lambda t: types.SimpleNamespace(tm_hour=23 if t < NOW + 30 else 8))
        found = [night.poll(copies, {"quiet_hours": [22, 8]}, at) for at in (NOW, NOW + 60)]
        self.assertEqual([delivery and delivery.ids for delivery in found], [("lk_swap_blocked",), None])

    def test_what_another_mac_did_is_held_through_the_quiet_hours_and_a_sleep(self):
        """SPEC §0A A18 point 4 a: one that is stored in the quiet hours (raised just before they began, it waited for
        the gap between two notifications) is shown when they end, after the Mac woke up. A warning is dropped."""
        late = NOW - 10 * HOUR                                                      # 10 PM
        given = [{"id": "al_1", **alerts.link_alert("wrong_account", late, mac="MacBook Pro", label="Work")},
                 {"id": "al_2", **alerts.link_alert("version_gap", late, **WORDS)}]
        notifier, found = notify.Notifier("desktop", started=NOW - DAY, localtime=time.gmtime), []    # NOW is 8 AM UTC
        for second in [*range(0, 3 * 3600, 60), *range(11 * 3600, 11 * 3600 + 600, 5)]:     # asleep from 1 AM to 9 AM
            if second == 11 * 3600:
                notifier.resumed(late + second)
            if delivery := notifier.poll(given, {"quiet_hours": [22, 8]}, late + second):
                found.append((second - 11 * 3600, *delivery.ids))
        self.assertEqual(found, [(120, "al_1")])
        # In the day too: one that waited for the gap after another notification when the Mac went to sleep. Once
        # shown, the next sleep doesn't make it news again.
        notifier, day = notify.Notifier("desktop", started=NOW - DAY), [{**given[1], "at": NOW}, {**given[0], "at": NOW + 5}]
        found = [notifier.poll(day[:1], {}, NOW), notifier.poll(day, {}, NOW + 5), notifier.resumed(NOW + HOUR),
                 notifier.poll(day, {}, NOW + HOUR), notifier.poll(day, {}, NOW + HOUR + 120),
                 notifier.resumed(NOW + 2 * HOUR), notifier.poll(day, {}, NOW + 2 * HOUR + 120)]
        self.assertEqual([delivery and delivery.ids for delivery in found],
                         [("al_2",), None, None, None, ("al_1",), None, None])

    def test_the_mac_an_alert_is_about_does_not_show_it_and_the_main_mac_always_does(self):
        """SPEC §0A A18 point 4 a: what another Mac did is shown on the Main Mac whichever Mac is in use, and besides on
        the Mac in use unless it is the Mac the alert is about. Its name begins the title: "MacBook Pro 2" is not
        "MacBook Pro"."""
        removed = {"id": "al_1", **alerts.link_alert("removed_afar", NOW + 200, provider="codex", mac="MacBook Pro",
                                                     label="Work")}
        self.assertEqual([self.shown(lambda t: mac, alert=removed) for mac in (STUDIO, BOOK)],
                         [[(STUDIO, "al_1")], [(STUDIO, "al_1")]])
        names, heard = {**NAMES, AIR: "MacBook Pro 2"}, {BOOK: NOW, AIR: NOW}
        restarted = {"id": "al_1", "kind": "service", "level": "warning", "title": "AccountDeck restarted itself",
                     "message": "", "at": NOW - 5}

        def given(in_use, about=None):
            """The Mac the deck aims the alert at, and what the Main Mac's own notifier is given."""
            alert = {"id": "al_1", **alerts.link_alert("added", NOW - 5, **{**WORDS, "mac": names[about]})} \
                if about else restarted
            router = notify.Router(NOW - DAY)
            aimed = router.aim([alert], STUDIO, in_use, heard, NOW, names=names)["al_1"]
            return aimed, [a["id"] for a in router.main([alert], STUDIO, in_use, heard, NOW, names=names)]
        self.assertEqual([given(AIR, BOOK), given(BOOK, AIR), given(STUDIO, BOOK)],
                         [(AIR, ["al_1"]), (BOOK, ["al_1"]), (STUDIO, ["al_1"])])
        self.assertEqual([given(AIR, AIR), given(BOOK, BOOK)], [(STUDIO, ["al_1"])] * 2)
        self.assertEqual([given(AIR), given(STUDIO)], [(AIR, []), (STUDIO, ["al_1"])])

    def test_a_snooze_from_afar_is_refused_by_one_name_and_one_at_the_main_mac_works(self):
        """SPEC §0A A18 point 4 b and c. P4 refuses `dismiss-alert` and `snooze-alert` from afar ("Do this on {main}.")
        for an alert that `alerts.about_another_mac` names: these five of the kind `link`. One put away at the Main Mac
        itself is not shown, also when the quiet hours held it back."""
        link = {window: alerts.link_alert(window, NOW - 9 * HOUR, **WORDS) for window in alerts.LINK}      # 11 PM
        self.assertEqual({window for window, alert in link.items() if alerts.about_another_mac(alert)}, ABOUT_A_MAC)
        self.assertFalse(alerts.about_another_mac({**link["claimed"], "kind": "credential_expired"}))
        claimed = {"id": "al_1", **link["claimed"]}

        def shown(**put_away):
            notifier, found = notify.Notifier("desktop", started=NOW - DAY, localtime=time.gmtime), []
            for second in range(0, 9 * 3600 + 60, 60):                              # 11 PM to 8 AM
                alert = {**claimed, **(put_away if second >= HOUR else {})}         # put away at midnight, or not
                if delivery := notifier.poll([alert], {"quiet_hours": [22, 8]}, claimed["at"] + second):
                    found.append(delivery.ids)
            return found
        self.assertEqual([shown(), shown(snoozed_until=NOW + HOUR), shown(dismissed=True)], [[("al_1",)], [], []])


class ThisMacTests(unittest.TestCase):
    def test_what_this_mac_does_not_say_is_none(self):
        self.assertEqual((idle.seconds_since_input(), idle.mac_kind()), (None, None))      # nothing is read in safe mode
        self.addCleanup(idle._kind.cache_clear)
        with mock.patch.object(idle, "safe_mode", return_value=False):
            for said, kind in (("Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t83%", "laptop"),
                               ("Now drawing from 'AC Power'\n", "desktop"), ("", None)):
                idle._kind.cache_clear()
                with mock.patch.object(idle.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=said)):
                    self.assertEqual(idle.mac_kind(), kind)
            for answer, seconds in ((12.5, 12.5), (float("inf"), None), (-1.0, None)):
                with mock.patch.object(idle, "_since_last_event", return_value=lambda *_: answer):
                    self.assertEqual(idle.seconds_since_input(), seconds)


if __name__ == "__main__":
    unittest.main()
