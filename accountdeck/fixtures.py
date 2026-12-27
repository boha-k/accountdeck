"""Example /api/state payloads and SwitchPlans (PLAN §3.3-3.4): every scenario the dashboard renders,
built from a few raw readings through the same rules (`accountdeck.rules`) the engine and the validator
apply, so the fixtures, the validator and the browser model cannot drift apart. The demo seeds its
synthetic accounts from these scenarios; the dashboard's tests render the written fixtures.

    python -m accountdeck.fixtures typical            # print one /api/state payload
    python -m accountdeck.fixtures --plan busy        # print one SwitchPlan
    python -m accountdeck.fixtures --write-fixtures   # regenerate tests/fixtures/state-*.json, plan-*.json
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys

from . import needs, resets, rules, updates
from .alerts import link_alert, provider_of, signin_due
from .cli_policy import LEND_WHY, evaluate, lend_block, lend_pick
from .contract import (ACCOUNT_PROVIDERS, PROVIDERS, UNSAVED_IDS, platform_block, terminal_pool, validate_plan,
                       validate_state)
from .link import pairing, words
from .link.deck import account_fields
from .link.protocol import FORGET_AFTER, LINK_PROVIDERS, POLL_MS, POLL_MS_LINKED, UNKNOWN_AFTER, short_ref
from .link.service import account_defaults, standalone_state
from .rules import PRIMARY_KINDS, REFILL_KEEP, clock_text
from .runway import forecast
from .usage import claude_reset_block, reset_credits as codex_reset_rows

BASE_NOW = 1790000000.0
FIXTURE_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
_UTC = dt.timezone.utc

SCENARIOS = {
    "terminal": "Terminal accounts, automatic order, enrollment and Undo",
    "typical": "Mixed: out / watch / plenty / refilled / not-started, one busy session, recommendation",
    "resets-soon": "Four windows inside the 15 min / 1 h / 6 h / 24 h buckets; hero at 12m 30s; Back-in and Use-it chips",
    "refilled": "A confirmed refill 4 min old; hero kind refilled",
    "not-started": "Every 5-hour window not started; weekly windows live",
    "codex": "Codex only, near the switch point with two ready accounts and one waiting for sign-in",
    "codex-blocked": "Codex blocked and ordinaryUsageAllowed=false, reset credits, every Codex account exhausted",
    "needs-signin": "One account reauth_required, one expired (last known 3 h), one web_only",
    "blocked-cloudflare": "error.code=blocked on two inactive accounts, state unchanged, last-known readings",
    "stale": "Readings 42 min / 3 h old, age_tier aging/stale, best state unknown",
    "fable-binding": "Fable 5.1 weekly binding at 92 % used with the account-wide weekly at 40 %",
    "resetting": "A reset passed 2 min ago (percent hidden) and expected_refill on a stale account",
    "rate-limited": "paused_until set, checks paused copy",
    "outage": "Claude outage with incident text, recommendation kept, verification unconfirmed in report",
    "switching": "pending in waiting_idle with waiting_on",
    "stopping": "pending in stopping, not cancellable",
    "report": "report with verified unconfirmed and carried / account-bound lists",
    "needs-reconfirm": "pending.phase needs_reconfirm with the fresh plan attached",
    "empty": "No accounts",
    "loading": "ready=false: first readings still in flight",
    "fifty": "50 accounts (35 Claude / 15 Codex), rows density",
    "read-only": "Another AccountDeck 2 holds the sign-ins: read_only=true with its banner",
    "demo-banner": "Demo and safe-mode banners",
    "first-run": "First start on this Mac: the terminal login saved by itself, Claude Desktop signed in but not saved",
    "ultra": "Verified Ultra: every account weekly and Fable 5.1 only; one near the threshold, one with Fable 5.1 used, one locked",
    "mixed": "Side by side: Max near its 5-hour limit, verified Ultra, temporary-limit Ultra, Ultra at 100 % weekly, needs sign-in",
    "runway": "The terminals burn fast: the pool runs out within a day; one terminal account spends usage credits",
    "update-available": "A newer AccountDeck release is out: update.available, the banner's version and release page",
    "antigravity": "Antigravity's hard parts: agy running, an unsaved account signed in, one needing a new sign-in, a "
                   "limit at 0 that has reset since, the notice about Google's terms not yet accepted",
    "resets": "Limit resets in all three apps: several rows, one not usable, a note, a blocked account, a doubt, none "
              "left; using one works in the demo (one use ends not known)",
    "antigravity-recover": "An Antigravity switch that could not finish or undo itself waits for Recover",
    # The pages of the design that no scenario above shows (DESIGN §11.3).
    "attention": "One account signed out, three sign-ins ending within the week, Claude Desktop waiting for its session",
    "all-out": "Every Claude Code account is out; two have limit resets",
    "signed-out-in-use": "The account Codex uses is signed out",
    "desktop-unsaved": "Claude Desktop is signed in with an account that isn't saved",
    "recover-desktop": "A Claude Desktop switch that was cut short waits for Recover",
    # Linked Macs (SPEC §8.5): Mac Studio is the Main Mac, the others are Linked Macs. On a Linked Mac example_state and
    # the demo also have the Main Mac's view, asked for with its `ref` (`mac`).
    "link-main": "Main Mac: an account in use on MacBook Pro, one held by MacBook Air, one on its way to MacBook Pro",
    "link-main-none": "Main Mac: MacBook Pro is linked and has nothing from the deck",
    "link-many": "Main Mac: four Macs, one of them not reached",
    "link-main-alone": "Main Mac: no Linked Mac is left",
    "link-update": "Main Mac: MacBook Pro runs an AccountDeck too old to talk to it",
    "link-unknown": "Main Mac: a move unknown for 3 hours, and one since Saturday with Forget This Move",
    "link-pair-main": "Main Mac: an invite taken by MacBook Pro, its code to type with 4 tries left",
    "link-claimed": "Main Mac: MacBook Pro says it has two accounts that were never lent to it",
    "link-added": "Main Mac: two accounts MacBook Pro added wait for the owner, one with no e-mail yet",
    "link-relay-lost": "Main Mac: the relay doesn't know this link any more",
    "link-relay-deleted": "Main Mac: the link was deleted at the relay, so linking can be stopped here",
    "link-linked": "Linked Mac: Beta in use here, going back in 12 min; a request waiting; the deck 3 s old",
    "link-linked-attention": "Linked Mac: the Main Mac's view has two things that need the owner, one about this Mac",
    "link-linked-none": "Linked Mac: nothing from the Main Mac in use here",
    "link-kept": "Linked Mac: one account kept here, one the Main Mac asked back",
    "link-offline": "Linked Mac: the Main Mac unheard for 2 hours, the borrowed account almost out",
    "link-pays": "Linked Mac: the borrowed account is out, no other can come, and it goes on with usage credits",
    "link-deliver": "Linked Mac: a new sign-in waits for the Main Mac, which can't be reached",
    "link-brought": "Linked Mac: two accounts it added wait for the owner on the Main Mac",
    "link-swap": "Linked Mac: swapped Beta for Theta, Beta on its way back",
    "link-update-linked": "Linked Mac: it runs an AccountDeck too old to talk to its Main Mac",
    "link-merge": "Linked Mac: what linking does with its own sign-ins, waiting for the owner",
    "link-restored": "Linked Mac: its data was put back from a copy, sign-ins didn't work here, one was made by hand, and "
                     "the relay is near its daily limit",
    "link-keys-missing": "Linked Mac: its link keys are gone",
    "link-pair-new": "A Mac that is being linked: the code to type on the Main Mac",
    "link-pair-failed": "A Mac whose link failed: the other side didn't know the code",
    "link-removed": "A Mac its Main Mac removed from the link; what it held stays",
    "link-copied": "A Mac whose data was copied from MacBook Pro: what came along is off",
}
LINK_SCENARIOS = tuple(name for name in SCENARIOS if name.startswith("link-"))
# Why the terminals changed accounts in `terminal` and `resets-soon`, as cli_policy says it.
AUTO_REASON = "Alpha was down to 5% of its 5-hour limit; Beta’s weekly limit resets soonest."
PLANS = {
    "idle": "Claude switch with only idle sessions: Switch now is the default",
    "busy": "Claude switch while a Code session is working: Switch when Claude is idle is the default",
    "blocked": "A blocker replaces the buttons",
    "quit": "Close Claude (purpose quit)",
    "add": "Add a Claude account (purpose add)",
    "codex-consumers": "Codex switch with running Codex consumers",
}
DEFAULT_SETTINGS = {
    "cli_autoswitch": True, "cli_threshold": 95, "cli_order": "soonest_reset", "cli_manual_order": [], "cli_early_switch": True,
    "codex_autoswitch": False, "codex_threshold": 95, "codex_order": "most_room",
    "codex_manual_order": [], "codex_excluded": [],
    "usage_display": "left", "confirm_when_idle": True, "sort": "stable", "density": "auto", "pinned_model": "",
    "use_soon": False, "show_other_limits": False, "cookie_route": True, "alert_low_left": 15, "alerts_enabled": True,
    "quiet_hours": [22, 8], "notify_reset_minutes": 15, "notifications": True, "tray": True, "start_on_login": False,
    "cwd": "/Users/me", "log_level": "info", "refresh_paused": False, "update_check": True, "agy_usage_on_open": True,
    "claude_resets": True, "auto_reset": False, "link_return_minutes": 30, "link_auto_borrow": False,
    "link_accept_new": True,
}


# Window id -> (kind, label, short, model, minutes), as usage.py normalises them.
_SHAPES = {
    "five_hour": ("session", "5-hour", "5h", None, 300),
    "seven_day": ("weekly", "Weekly", "7d", None, 10080),
    "seven_day_fable": ("model", "Fable 5.1 weekly", "Fable 5.1", "Fable", 10080),
    "seven_day_oauth_apps": ("other", "Connected apps weekly", "Apps", None, 10080),
    "seven_day_cowork": ("other", "Cowork weekly", "Cowork", None, 10080),
    "codex:primary": ("session", "5-hour", "5h", None, 300),
    "codex:secondary": ("weekly", "Weekly", "7d", None, 10080),
}
_CODEX_IDS = {"five_hour": "codex:primary", "seven_day": "codex:secondary"}
_CODENAMES = ("iguana_necktie", "nimbus_quill")
_SAME = object()


def _w(wid, used, reset=None, *, blocked=None, refilled=None, samples=6):
    """A raw window reading; ``reset`` and ``refilled=(at, confirmed, previous_used)`` are offsets from now."""
    return {"id": wid, "used": used, "reset": reset, "blocked": blocked, "refilled": refilled, "samples": samples}


def _claude(aid, label, windows=(), **spec):
    return {"id": aid, "provider": "claude", "label": label, "email": f"{label.lower()}@example.test",
            "plan": "max", "windows": list(windows), **spec}


def _codex(aid, label, windows=(), **spec):
    """A Codex account; scenarios name its windows five_hour/seven_day, usage.py ids them codex:primary/secondary."""
    email = f"{label.lower().replace(' ', '.')}@example.test"
    return {"id": aid, "provider": "codex", "label": label, "email": email, "plan": "pro",
            "windows": [{**w, "id": _CODEX_IDS[w["id"]]} for w in windows], **spec}


def terminal_accounts(scenario):
    switched = scenario in ("terminal", "resets-soon")
    rows = []
    for key, label, five, weekly, reset, excluded, health in (
            ("alpha", "Alpha", 95 if switched else 60, 70, 4 * 3600, False, "ok"),
            ("beta", "Beta", 30, 60, 9 * 3600, False, "ok"),
            ("delta", "Delta", 90, 50, 5 * 3600, False, "ok"),
            ("gamma", "Gamma", 20, 20, 3 * 86400, True, "ok"),
            ("epsilon", "Epsilon", 20, 35, 2 * 86400, False, "needs_signin")):
        row = _claude("cli_" + key, label, [_w("five_hour", five, 2400), _w("seven_day", weekly, reset)],
                      active=key == ("beta" if switched else "alpha"), excluded=excluded, health=health,
                      login_ends=2 * 86400 if key == "delta" and scenario == "terminal" else 20 * 86400,
                      credential={"state": "reauth_required" if health == "needs_signin" else "fresh"})
        row["provider"] = "claude_cli"
        rows.append(row)
    if scenario == "first-run":          # the terminal login AccountDeck saved by itself on first start
        rows[0]["label"] = "alpha"
        return rows[:1]
    return rows


def _at(now, offset):
    return None if offset is None else now + offset


def _window(raw, now, at, stale):
    kind, label, short, model, minutes = _SHAPES[raw["id"]]
    used = None if raw["used"] is None else float(raw["used"])
    reset = _at(now, raw["reset"])
    started = not (used == 0 and reset is None)
    reset_state = rules.reset_state(reset, now, at)
    refilled = None
    if raw["refilled"] is not None:
        refilled = {"at": now + raw["refilled"][0], "confirmed": now + raw["refilled"][1], "from": float(raw["refilled"][2])}
        if now - refilled["confirmed"] > REFILL_KEEP:
            refilled = None
    shown = used if started and reset_state != "passed" else None
    base = rules.band(None if shown is None else max(0.0, 100.0 - shown), raw["blocked"])
    pace = None if base in ("out", "unknown") else rules.pace(shown, reset, minutes, at, raw["samples"])
    severity = rules.severity(shown, raw["blocked"], pace)
    return {"id": raw["id"], "kind": kind, "label": label, "short": short, "model": model, "minutes": minutes,
            "used": shown, "left": None if shown is None else max(0.0, 100.0 - shown), "known": shown is not None,
            "started": started, "reset": reset, "reset_state": reset_state,
            "state": rules.window_state(started, reset_state, severity, refilled, stale, now),
            "severity": severity, "binding": False, "pace": pace, "blocked": raw["blocked"],
            "primary": kind in PRIMARY_KINDS, "refilled": refilled}


def _trend(raws, now, at):
    """A few weekly readings from the current reset epoch (PLAN §3.3 trend)."""
    weekly = next((r for r in raws if _SHAPES[r["id"]][0] == "weekly" and r["used"] is not None
                   and r["reset"] is not None), None)
    if weekly is None or at is None:
        return []
    start = now + weekly["reset"] - 604800
    points = [[at - days * 86400, round(weekly["used"] * share, 1)] for days, share in ((3, 0.55), (2, 0.7), (1, 0.85))]
    return [p for p in points if p[0] >= start] + [[at, float(weekly["used"])]]


def _account(spec, now, pinned, tz, order):
    provider, active = spec["provider"], spec.get("active", False)
    checked = _at(now, spec.get("checked", -300))
    reading = spec.get("reading", _SAME)
    at = checked if reading is _SAME else _at(now, reading)
    tier = rules.age_tier(None if at is None else now - at, active)
    raws = spec["windows"] if at is not None else []
    others = spec.get("other", []) if at is not None else []
    windows = sorted((_window(r, now, at, tier == "stale") for r in raws), key=rules.window_order)
    credential = {"state": "fresh", "expires_in": None, "last_outcome": "2xx" if at is not None else None,
                  "dormant_days": None, "session_expires_in_days": None, "revoked_hint": False,
                  **spec.get("credential", {})}
    error = spec.get("error")
    if error is not None:
        error = {"code": error["code"], "message": error["message"], "since": now + error["since"],
                 "outage": error.get("outage", False)}
    paused_until = _at(now, spec.get("paused_until"))
    raw_windows = [{"key": r["id"], "used": None if r["used"] is None else float(r["used"]), "reset": _at(now, r["reset"])}
                   for r in raws + others]
    if provider == "claude" and at is not None:
        raw_windows += [{"key": key, "used": 0.0, "reset": None} for key in _CODENAMES]
    account = {
        "id": spec["id"], "provider": provider, "label": spec["label"], "email": spec.get("email"),
        "plan": spec.get("plan"), "active": active, "switchable": spec.get("switchable", True),
        "saved": spec.get("saved", True), "imported_from": spec.get("imported_from"), "owner": spec.get("owner", "v2"),
        "state": None, "headline": None, "credential": credential, "checked": checked, "last_good_at": at,
        "stale": tier == "stale", "age_tier": tier, "refreshing": spec.get("refreshing", False), "error": error,
        "next_check": paused_until or (None if checked is None else checked + (300 if active else 900)),
        "paused_until": paused_until, "score": None, "recommended": False, "rank": None, "sort_order": order,
        "windows": windows,
        "other_windows": sorted((_window(r, now, at, tier == "stale") for r in others), key=rules.window_order),
        "raw_windows": raw_windows, "credits": spec.get("credits", []), "tokens": spec.get("tokens"),
        "trend": _trend(raws, now, at),
    }
    if provider == "codex" and spec.get("workspace"):
        account["workspace"] = spec["workspace"]
    limit_resets = _limit_resets(spec, now) if at is not None or provider != "codex" else None
    if limit_resets is not None:
        if limit_resets["rows"]:
            account["reset_credits"] = limit_resets["rows"]
        account["resets"] = limit_resets["block"]
    account["temporary_limit"] = rules.temporary_limit(account)
    binding = rules.pick_binding(windows, pinned)
    if binding is not None:
        binding["binding"] = True
    account["state"] = rules.account_state(account)
    account["headline"] = rules.headline(account, binding, now, tz)
    return account


# ---- limit resets (resets.py): what the provider answered, and the rows and block AccountDeck makes of it ----

def _grant(gid, *, left, ends, kind=None, label="", usable=True, needs_limit=False, unavailable=None, clears=None,
           paused=False, fable=False):
    """One grant of Claude's `cedar_ember` block as the provider sends it; `ends` is an offset from now."""
    grant = {"id": gid, "label": label, "resets_total": left, "resets_left": left, "ends_at": ends, "paused": paused,
             "usable_now": usable, "use_requires_limit": needs_limit, "unavailable_reason": unavailable,
             "clears": clears or {"session": ["five_hour"], "weekly": ["seven_day"]}.get(kind, ["five_hour", "seven_day"])}
    if kind:
        grant["type"] = kind
    if fable:
        grant["gives_back_weekly"] = True
    return grant


def _cedar(grants=(), *, eligible=True, reason=None):
    return {"eligible": eligible, "ineligible_reason": reason, "at_limit": False, "exhausted": [], "grants": list(grants),
            "next_grant_id": None, "weekly_resets_at": None, "cooldown_until": None}


def _iso(when):
    return dt.datetime.fromtimestamp(when, _UTC).isoformat()


def _credit_id(account, index):
    return "RateLimitResetCredit_" + hashlib.sha256(f"{account}/{index}".encode()).hexdigest()[:32]


def claude_resets_raw(spec, now):
    """A Claude account's `cedar_ember` block with its times as the provider writes them (ISO), or None."""
    raw = spec.get("cedar")
    if raw is None:
        return None
    raw = copy.deepcopy(raw)
    for grant in raw["grants"]:
        grant["ends_at"] = None if grant["ends_at"] is None else _iso(now + grant["ends_at"])
    return raw


def codex_resets_raw(spec, now):
    """A Codex account's `rateLimitResetCredits` as `account/rateLimits/read` answers it (ids included), or None:
    `spec["credits_raw"]` is [(count, expires offset, title)] (`reset_credits` too, the older spelling)."""
    groups = spec.get("credits_raw", spec.get("reset_credits"))
    if groups is None:
        return None
    credits = []
    for count, expires, title in groups:
        for _ in range(count):
            credits.append({"id": _credit_id(spec["id"], len(credits)), "resetType": "codexRateLimits",
                            "status": "available", "grantedAt": int(now - 86400),
                            "expiresAt": None if expires is None else int(now + expires), "title": title,
                            "description": "Ready to redeem"})
    return {"availableCount": len(credits), "credits": credits}


def _limit_resets(spec, now):
    """{"rows", "block"} of an account as the engine would show them (resets.py, on the scenario's answers)."""
    if spec["provider"] == "codex":
        raw = codex_resets_raw(spec, now)
        if raw is None:
            return None
        windows = [{"id": w["id"], "kind": _SHAPES[w["id"]][0], "used": w["used"], "blocked": w["blocked"]}
                   for w in spec["windows"]]
        rows = resets.codex_rows(spec["id"], {"windows": windows, "reset_credits": codex_reset_rows(raw)}, spec.get("plan"))
        note = None
    else:
        parsed = claude_reset_block(claude_resets_raw(spec, now))
        if parsed is None:
            return None
        windows = [{"id": w["id"], "used": w["used"], "blocked": w["blocked"]} for w in spec["windows"]]
        rows = resets.claude_rows(spec["id"], parsed, {"windows": windows}, now)
        note = None if parsed["eligible"] else resets.ineligible_words(parsed["reason"])
    doubt = spec.get("doubt")
    pending = {"row": rows[0]["key"], "since": now + doubt} if doubt is not None and rows else None
    blockers = [{"code": "blocked", "message": spec["resets_blocked"]}] if spec.get("resets_blocked") else []
    block = resets.assemble(rows, checked=_at(now, spec.get("checked", -300)), note=note, pending=pending, running=False,
                            blockers=blockers)
    return {"rows": resets.public(rows), "block": block}


def _status(provider, now, level="ok", *, incident=None, since=None, source="statuspage", checked=-120):
    summary = {"ok": "All systems operational", "degraded": "Partially degraded service",
               "outage": "Major outage", "unknown": "Status not checked yet"}[level]
    url = {"claude": "https://status.claude.com", "claude_cli": "https://status.claude.com", "codex": "https://status.openai.com",
           "antigravity": None}[provider]
    return {"level": level, "summary": summary, "source": source, "checked": _at(now, checked),
            "since": _at(now, since), "url": url, "incident": incident}


def _claude_running(now, sessions=None, *, desktop=True, foreign=1):
    rows = [{"pid": 4464, "name": "Refactor billing", "status": "busy", "since": now - 2000, "cwd_short": "billing"},
            {"pid": 784, "name": "Docs pass", "status": "idle", "since": now - 100, "cwd_short": "docs"}]
    rows = rows if sessions is None else sessions
    return {"desktop": desktop, "desktop_pids": 14 if desktop else 0, "checked": now - 5, "sessions": rows,
            "busy": sum(r["status"] == "busy" for r in rows), "unknown": sum(r["status"] == "unknown" for r in rows),
            "foreign_claude": foreign, "registry_version": "2.1.284" if rows else None}


def _codex_running(now, consumers=True):
    rows = [{"pid": 9001, "kind": "tui", "started": now - 3600, "parent": "Terminal"}] if consumers else []
    return {"consumers": rows, "daemon": bool(consumers), "desktop": False, "checked": now - 5}


def antigravity_block(now, *, switching=False, paused=False, **parts):
    """`providers.antigravity` as the engine builds it (contract._check_agy), empty: agy not installed, nobody signed
    in, no saved account. `parts` replaces any of its keys (a scenario's spec["antigravity"])."""
    block = {"status": _status("antigravity", now, "unknown", source="none", checked=None), "active": None,
             "running": {"consumers": [], "checked": now - 5}, "switching": switching, "paused": paused,
             "installed": False, "store": {"state": "absent", "reason": None, "message": None}, "signed_in": None,
             "accounts": [], "refresh": {"busy": False, "last_try": None, "next_allowed": None}, "enrollment": None,
             "recovery": None, "notice_seen": False, "t3_code": False}
    block.update(copy.deepcopy(parts))
    block["active"] = next((a["id"] for a in block["accounts"] if a["active"]), None)
    return block


# Antigravity's plans (tier_display_name) and the user_tier agy's record carries with each (synthetic, for the demo).
AGY_TIERS = {"Google AI Pro": "g1-pro-tier", "Google AI Ultra": "g1-ultra-tier", None: "free-tier"}
AGY_REFUSED = "Google no longer accepts this account's Antigravity sign-in. Sign in again."


def agy_reading(at, buckets=None):
    """An Antigravity usage reading as providers.antigravity.parse_usage makes it from agy's answer taken at `at`
    (providers.fake.agy_usage_output: the real sample's shape; `buckets` as there)."""
    from .providers.antigravity import parse_usage       # on use: the adapter and the fakes import far more
    from .providers.fake import agy_usage_output
    return parse_usage(agy_usage_output(at, buckets), now=at)


def agy_id(label):
    """A saved Antigravity account's id in the example states (32 hex digits, as the table's)."""
    return hashlib.sha256(f"antigravity/{label}".encode()).hexdigest()[:32]


def _agy(label, email, *, plan="Google AI Pro", saved=True, active=False, switchable=None, usage=None, error=None):
    return {"id": agy_id(label) if saved else UNSAVED_IDS["antigravity"], "label": label, "email": email,
            "plan": plan, "saved": saved, "active": active, "switchable": saved if switchable is None else switchable,
            "usage": usage, "error": error}


def antigravity_parts(scenario, now):
    """A scenario's Antigravity (the parts antigravity_block takes), or {} where agy is not installed (the section
    is then absent, as in `terminal`)."""
    signed_in = {"installed": True, "store": {"state": "ok", "reason": None, "message": None}, "notice_seen": True}
    if scenario == "typical":
        return {**signed_in, "signed_in": "ada.gemini@example.test",
                "accounts": [_agy("Personal", "ada.gemini@example.test", active=True,
                                  usage=agy_reading(now - 240, {"gemini-weekly": 0.72, "gemini-5h": 0.45}))],
                "refresh": {"busy": False, "last_try": now - 240, "next_allowed": None}}
    if scenario == "mixed":
        return {**signed_in, "signed_in": "ada.gemini@example.test",
                "accounts": [_agy("Personal", "ada.gemini@example.test", active=True,
                                  usage=agy_reading(now - 600, {"gemini-weekly": 0.4, "gemini-5h": 0.12})),
                             _agy("Studio", "studio.gemini@example.test", plan="Google AI Ultra",
                                  usage=agy_reading(now - 2 * 86400, {"gemini-weekly": 0.55}))],
                "refresh": {"busy": False, "last_try": now - 600, "next_allowed": None}}
    if scenario == "antigravity":
        return {**signed_in, "signed_in": "new.face@example.test", "notice_seen": False, "t3_code": True,
                "running": {"consumers": [{"pid": 7301, "kind": "agy", "started": now - 1800, "parent": "Terminal"}],
                            "checked": now - 5},
                "accounts": [
                    # Its 5-hour limit was used up at the reading and has reset since: it counts as full again.
                    _agy("Personal", "ada.gemini@example.test",
                         usage=agy_reading(now - 3 * 3600, {"gemini-5h": (0.0, 7200), "gemini-weekly": 0.35})),
                    _agy("Old laptop", "old.gemini@example.test", usage=agy_reading(now - 5 * 86400),
                         error={"code": "reauth_required", "message": AGY_REFUSED, "since": now - 86400}),
                    _agy("new.face", "new.face@example.test", plan=None, saved=False, active=True,
                         usage=agy_reading(now - 60, {"gemini-5h": 0.8, "gemini-weekly": 0.93}))],
                "refresh": {"busy": False, "last_try": now - 30, "next_allowed": now + 30}}
    if scenario == "antigravity-recover":
        return {**signed_in, "signed_in": "studio.gemini@example.test",
                "accounts": [_agy("Personal", "ada.gemini@example.test", usage=agy_reading(now - 1800)),
                             _agy("Studio", "studio.gemini@example.test", plan="Google AI Ultra", active=True,
                                  usage=agy_reading(now - 7200, {"gemini-weekly": 0.6}))],
                "recovery": {"started": now - 120, "account": agy_id("Studio"), "before": "ada.gemini@example.test",
                             "after": "studio.gemini@example.test"}}
    return {}


def _banner(kind, title, message, actions=(), provider=None, link=None):
    return {"kind": kind, "title": title, "message": message, "actions": list(actions), "provider": provider, "link": link}


_CLAUDE_STEPS = (("prepare", "Checking {label}'s saved sign-in"), ("wait", "Waiting for Claude to finish"),
                 ("stop", "Closing Claude"), ("settle", "Waiting for Claude to let go of its files"),
                 ("capture", "Saving the current sign-in"), ("restore", "Restoring {label}"),
                 ("sessions", "Carrying over Code sessions"), ("launch", "Opening Claude"),
                 ("verify", "Checking the sign-in"), ("report", "Done"))


def _steps(label, now, progress):
    """Claude switch steps; ``progress`` maps step id -> (status, detail, started offset, ended offset)."""
    steps = []
    for sid, text in _CLAUDE_STEPS:
        status, detail, started, ended = progress.get(sid, ("pending", "", None, None))
        steps.append({"id": sid, "label": text.format(label=label), "status": status, "detail": detail,
                      "started": _at(now, started), "ended": _at(now, ended)})
    return steps


def _pending(now, phase, message, cancellable, progress, *, account="acc_4", label="Delta", consent="idle", waiting_on=(),
             plan=None):
    pending = {"id": "op_7", "kind": "switch", "provider": "claude", "account": account, "label": label,
               "phase": phase, "message": message, "cancellable": cancellable, "started": now - 40,
               "eta_seconds": None if phase == "waiting_idle" else 25, "consent": consent,
               "waiting_on": list(waiting_on), "steps": _steps(label, now, progress)}
    if plan is not None:
        pending["plan"] = plan
    return pending


def _report(now, verify_reason):
    return {"op": "op_7", "kind": "switch", "provider": "claude", "account": "acc_4", "label": "Delta",
            "finished": now - 120, "outcome": "success", "verified": "unconfirmed", "verified_at": None,
            "verify_reason": verify_reason, "stop_tier": "managed", "stop_ms": 2140, "helpers_self_exited": True,
            "stragglers": 0, "summary": "Claude opened as Delta. Still confirming the sign-in in the background.",
            "carried": [{"label": "Local Code sessions", "status": "carried", "detail": "12 added, 3 updated, 0 removed"},
                        {"label": "Local MCP servers (Claude chat)", "status": "carried",
                         "detail": "3 servers: filesystem, github, notion"},
                        {"label": "Claude Code MCP definitions", "status": "carried", "detail": "unchanged"}],
            "account_bound": [{"label": "Hosted connectors",
                               "detail": "Tied to each account; some may ask you to sign in once.", "count": 4},
                              {"label": "Claude in Chrome / Remote Control",
                               "detail": "May need re-pairing on this account."}],
            "manifest": "op_7", "error": None, "undo": {"provider": "claude", "account": "acc_1"}}


def _typical_accounts(active="acc_1"):
    usage_credits = [{"label": "Usage credits", "enabled": False, "used": None, "limit": None, "balance": None,
                      "unit": "minor currency units", "exponent": 2, "currency": "USD", "percent": None}]
    accounts = [
        _claude("acc_1", "Alpha", [_w("five_hour", 0), _w("seven_day", 100, 5400), _w("seven_day_fable", 63, 5400)],
                checked=-120, credential={"state": "live", "expires_in": 5400, "session_expires_in_days": 21},
                credits=usage_credits),
        _claude("acc_2", "Beta", [_w("five_hour", 32, 7200), _w("seven_day", 70, 259200)],
                other=[_w("seven_day_oauth_apps", 12, 259200)], checked=-600,
                credential={"state": "expired", "expires_in": -3600, "session_expires_in_days": 18}),
        _claude("acc_3", "Gamma", [_w("five_hour", 4, 16200, refilled=(-3200, -800, 88)), _w("seven_day", 42, 72000)],
                checked=-800, credential={"expires_in": 2400, "session_expires_in_days": 26}),
        _claude("acc_4", "Delta", [_w("five_hour", 8, 10800), _w("seven_day", 9, 432000)], checked=-300,
                credential={"expires_in": 3000, "dormant_days": 24, "session_expires_in_days": 4}),
        _claude("acc_5", "Epsilon", [_w("five_hour", 0), _w("seven_day", 22, 518400)], checked=-900,
                credential={"state": "expired", "expires_in": -86400, "session_expires_in_days": 12}),
        _codex("acc_6", "Codex main", [_w("five_hour", 30, 10800), _w("seven_day", 36, 172800)], checked=-60,
               credential={"state": "live", "expires_in": 518400},
               credits=[{"label": "Codex credits", "balance": "0", "unlimited": False, "hasCredits": False}]),
    ]
    for account in accounts:
        if account["provider"] == "claude":
            account["active"] = account["id"] == active
            if account["id"] == active:
                account["credential"] = {**account.get("credential", {}), "state": "live"}
        else:
            account["active"] = True
    return accounts


def _events(now):
    return [{"id": 88, "at": now - 10, "kind": "refresh", "message": "Refreshed 6 accounts."},
            {"id": 87, "at": now - 900, "kind": "switch", "message": "Switched Claude to Alpha."}]


def _scenario(name, now):
    if name.startswith("link-"):
        return _link_scenario(name, now)
    if name in ("attention", "all-out", "signed-out-in-use", "desktop-unsaved", "recover-desktop"):
        return _design_scenario(name, now)
    requested = name
    if name in ("terminal", "update-available"):
        name = "typical"
    tz = _UTC
    spec = {"accounts": _typical_accounts(), "events": _events(now)}
    if name == "typical":
        spec["alerts"] = [{"id": "al_3", "kind": "reset_confirmed", "level": "good", "account": "acc_3", "window": "five_hour",
                           "title": "Gamma's 5-hour limit refilled", "message": "Gamma is ready again.", "at": now - 800,
                           "snoozed_until": None, "dismissed": False}]
        spec["notices"] = [{"id": "n_12", "level": "info", "message": "Alpha is ready.", "at": now - 900, "sticky": False}]
    elif name == "resets-soon":
        spec["accounts"] = [
            _claude("acc_1", "Alpha", [_w("five_hour", 0), _w("seven_day", 100, 750)], active=True, checked=-90,
                    credential={"state": "live", "expires_in": 4000}),
            _claude("acc_2", "Beta", [_w("five_hour", 97, 2400), _w("seven_day", 55, 345600)], checked=-400),
            _claude("acc_3", "Gamma", [_w("five_hour", 3, 7200), _w("seven_day", 45, 18000)], checked=-500),
            _claude("acc_4", "Delta", [_w("five_hour", 10, 10800), _w("seven_day", 60, 72000)], checked=-300),
            _claude("acc_5", "Epsilon", [_w("five_hour", 22, 14400), _w("seven_day", 30, 518400)], checked=-700),
            _codex("acc_6", "Codex main", [_w("five_hour", 20, 1200), _w("seven_day", 50, 172800)], active=True,
                   checked=-60, credential={"state": "live", "expires_in": 518400}),
        ]
    elif name == "refilled":
        spec["accounts"] = [
            _claude("acc_1", "Alpha", [_w("five_hour", 2, 17400, refilled=(-600, -240, 100)), _w("seven_day", 30, 345600)],
                    active=True, checked=-240, credential={"state": "live", "expires_in": 6000}),
            _claude("acc_2", "Beta", [_w("five_hour", 10, 7200), _w("seven_day", 20, 259200)], checked=-500),
            _claude("acc_3", "Gamma", [_w("five_hour", 0), _w("seven_day", 15, 432000)], checked=-700),
            _codex("acc_6", "Codex main", [_w("five_hour", 5, 16000), _w("seven_day", 12, 500000)], active=True,
                   checked=-60, credential={"state": "live", "expires_in": 518400}),
        ]
        spec["alerts"] = [{"id": "al_9", "kind": "reset_confirmed", "level": "good", "account": "acc_1", "window": "five_hour",
                           "title": "Alpha's 5-hour limit refilled", "message": "Alpha is ready again.", "at": now - 240,
                           "snoozed_until": None, "dismissed": False}]
    elif name == "not-started":
        spec["accounts"] = [
            _claude("acc_1", "Alpha", [_w("five_hour", 0), _w("seven_day", 35, 259200)], active=True, checked=-100,
                    credential={"state": "live", "expires_in": 7000}),
            _claude("acc_2", "Beta", [_w("five_hour", 0), _w("seven_day", 48, 172800)], checked=-400),
            _claude("acc_3", "Gamma", [_w("five_hour", 0), _w("seven_day", 10, 518400)], checked=-600),
            _codex("acc_6", "Codex main", [_w("five_hour", 0), _w("seven_day", 20, 432000)], active=True, checked=-60,
                   credential={"state": "live", "expires_in": 518400}),
        ]
    elif name == "codex":
        spec.update(claude_running=_claude_running(now, [], desktop=False, foreign=0),
                    codex_running=_codex_running(now, consumers=False), events=[], accounts=[
            _codex("acc_1", "Personal", [_w("five_hour", 96, 5400), _w("seven_day", 68, 158400)],
                   active=True, checked=-30, plan="plus", credential={"state": "live", "expires_in": 520000},
                   credits=[{"label": "Codex credits", "balance": "32.50", "unlimited": False, "hasCredits": True},
                            {"label": "Codex allowance", "details": {"unit": "credit", "used": "17.50", "limit": "50",
                                                                     "resetsAt": now + 86400}}],
                   tokens={"lifetimeTokens": 1842060, "peakDailyTokens": 97200, "currentStreakDays": 6,
                           "longestStreakDays": 19, "longestRunningTurnSec": 516}),
            _codex("acc_2", "Studio", [_w("five_hour", 8, 13900), _w("seven_day", 21, 427200)],
                   checked=-90, plan="pro", workspace="Design Studio", credential={"state": "fresh", "expires_in": 520000}),
            _codex("acc_3", "Research", [_w("five_hour", 46, 9000), _w("seven_day", 58, 43200)],
                   checked=-150, plan="team", workspace="Research Lab", credential={"state": "fresh", "expires_in": 520000}),
            _codex("acc_4", "Archive", checked=-480, plan="plus", credential={"state": "reauth_required", "last_outcome": "4xx"},
                   error={"code": "reauth_required", "message": "Sign in with ChatGPT again.", "since": -480}),
        ])
    elif name == "codex-blocked":
        spec["accounts"] = [
            _claude("acc_1", "Alpha", [_w("five_hour", 12, 12000), _w("seven_day", 30, 300000)], active=True, checked=-100,
                    credential={"state": "live", "expires_in": 7000}),
            _claude("acc_2", "Beta", [_w("five_hour", 0), _w("seven_day", 20, 400000)], checked=-500),
            _codex("acc_6", "Codex main", [_w("five_hour", 100, 7200, blocked="not_allowed"), _w("seven_day", 64, 259200)],
                   active=True, checked=-60, credential={"state": "live", "expires_in": 518400},
                   credits=[{"label": "Codex credits", "balance": "0", "unlimited": False, "hasCredits": False},
                            {"label": "Limit reset credits", "details": {"availableCount": 1}}],
                   reset_credits=[(1, 1728000, "Limit reset")]),
            _codex("acc_7", "Codex spare", [_w("five_hour", 20, 3000, blocked="workspace_member_credits_depleted"),
                                            _w("seven_day", 35, 200000, blocked="workspace_member_credits_depleted")],
                   checked=-700),
        ]
    elif name == "resets":
        spec["accounts"] = _resets_accounts()
        spec["events"] = [{"id": 92, "at": now - 7200, "kind": "use-reset", "message": "Used one 5-hour reset on Work."},
                          *spec["events"]]
    elif name == "needs-signin":
        spec["accounts"] = [
            _claude("acc_1", "Alpha", [_w("five_hour", 25, 9000), _w("seven_day", 40, 300000)], active=True, checked=-90,
                    credential={"state": "live", "expires_in": 6000}),
            _claude("acc_2", "Beta", [_w("five_hour", 60, 3600), _w("seven_day", 75, 200000)], checked=-300, reading=-7200,
                    credential={"state": "reauth_required", "last_outcome": "4xx"},
                    error={"code": "reauth_required", "message": "Sign-in needs renewing.", "since": -2400}),
            _claude("acc_3", "Gamma", [_w("five_hour", 15, 2000), _w("seven_day", 50, 250000)], checked=-10800,
                    credential={"state": "expired", "expires_in": -14400}),
            _claude("acc_4", "Delta", [_w("five_hour", 5, 12000), _w("seven_day", 12, 400000)], checked=-400,
                    credential={"state": "web_only"}),
            _codex("acc_6", "Codex main", [_w("five_hour", 10, 15000), _w("seven_day", 20, 300000)], active=True,
                   checked=-60, reading=-1500, credential={"state": "access_expired", "expires_in": -300, "last_outcome": "4xx"}),
        ]
    elif name == "blocked-cloudflare":
        blocked = {"code": "blocked", "message": "Check refused by Cloudflare · sign-in not known to be bad"}
        spec["accounts"] = [
            _claude("acc_1", "Alpha", [_w("five_hour", 40, 6000), _w("seven_day", 55, 250000)], active=True, checked=-100,
                    credential={"state": "live", "expires_in": 6000}),
            _claude("acc_2", "Beta", [_w("five_hour", 20, 9000), _w("seven_day", 35, 300000)], checked=-60, reading=-1500,
                    credential={"state": "expired", "last_outcome": "4xx"}, error={**blocked, "since": -1500}),
            _claude("acc_3", "Gamma", [_w("five_hour", 0), _w("seven_day", 61, 90000)], checked=-60, reading=-5400,
                    credential={"state": "expired", "last_outcome": "4xx"}, error={**blocked, "since": -5400}),
            _claude("acc_4", "Delta", [_w("five_hour", 5, 15000), _w("seven_day", 10, 500000)], checked=-200),
            _codex("acc_6", "Codex main", [_w("five_hour", 30, 10800), _w("seven_day", 36, 172800)], active=True,
                   checked=-60, credential={"state": "live", "expires_in": 518400}),
        ]
    elif name == "stale":
        spec["accounts"] = [
            _claude("acc_1", "Alpha", [_w("five_hour", 45, 5000), _w("seven_day", 62, 200000)], active=True, checked=-2520,
                    credential={"state": "live", "expires_in": 3000}),
            _claude("acc_2", "Beta", [_w("five_hour", 30, 3000), _w("seven_day", 80, 150000)], checked=-10800,
                    credential={"state": "expired", "expires_in": -7200}),
            _claude("acc_3", "Gamma", [_w("five_hour", 10, 10000), _w("seven_day", 20, 400000)], checked=-300),
            _claude("acc_4", "Delta", [_w("five_hour", 0), _w("seven_day", 33, 300000)], checked=-900),
            _codex("acc_6", "Codex main", [_w("five_hour", 30, 10800), _w("seven_day", 36, 172800)], active=True,
                   checked=-60, credential={"state": "live", "expires_in": 518400}),
        ]
    elif name == "fable-binding":
        spec["settings"] = {"pinned_model": "Fable"}
        spec["accounts"] = [
            _claude("acc_1", "Alpha", [_w("five_hour", 20, 9000), _w("seven_day", 40, 170000),
                                       _w("seven_day_fable", 92, 170000)], active=True, checked=-100,
                    credential={"state": "live", "expires_in": 6000}),
            _claude("acc_2", "Beta", [_w("five_hour", 10, 12000), _w("seven_day", 30, 300000),
                                      _w("seven_day_fable", 35, 300000)], checked=-400),
            _claude("acc_3", "Gamma", [_w("five_hour", 0), _w("seven_day", 50, 100000),
                                       _w("seven_day_fable", 70, 100000)], checked=-600),
            _codex("acc_6", "Codex main", [_w("five_hour", 30, 10800), _w("seven_day", 36, 172800)], active=True,
                   checked=-60, credential={"state": "live", "expires_in": 518400}),
        ]
    elif name == "resetting":
        spec["accounts"] = [
            _claude("acc_1", "Alpha", [_w("five_hour", 100, -120), _w("seven_day", 55, 259000)], active=True, checked=-200,
                    credential={"state": "live", "expires_in": 5000}),
            _claude("acc_2", "Beta", [_w("five_hour", 80, -1800), _w("seven_day", 30, 400000)], checked=-7200,
                    credential={"state": "expired", "expires_in": -3600}),
            _claude("acc_3", "Gamma", [_w("five_hour", 15, 8000), _w("seven_day", 25, 350000)], checked=-400),
            _codex("acc_6", "Codex main", [_w("five_hour", 30, 10800), _w("seven_day", 36, 172800)], active=True,
                   checked=-60, credential={"state": "live", "expires_in": 518400}),
        ]
    elif name == "rate-limited":
        paused = 1920
        spec["accounts"][1] = _claude("acc_2", "Beta", [_w("five_hour", 35, 7000), _w("seven_day", 45, 300000)],
                                      checked=-60, reading=-900, paused_until=paused,
                                      credential={"state": "expired", "expires_in": -3600, "last_outcome": "429"},
                                      error={"code": "rate_limited", "since": -60,
                                             "message": f"Usage checks paused until {clock_text(now + paused, now, tz)}"})
        spec["accounts"][1]["active"] = False
    elif name == "outage":
        paused = {"code": "outage", "message": "Reading paused · provider incident", "since": -1500, "outage": True}
        spec["status"] = {"claude": _status("claude", now, "outage", since=-1800, checked=-60, incident={
            "title": "Elevated errors on claude.ai", "impact": "major", "status": "investigating", "started": now - 1800})}
        spec["accounts"] = [
            _claude("acc_1", "Alpha", [_w("five_hour", 0), _w("seven_day", 70, 200000)], checked=-60, reading=-1500,
                    error=paused),
            _claude("acc_2", "Beta", [_w("five_hour", 30, 8000), _w("seven_day", 40, 300000)], checked=-60, reading=-1500,
                    error=paused),
            _claude("acc_4", "Delta", [_w("five_hour", 8, 10000), _w("seven_day", 12, 400000)], active=True, checked=-60,
                    reading=-1500, credential={"state": "live", "expires_in": 2000}, error=paused),
            _codex("acc_6", "Codex main", [_w("five_hour", 30, 10800), _w("seven_day", 36, 172800)], active=True,
                   checked=-60, credential={"state": "live", "expires_in": 518400}),
        ]
        spec["report"] = _report(now, "Claude is reporting an incident, so the sign-in could not be confirmed yet. Still checking.")
        spec["banners"] = [_banner("outage", "Claude is having an incident",
                                   "Elevated errors on claude.ai. Your last good readings are kept. Switching still works; "
                                   "verification may take longer.", provider="claude", link="https://status.claude.com")]
        spec["last_manifest"] = "op_7"
    elif name == "switching":
        spec["pending"] = _pending(now, "waiting_idle", "Waiting for Claude to finish…", True,
                                   {"prepare": ("done", "", -40, -38), "wait": ("active", "1 session is working", -38, None)},
                                   waiting_on=[{"pid": 4464, "name": "Refactor billing", "status": "busy"}])
    elif name == "stopping":
        spec["pending"] = _pending(now, "stopping", "Closing Claude…", False,
                                   {"prepare": ("done", "", -40, -38), "wait": ("done", "All sessions idle for 20 s", -38, -8),
                                    "stop": ("active", "Managed stop · main process", -8, None)})
        spec["accounts"] = _typical_accounts()
        spec["claude_running"] = _claude_running(now, [{"pid": 4464, "name": "Refactor billing", "status": "idle",
                                                        "since": now - 30, "cwd_short": "billing"},
                                                       {"pid": 784, "name": "Docs pass", "status": "idle",
                                                        "since": now - 100, "cwd_short": "docs"}])
    elif name == "report":
        spec["accounts"] = _typical_accounts(active="acc_4")
        spec["report"] = _report(now, "Delta's saved token has expired; Claude will renew it. Still checking.")
        spec["last_manifest"] = "op_7"
    elif name == "needs-reconfirm":
        plan = example_plan("busy", now)
        plan["running"]["sessions"].append({"pid": 5120, "name": "New session", "status": "busy", "since": now - 15})
        plan["running"]["busy"] += 1
        plan["process_set"].append([5120, 133812345690000000])
        plan["signature"] = _signature(plan["process_set"])
        plan["warnings"][0] = {"code": "busy", "message": '2 Code sessions are working: "Refactor billing", "New session".'}
        spec["pending"] = _pending(now, "needs_reconfirm", "Claude's sessions changed — please confirm again", True,
                                   {"prepare": ("done", "", -40, -38),
                                    "wait": ("warning", "A new Code session started", -38, -15)}, plan=plan)
    elif name == "empty":
        spec.update(accounts=[], events=[], claude_running=_claude_running(now, [], desktop=False, foreign=0),
                    codex_running=_codex_running(now, consumers=False))
    elif name == "loading":
        spec.update(ready=False, events=[], status={p: _status(p, now, "unknown", source="none", checked=None) for p in PROVIDERS})
        spec["accounts"] = [
            _claude("acc_1", "Alpha", active=True, checked=None, refreshing=True,
                    credential={"state": "unknown", "last_outcome": None}),
            _claude("acc_2", "Beta", checked=None, credential={"state": "unknown", "last_outcome": None}),
            _codex("acc_6", "Codex main", active=True, checked=None, refreshing=True,
                   credential={"state": "unknown", "last_outcome": None}),
        ]
    elif name == "fifty":
        spec["settings"] = {"density": "rows"}
        spec["accounts"] = _fifty_accounts()
        spec["events"] = [{"id": 412, "at": now - 30, "kind": "refresh", "message": "Refreshed 50 accounts."}]
    elif name == "read-only":
        spec["read_only"] = True
        spec["banners"] = [_banner("read_only", "Another AccountDeck 2 is managing your sign-ins",
                                   "Quit that copy to make changes here. This one only shows usage.")]
    elif name == "demo-banner":
        spec.update(mode="demo", safe_mode=True)
        spec["banners"] = [_banner("demo", "Demo mode", "Demo mode — synthetic accounts; no real apps are touched."),
                           _banner("safe_mode", "Safe mode", "Safe mode is on: AccountDeck 2 will not touch real apps or files.")]
    elif name == "first-run":
        spec["accounts"] = [
            _claude("unsaved-claude", "gamma", [_w("five_hour", 18, 12600), _w("seven_day", 46, 280000)], active=True,
                    switchable=False, saved=False, checked=-20, email="gamma@example.test",
                    credential={"state": "live", "expires_in": 6800})]
        spec["notices"] = [{"id": "n_1", "level": "good", "message": "Saved Claude Code’s current sign-in as gamma@example.test. "
                                                                 "Every terminal keeps working as it is.",
                            "at": now - 30, "sticky": True}]
        spec["events"] = []
    elif name == "runway":
        spec["accounts"] += _runway_accounts()
        spec["alerts"] = [{"id": "al_7", "kind": "limit_reached", "level": "warning", "account": "cli_beta", "window": "credits",
                           "title": "Beta is spending usage credits",
                           "message": "Beta spent $3.20 of usage credits this month ($3.20 of $100).", "at": now - 300,
                           "snoozed_until": None, "dismissed": False}]
    elif name == "ultra":
        spec["settings"] = {"pinned_model": "Fable"}
        spec["accounts"] = _ultra_accounts()
        spec["events"] = [{"id": 89, "at": now - 5400, "kind": "usage", "message": "Beta no longer has a 5-hour limit"},
                          *spec["events"]]
        spec["usage_shape"] = {"changed_at": now - 5400, "added": [], "removed": ["five_hour", "limits:session"]}
    elif name == "mixed":
        spec["settings"] = {"pinned_model": "Fable"}
        spec["accounts"] = _mixed_accounts()
    elif name in ("antigravity", "antigravity-recover"):
        pass                    # the typical Claude and Codex accounts beside them
    else:
        raise KeyError(name)
    if requested in ("typical", "terminal", "resets-soon", "first-run", "update-available"):
        spec["accounts"] += terminal_accounts(requested)
    agy = antigravity_parts(requested, now)
    if agy:
        spec["antigravity"] = agy
    return spec


def _resets_accounts():
    """`resets`: every case of limit resets the dashboard draws, on accounts of all three apps (resets.py)."""
    day = 86400
    work = _claude("acc_1", "Work", [_w("five_hour", 40, 9000), _w("seven_day", 70, 300000)], active=True, checked=-120,
                   credential={"state": "live", "expires_in": 7000},
                   cedar=_cedar([_grant("grant_weekly", kind="weekly", left=2, ends=14 * day),
                                 _grant("grant_session", kind="session", left=1, ends=5 * day, usable=False,
                                        needs_limit=True, unavailable="needs_limit")]))
    lab = _claude("acc_2", "Lab", [_w("five_hour", 20, 12000), _w("seven_day", 50, 200000)], checked=-400,
                  credential={"state": "fresh", "expires_in": 6000},
                  cedar=_cedar([_grant("grant_full", kind="full", left=1, ends=10 * day, label="Opus 5.5 launch reset")]),
                  reset_unknown=True)          # the demo's use of it ends "not known" (the answer is lost)
    alpha = _terminal("alpha", "Alpha", "Max", [_w("five_hour", 55, 6000), _w("seven_day", 80, 250000)], active=True,
                      credential={"state": "live", "expires_in": 20000},
                      cedar=_cedar([_grant("grant_fable", left=1, ends=7 * day, fable=True,
                                           clears=["seven_day_fable", "five_hour"])]))
    beta = _terminal("beta", "Beta", "Max", [_w("five_hour", 10, 15000), _w("seven_day", 30, 400000)],
                     credential={"state": "fresh", "expires_in": 20000}, cedar=_cedar(eligible=False, reason="surface"))
    main = _codex("acc_6", "Codex main", [_w("five_hour", 85, 1200), _w("seven_day", 40, 172800)], active=True,
                  checked=-60, plan="plus", credential={"state": "live", "expires_in": 518400},
                  credits_raw=[(2, 20 * day, "Full reset (Weekly + 5 hr)")])
    team = _codex("acc_7", "Codex team", [_w("five_hour", 30, 9000), _w("seven_day", 65, 300000)], checked=-200,
                  plan="pro", credential={"state": "fresh", "expires_in": 400000},
                  credits_raw=[(1, 12 * day, "Weekly reset")], doubt=-120)
    personal = _codex("acc_8", "Codex personal", [_w("five_hour", 10, 16000), _w("seven_day", 15, 500000)], checked=-300,
                      plan="plus", credential={"state": "fresh", "expires_in": 400000},
                      credits_raw=[(1, 25 * day, "Full reset (Weekly + 5 hr)")])
    spare = _codex("acc_9", "Codex spare", [_w("five_hour", 50, 10000), _w("seven_day", 30, 450000)], checked=-500,
                   plan="plus", credential={"state": "fresh", "expires_in": 400000}, credits_raw=[])
    for account in (main, team, personal, spare):
        count = sum(n for n, _e, _t in account["credits_raw"])
        account["credits"] = [{"label": "Limit reset credits", "details": {"availableCount": count}}]
    return [work, lab, alpha, beta, main, team, personal, spare]


def reset_specs(scenario, now):
    """What the providers of `scenario`'s accounts answer about limit resets, by account id (the demo's ledger and
    memory): {"claude": cedar_ember block, "codex": rateLimitResetCredits, "doubt": when an open use was sent,
    "unknown": the next use's answer is lost}."""
    found = {}
    for spec in _scenario(scenario, now)["accounts"]:
        claude, codex = claude_resets_raw(spec, now), codex_resets_raw(spec, now) if spec["provider"] == "codex" else None
        if claude is not None or codex is not None:
            found[spec["id"]] = {"claude": claude, "codex": codex, "unknown": bool(spec.get("reset_unknown")),
                                 "doubt": None if spec.get("doubt") is None else now + spec["doubt"]}
    return found


def _terminal(key, label, plan, windows, **spec):
    """A terminal account whose plan is named as Claude Code's own data names it (demo._cli_profile)."""
    row = _claude("cli_" + key, label, windows, plan=plan, **{"credential": {"state": "fresh"}, **spec})
    row["provider"] = "claude_cli"
    return row


def _week(used, days, blocked=None):
    return _w("seven_day", used, days * 86400, blocked=blocked)


def _fable(used, days):
    return _w("seven_day_fable", used, days * 86400)


def _ultra_accounts():
    """Verified Ultra accounts, which have no 5-hour window: Alpha, in use, near the threshold, Gamma with most of its
    Fable 5.1 limit used, Delta locked, and the same people's Claude Desktop row."""
    return [_terminal("alpha", "Alpha", "Ultra", [_week(93, 2), _fable(40, 2)], active=True),
            _terminal("beta", "Beta", "Ultra", [_week(30, 4), _fable(12, 4)]),
            _terminal("gamma", "Gamma", "Ultra", [_week(45, 3), _fable(88, 3)]),
            _terminal("delta", "Delta", "Ultra", [_week(20, 5, "locked"), _fable(5, 5)]),
            _claude("acc_1", "Alpha", [_week(93, 2), _fable(40, 2)], plan="Ultra", active=True,
                    credential={"state": "live", "expires_in": 5400})]


def _mixed_accounts():
    """Every kind of account side by side. Alpha, in use, is on Max near its 5-hour limit; Beta is a verified Ultra
    account; Gamma an Ultra account on the temporary limit; Delta an Ultra account with its weekly limit used up."""
    return [_terminal("alpha", "Alpha", "Max", [_w("five_hour", 92, 2400), _week(40, 3), _fable(15, 3)], active=True),
            _terminal("beta", "Beta", "Ultra", [_week(30, 4), _fable(12, 4)]),
            _terminal("gamma", "Gamma", "Ultra", [_w("five_hour", 25, 3 * 3600), _week(20, 5), _fable(8, 5)]),
            _terminal("delta", "Delta", "Ultra", [_week(100, 1), _fable(60, 1)]),
            _terminal("epsilon", "Epsilon", "Ultra", [_week(15, 6)], health="needs_signin",
                      credential={"state": "reauth_required"})]


def _runway_accounts():
    """Terminal accounts close to the end of their weeks. Alpha's week began 6 hours ago: the demo's history of
    it (its earlier readings grow linearly over the week so far) is the fast burn the forecast sees."""
    credits_on = [{"label": "Usage credits", "enabled": True, "used": 320, "limit": 10000, "balance": None,
                   "unit": "minor currency units", "exponent": 2, "currency": "USD", "percent": 3.2}]
    rows = [_claude("cli_alpha", "Alpha", [_w("seven_day", 60, 7 * 86400 - 6 * 3600)], active=True, credential={"state": "fresh"}),
            _claude("cli_beta", "Beta", [_w("seven_day", 92, 3 * 86400)], credits=credits_on, credential={"state": "fresh"}),
            _claude("cli_delta", "Delta", [_w("seven_day", 88, 2 * 86400)], credential={"state": "fresh"})]
    for row in rows:
        row["provider"] = "claude_cli"
    return rows


def terminal_watch(now, scenario):
    """`providers.claude_cli.watch` of a scenario: only `terminal` shows a limit error that drove a switch and a
    session it stopped, with a name and one without a registry row."""
    if scenario != "terminal":
        return {"running": True, "last": None, "stopped": []}
    at = now - 3 * 3600
    return {"running": True, "last": {"at": at, "kind": "weekly", "account": "cli_alpha", "counted": True, "reaction_s": 6.2},
            "stopped": [{"session": "4f0c7d3a-9d1b-4a52-8a43-0f6e2b7c1d11", "name": "Fix the flaky importer test", "project": "billing",
                         "kind": "weekly", "at": at, "hidden": False},
                        {"session": "b83a1e60-27c4-4d0e-9f15-6c2d8e4a7b22", "name": None, "project": None, "kind": "weekly",
                         "at": at - 40, "hidden": False}]}


def terminal_runway(accounts, settings, now, scenario, *, steady=False):
    """`providers.claude_cli.runway` of a scenario. The `runway` one has history behind it, 10 weekly points an hour on the
    active account over the last 6 hours; with `steady` each account auto-switch may use was used at one pace since its
    week began; the others have none."""
    rows = [a for a in accounts if a["provider"] == "claude_cli" and not a["remote"]]
    readings = {}
    if steady:
        for account in rows:
            week = next((w for w in account["windows"] if w["kind"] == "weekly"), None)
            if week is None or not week["used"] or week["reset"] is None or account["excluded"]:
                continue
            began, read = week["reset"] - week["minutes"] * 60, account["last_good_at"]
            readings[account["id"]] = [{"at": at, "used": week["used"] * (at - began) / (read - began), "reset": week["reset"]}
                                       for at in (read - hours * HOUR for hours in range(6, -1, -1)) if at >= began]
    if scenario == "runway":
        readings = {a["id"]: [{"at": now - hours * 3600, "used": a["windows"][0]["used"] - hours * 10.0, "reset": a["windows"][0]["reset"]}
                              for hours in range(6, -1, -1)] for a in rows if a["active"]}
    return forecast(rows, readings, settings, now)


def _fifty_accounts():
    accounts = []
    for n in range(1, 36):
        stale = n % 9 == 0
        age = 3900 + 60 * n if stale else 60 + (n * 97) % 1100
        five = (0, 4, 12, 27, 45, 61, 78, 88, 96, 100)[n % 10]
        week = (n * 13 + 7) % 101
        week_reset = 3600 + (n * 104729) % 590000
        windows = [_w("five_hour", five, None if five == 0 else min(18000 - age - 60, 600 + (n * 1543) % 16000)),
                   _w("seven_day", week, week_reset)]
        if n % 5 == 0:
            windows.append(_w("seven_day_fable", min(100, week + 20), week_reset))
        state = "reauth_required" if n == 17 else "expired" if n % 11 == 5 else "live" if n == 1 else "fresh"
        error = {"code": "blocked", "message": "Check refused by Cloudflare · sign-in not known to be bad",
                 "since": -age} if n == 23 else None
        accounts.append(_claude(f"acc_{n}", f"Claude {n:02d}", windows, active=n == 1, checked=-age, error=error,
                                email=f"claude{n:02d}@example.test", credential={"state": state}))
    for n in range(36, 51):
        age = 60 + (n * 211) % 1500
        five = (0, 9, 22, 35, 58, 73, 90, 100)[n % 8]
        week = (n * 17 + 3) % 101
        five_raw = _w("five_hour", five, None if five == 0 else min(18000 - age - 60, 900 + (n * 977) % 15000),
                      blocked="rate_limit_reached" if five == 100 else None)
        week_raw = _w("seven_day", None if n == 40 else week, 7200 + (n * 7919) % 580000)
        accounts.append(_codex(f"acc_{n}", f"Codex {n - 35:02d}", [five_raw, week_raw], active=n == 36, checked=-age,
                               email=f"codex{n - 35:02d}@example.test",
                               credential={"state": "live" if n == 36 else "fresh"}))
    return accounts


# ---- the design's made-up accounts (DESIGN §11.3; the mock's js/scenes.js) ----
# What is left, in per cent, and the seconds to the reset: of the 5-hour limit (None: it hasn't started) and of the
# weekly one. The scenarios a page of the design is drawn from show these, so that a picture of the build can be laid
# beside the mock's, whose "now" is a Monday at 13:50.
HOUR, DAY = 3600, 86400
_CLAUDE_CODE = {
    "Alpha": ((62, 2400), (70, 241800)), "Beta": ((96, 13200), (90, 511800)), "Gamma": ((55, 3600), (48, 187800)),
    "Delta": ((91, 9000), (35, 285000)), "Epsilon": (None, (81, 411000)), "Zeta": ((73, 6600), (52, 321000)),
    "Eta": ((40, 1800), (58, 159000)), "Theta": ((88, 4800), (74, 335400)), "Iota": ((84, 7800), (17, 256200)),
    "Kappa": ((66, 4200), (71, 587400))}
_CODEX = {"Codex main": ((70, 10800), (64, 418200)), "Codex spare": (None, (88, 87000))}
_DESKTOP = ("Alpha", "Beta", "Gamma")           # in Claude Desktop, with the numbers they have in Claude Code
_ALL_OUT = {                                    # in the order they come back
    "Alpha": ((30, 2400), (0, 241800)), "Eta": ((0, 1800), (14, 159000)), "Gamma": ((0, 3600), (9, 187800)),
    "Kappa": ((0, 4200), (20, 587400)), "Beta": ((0, 4800), (12, 335400)), "Zeta": ((0, 6600), (6, 321000)),
    "Epsilon": ((0, 7500), (3, 411000)), "Iota": ((4, 7800), (0, 256200)), "Delta": ((2, 9000), (0, 285000)),
    "Theta": ((1, 13200), (0, 511800))}
_LIVE = {"state": "live", "expires_in": 6000}
_SIGNED_OUT = {"reading": None, "health": "needs_signin",
               "credential": {"state": "reauth_required", "last_outcome": "4xx"},
               "error": {"code": "reauth_required", "message": "Sign-in needs renewing.", "since": -2400}}


def _design_resets(label):
    """The limit resets of the design's accounts in Claude Code: a Fable reset for Alpha, a launch reset for two."""
    grants = [_grant("grant_fable", left=1, ends=7 * DAY, fable=True, clears=["seven_day_fable", "five_hour"])] \
        if label == "Alpha" else []
    if label in ("Alpha", "Theta"):
        grants.append(_grant("grant_launch", kind="full", left=1, ends=10 * DAY, label="Opus 5.5 launch reset"))
    return {"cedar": _cedar(grants)} if grants else {}


def _design_account(app, label, limits, **spec):
    """One of the design's accounts: `spec` as `_account` reads it."""
    (five, week), key = limits, label.lower().removeprefix("codex ")
    windows = [_w("five_hour", 0) if five is None else _w("five_hour", 100 - five[0], five[1]),
               _w("seven_day", 100 - week[0], week[1])]
    spec = {"checked": -60, "login_ends": 29 * DAY, "credential": _LIVE if spec.get("active") else {}, **spec}
    if app == "codex":
        return _codex(f"cdx_{key}", label, windows, **{"email": f"{key}@example.test",
                                                       "plan": "pro" if label == "Codex main" else "plus", **spec})
    if app == "claude":
        return _claude(f"dsk_{key}", label, windows, **spec)
    return _terminal(key, label, "Max", windows, **{"excluded": label == "Kappa", **_design_resets(label), **spec})


def _design(claude_code=None, *, uses=None, differs=None):
    """The accounts of the design's pages: ten in Claude Code (`claude_code`: other numbers for them, in their order),
    two in Codex, three in Claude Desktop. `uses` names the one an app is on where that isn't the usual one, None for
    none; `differs` says what else is different about some: {(app, label): spec}."""
    uses = {"claude_cli": "Alpha", "codex": "Codex main", "claude": "Alpha", **(uses or {})}
    tables = {"claude_cli": claude_code or _CLAUDE_CODE, "codex": _CODEX,
              "claude": {label: _CLAUDE_CODE[label] for label in _DESKTOP}}
    return [_design_account(app, label, limits, **{"active": uses[app] == label, **(differs or {}).get((app, label), {})})
            for app, table in tables.items() for label, limits in table.items()]


def _design_agy(now, *, second=True):
    """The design's Antigravity: Personal, signed in and read 4 minutes ago, and Work, read 3 hours ago."""
    def reading(age, gemini, other):
        """Each group: (5-hour left in per cent, seconds to its reset), the same of its week; None: not started."""
        buckets = {}
        for name, (five, week) in (("gemini", gemini), ("3p", other)):
            for window, limit in (("5h", five), ("weekly", week)):
                buckets[f"{name}-{window}"] = 1.0 if limit is None else (limit[0] / 100, limit[1] + age)
        return agy_reading(now - age, buckets)

    personal = _agy("Personal", "personal@example.test", active=True,
                    usage=reading(240, ((55, 5400), (72, 403800)), (None, (96, 403800))))
    work = _agy("Work", "work@example.test", usage=reading(3 * HOUR, (None, (35, 69000)), (None, (88, 69000))))
    return {"installed": True, "store": {"state": "ok", "reason": None, "message": None}, "notice_seen": True,
            "signed_in": "personal@example.test", "accounts": [personal, work] if second else [personal],
            "refresh": {"busy": False, "last_try": now - 240, "next_allowed": None}}


def _design_scenario(name, now):
    """The design's own scenarios on a Mac that isn't linked (§8.5)."""
    spec = {"accounts": _design(), "events": [], "antigravity": _design_agy(now), "steady": True,
            "settings": {"cli_order": "most_room"}, "version": "2.4.0"}
    if name == "attention":
        ending = {("claude_cli", label): {"login_ends": ends} for label, ends in
                  (("Beta", 69000), ("Delta", 155400), ("Zeta", 241800))}
        spec["accounts"] = _design(differs={("claude_cli", "Epsilon"): _SIGNED_OUT, **ending})
        spec["pending"] = _waiting_for_claude(now)
    elif name == "all-out":
        spec["accounts"] = _design(_ALL_OUT)
    elif name == "signed-out-in-use":
        spec["accounts"] = _design(differs={("codex", "Codex main"): _SIGNED_OUT})
    elif name == "desktop-unsaved":
        spec["accounts"] = [*_design(uses={"claude": None}), _claude(
            UNSAVED_IDS["claude"], "Lab", [_w("five_hour", 0), _w("seven_day", 7, 504600)], active=True, saved=False,
            switchable=False, checked=-60, credential=_LIVE)]
    elif name == "recover-desktop":
        spec["recovery"] = {"pending": True, "count": 1, "provider": "claude", "from": "Alpha", "to": "Beta"}
        spec["banners"] = [_banner("recovery", "An interrupted switch needs review",
                                   "Your previous sign-in files are kept safely. Recover to put them back.",
                                   actions=["recover"])]
    else:
        raise KeyError(name)
    return spec


def _waiting_for_claude(now):
    """Claude Desktop waits to switch to Beta until its session is idle."""
    return _pending(now, "waiting_idle", "Waiting for Claude to finish…", True,
                    {"prepare": ("done", "", -40, -38), "wait": ("active", "1 session is working", -38, None)},
                    account="dsk_beta", label="Beta",
                    waiting_on=[{"pid": 4464, "name": "Refactor billing", "status": "busy"}])


# ---- Linked Macs (SPEC §8.5): each scenario is told once, and both Macs' states come out of it ----
MAIN_MAC, PRO, AIR, MINI = "Mac Studio", "MacBook Pro", "MacBook Air", "Mac mini"
_KINDS = {MAIN_MAC: "desktop", PRO: "laptop", AIR: "laptop", MINI: "desktop"}
_RELAY = "https://adeck-relay.example.workers.dev"
PAIRING_CODE = "7QMK-X4T2"
_SATURDAY = 2 * DAY + 4 * HOUR + 38 * 60            # since Saturday, 09:12
_LAMBDA = ((80, 5000), (66, 300000))                # an account only the MacBook Pro has
_BORROWED = {"Beta": {"holder": PRO, "in_use": True}}
# What the MacBook Pro added on the Main Mac (§0A A18 point 1, A21): Lambda and its Codex account wait for the owner, and
# the provider hasn't said yet whose the Codex one is; Iota was accepted three days ago.
_BROUGHT = {"Lambda": {"provider": "claude_cli", "mac": PRO, "since": 600, "accepted": False},
            "Codex laptop": {"provider": "codex", "mac": PRO, "since": 540, "accepted": False, "email": None},
            "Iota": {"provider": "claude_cli", "mac": PRO, "since": 3 * DAY, "accepted": True}}

# A scenario as a "world": the truth both Macs' states are made from, by link_fields, main_scene, linked_scene and
# unlinked_scene. The demo changes its copy and shows it through the same functions (demo._DemoLink).
# - "at": the Mac you sit at, the MacBook Pro unless the scenario is the Main Mac's; "linked" false: it has no link;
# - "macs": the Linked Macs in order, with what the Main Mac knows of each (`_world` has the defaults);
# - "seats": where a sign-in of Claude Code or Codex is that isn't at home on the Main Mac, by label, as
#   link/deck.py's account_fields reads it, but that times are seconds from now: "returns_in", and a move's "since";
# - "own": the MacBook Pro's own sign-ins, which did not come by a move (§7.4);
# - "connection", "heard": how the link of that Mac is, and how long ago it heard the Main Mac; "join": its pairing;
# - "notices": (kind, the app it is about, its args) for that Mac, "main_notices" for the Main Mac behind it;
# - "brought": what a Linked Mac added on the Main Mac, by label: the app, the Mac, `since`, `accepted`, and `email` where
#   the provider hasn't said it yet (None); a label the design doesn't have is a new account (`_brought_rows`);
# - the rest goes by its name into the link block, or says what differs about the accounts (`_design`).
_WORLDS = {
    "link-main": {"at": MAIN_MAC, "macs": {PRO: {}, AIR: {"heard": 120, "needs": 1}}, "seats": {
        **_BORROWED, "Kappa": {"holder": AIR}, "Codex spare": {"holder": MAIN_MAC, "move": {"to": PRO, "since": 4}}}},
    "link-main-none": {"at": MAIN_MAC},
    "link-many": {"at": MAIN_MAC, "seats": _BORROWED,
                  "macs": {PRO: {}, AIR: {"heard": 2 * HOUR, "state": "offline"}, MINI: {"heard": 60, "needs": 1}}},
    "link-main-alone": {"at": MAIN_MAC, "macs": {}},
    "link-update": {"at": MAIN_MAC, "version": "2.5.0", "seats": {"Beta": {"holder": PRO}},
                    "macs": {PRO: {"heard": 60, "state": "update_needed"}}},
    "link-unknown": {"at": MAIN_MAC, "macs": {PRO: {"heard": _SATURDAY, "state": "offline"},
                                              AIR: {"heard": 3 * HOUR, "state": "offline"}}, "seats": {
        "Beta": {"holder": MAIN_MAC, "move": {"to": PRO, "since": _SATURDAY}},
        "Codex spare": {"holder": MAIN_MAC, "move": {"to": AIR, "since": 3 * HOUR}}}},
    "link-pair-main": {"at": MAIN_MAC, "macs": {}, "invite": {
        "state": "code_needed", "expires_at": 540, "tries_left": 4, "joiner": PRO, "text": None}},
    # Two hours ago MacBook Pro also removed Mu from afar (§5.3): Mu is gone, with its sign-in. The history line is
    # the third, after the two accounts that wait (`_link_events` puts an hour between lines).
    "link-added": {"at": MAIN_MAC, "brought": _BROUGHT,
                   "alerts": [("removed_afar", 2 * HOUR + 120, None, {"mac": PRO, "label": "Mu"})]},
    "link-claimed": {"at": MAIN_MAC, "seats": {**_BORROWED, "Codex spare": {"holder": PRO}},
                     "notices": [("claimed", None, {"mac": PRO, "labels": ["Beta", "Codex spare"]})]},
    "link-relay-lost": {"at": MAIN_MAC, "seats": _BORROWED, "macs": {PRO: {"heard": 2400, "state": "offline"}},
                        "connection": "relay_lost",
                        "notices": [("relay_lost", None, {"main": MAIN_MAC, "deleted": False})]},
    "link-relay-deleted": {"at": MAIN_MAC, "seats": _BORROWED, "macs": {PRO: {"heard": 2400, "state": "offline"}},
                           "connection": "relay_lost",
                           "notices": [("relay_lost", None, {"main": MAIN_MAC, "deleted": True})]},
    "link-linked": {"seats": {"Beta": {"holder": PRO, "in_use": True, "returns_in": 720}},
                    "requests": [{"ref": short_ref("rq", "request-1"), "text": "Switch terminals to Epsilon", "since": -2,
                                  "late": False}]},
    "link-linked-attention": {
        "seats": {"Theta": {"holder": PRO, "returns_in": 1320}}, "differs": {("claude_cli", "Epsilon"): _SIGNED_OUT},
        "waiting": True, "main_notices": [("claimed", None, {"mac": PRO, "labels": ["Theta"]})]},
    "link-linked-none": {},
    "link-kept": {"seats": {"Beta": {"holder": PRO, "in_use": True, "kept": True},
                            "Codex spare": {"holder": PRO, "in_use": True, "recalled": True}},
                  "notices": [("recall", "codex", {"main": MAIN_MAC, "label": "Codex spare"})]},
    "link-offline": {"connection": "offline", "heard": 2 * HOUR, "seats": _BORROWED,
                     "here": {"Beta": ((3, 3000), (72, 511800))}, "notices": [("keeping", "claude_cli", {
                         "main": MAIN_MAC, "label": "Beta", "why": None, "reachable": False, "leave": "threshold",
                         "pays": False})], "alerts": [("swap_blocked", 600, "Beta", {
                             "main": MAIN_MAC, "label": "Beta", "why": None, "reachable": False, "leave": "threshold"})]},
    "link-pays": {"limits": _ALL_OUT, "seats": _BORROWED, "here": {"Beta": ((0, 4800), (12, 335400))}, "paid": True,
                  "notices": [("keeping", "claude_cli", {
                      "main": MAIN_MAC, "label": "Beta", "why": LEND_WHY["full"], "reachable": True, "leave": "out",
                      "pays": True})], "alerts": [(window, ago, "Beta", {
                          "main": MAIN_MAC, "label": "Beta", "why": LEND_WHY["full"], "reachable": True, "leave": leave,
                          "pays": pays}) for window, ago, leave, pays in (
                              ("swap_blocked", 300, "out", True), ("swap_blocked", 2400, "threshold", False))]},
    "link-deliver": {"connection": "offline", "heard": 2 * HOUR, "seats": _BORROWED,
                     "deliveries": [{"label": "Lambda", "provider": "claude_cli", "since": 480}],
                     "notices": [("deliver", "claude_cli", {"main": MAIN_MAC, "label": "Lambda"})]},
    "link-brought": {"brought": _BROUGHT},
    "link-swap": {"limits": {**_CLAUDE_CODE, "Beta": ((0, 13200), (88, 511800))},
                  "seats": {"Beta": {"holder": PRO, "move": {"to": MAIN_MAC, "since": 20}},
                            "Theta": {"holder": PRO, "in_use": True}},
                  "notices": [("swap", "claude_cli", {"main": MAIN_MAC, "old": "Beta", "new": "Theta"})]},
    "link-update-linked": {"connection": "update_needed", "heard": 360, "version": "2.5.0"},
    "link-merge": {"own": {"Alpha": {"in_use": True}, **dict.fromkeys(
        ("Beta", "Gamma", "Delta", "Epsilon", "Zeta", "Eta", "Theta", "Iota"), {}), "Kappa": {"spec": _SIGNED_OUT},
        "Codex main": {"in_use": True}, "Lambda": {}}, "seats": {"Kappa": {"holder": None}},
        "differs": {("claude_cli", "Kappa"): _SIGNED_OUT}, "macs": {PRO: {"review": True}}, "join": "done", "merge": {
            "Alpha": ("retired", "session"), "Kappa": ("signin", None), "Lambda": ("coming", None)}},
    "link-restored": {"own": {"Gamma": {"in_use": True}, "Zeta": {"spec": _SIGNED_OUT}}, "connection": "slowed",
                      "slowed_until": 43800,
                      "macs": {PRO: {"unusable": ("claude_cli",)}}, "notices": [
                          ("unusable", "claude_cli", {"from": MAIN_MAC, "to": PRO, "label": "Epsilon"}),
                          ("by_hand", "claude_cli", {"main": MAIN_MAC, "label": "Gamma", "outcome": "retired"}),
                          ("restored", None, {"mac": PRO, "labels": ["Delta"], "signin": ["Zeta"], "other": MAIN_MAC}),
                          ("budget", None, {"main": MAIN_MAC, "until": 43800})],
                      "alerts": [("restored", 1800, None, {"mac": PRO, "labels": ["Delta"], "other": MAIN_MAC})]},
    "link-keys-missing": {"connection": "keys_missing", "heard": 2400, "seats": _BORROWED,
                          "notices": [("keys_missing", None, {"mac": PRO, "waiting": False})]},
    # A MacBook that is not linked: about to be, no longer, or set up as a copy of another one.
    "link-pair-new": {"linked": False, "join": "show_code"},
    "link-pair-failed": {"linked": False, "join": "failed"},
    "link-removed": {"linked": False, "connection": "removed", "heard": 120,
                     "notices": [("removed", None, {"main": MAIN_MAC})]},
    "link-copied": {"linked": False, "at": AIR, "connection": "copied", "heard": None,
                    "notices": [("copied", None, {"mac": PRO, "signed_in": ["codex"]})]},
}

LINKED_MAC = {"heard": 20, "state": "ok", "needs": 0, "version": "2.4.0", "unusable": (), "review": False}

# The Main Mac's own state behind each scenario of a Linked Mac (example_state).
BEHIND = tuple(f"{name}/main" for name, world in _WORLDS.items()
               if world.get("at") != MAIN_MAC and world.get("linked", True))


def world_of(scenario):
    """A scenario of `_WORLDS` with what it leaves out, for the caller to change; of any other scenario the Main Mac,
    which isn't linked."""
    world = copy.deepcopy({
        "at": PRO, "linked": True, "macs": {PRO: {}}, "seats": {}, "own": {}, "differs": {}, "limits": None, "here": {},
        "connection": "ok", "heard": 3, "version": "2.4.0", "notices": [], "main_notices": [], "alerts": [],
        "deliveries": [], "requests": [], "invite": None, "join": None, "merge": None, "merge_state": "ready",
        "brought": {},
        "slowed_until": None, "unlinking": False, "carrier": "relay", "address": _RELAY, "waiting": False, "paid": False,
        **_WORLDS.get(scenario, {"linked": False, "at": MAIN_MAC})})
    if not world["linked"]:
        world.update(macs={}, connection=world["connection"].replace("ok", "off"))
    world["macs"] = {mac: {**LINKED_MAC, **said} for mac, said in world["macs"].items()}
    return world


def reachable(world):
    """Whether the Linked Mac of `world` can ask its Main Mac."""
    return world["connection"] in ("ok", "slowed")


def mac_id(name):
    """A made-up Mac's id: a hash of its name, so every scenario has each Mac the same way."""
    return hashlib.sha256(name.encode()).hexdigest()[:32]


def mac_ref(name):
    return short_ref("mac", mac_id(name))


def _here(aid):
    """The id the MacBook Pro has for an account the Main Mac knows as `aid`: each Mac has its own ids."""
    return f"mbp_{aid}"


def there(aid):
    """The Main Mac's id of an account this Mac knows as `aid`."""
    return aid.removeprefix("mbp_")


def move_ref(label, giver, to):
    return short_ref("mv", f"{label}/{giver}/{to}")


def _age(one, now):
    """How long ago a move or a delivery of a world began: `since` seconds, or at the time `began` in a demo."""
    return now - one["began"] if "began" in one else one["since"]


def seat_of(world, me, account):
    """Where the sign-in of `account` is, as the Mac `me` knows it (account_fields): what isn't in the world's "seats" is at
    home on the Main Mac, and a Linked Mac has its own ones besides. `account`: one of a state or a spec."""
    own = world["own"].get(account["label"]) if me != MAIN_MAC else None
    if own is not None:
        return {"holder": me, "in_use": own.get("in_use", False), "own": True}
    return world["seats"].get(account["label"]) or {"holder": MAIN_MAC, "in_use": account.get("active", False)}


def _stop(world, app):
    """Why the MacBook Pro gets nothing of this app now, whatever the account: a key of words.lend_block, or None."""
    return ("review" if world["merge"] and world["merge_state"] == "ready" else
            "update" if world["connection"] == "update_needed" else
            "unreachable" if not reachable(world) else "unusable" if app in world["macs"][PRO]["unusable"] else None)


def _to_update(world):
    """The Mac of `world` with the older AccountDeck while the two can't talk: the MacBook Pro runs 2.4.0."""
    def parts(version):
        return tuple(int(part) for part in version.split("."))
    return PRO if parts(world.get("version") or "2.4.0") > parts("2.4.0") else MAIN_MAC


def link_fields(world, me, account, now, *, minutes=DEFAULT_SETTINGS["link_return_minutes"]):
    """The fields of §8.2 of a Claude Code or Codex account in the state of the Mac `me` itself. For one a Linked Mac only
    shows, `account` is the Main Mac's: its state says whether it would be lent."""
    seat, app, brought = seat_of(world, me, account), account["provider"], brought_mark(world, account["label"], now)
    move, block = seat.get("move"), None
    if me != MAIN_MAC and seat["holder"] == MAIN_MAC and not move:
        waits = brought is not None and not brought["accepted"]
        block = words.lend_block(_stop(world, app) or ("accept" if waits and brought["mac"] != mac_ref(me) else None)
                                 or lend_block(account, now), app, MAIN_MAC, label=account["label"],
                                 mac=_to_update(world))
    told = {**seat, "returns_at": _at(now, seat.get("returns_in")),
            "move": move and {"to": move["to"], "unknown": _age(move, now) >= UNKNOWN_AFTER,
                              "forget": _age(move, now) >= FORGET_AFTER and seat["holder"] == me}}
    return {**account_fields(told, view=me, me=me, main=MAIN_MAC, now=now, minutes=minutes, reachable=reachable(world),
                             block=block), "brought": brought}


def brought_mark(world, label, now):
    """An account's `brought` (§8.2, §0A A21) as the world has it: null, or the Mac that added it, when, and whether the
    owner accepted it."""
    mark = world["brought"].get(label)
    return mark and {"mac": mac_ref(mark["mac"]), "at": now - _age(mark, now), "accepted": mark["accepted"]}


def waiting(world):
    """{label: its mark} of what a Linked Mac added that waits for the owner."""
    return {label: mark for label, mark in world["brought"].items() if not mark["accepted"]}


def _brought_rows(world):
    """The rows of the accounts a Linked Mac added that the design doesn't have. The e-mail is what the provider said,
    and only that (§0A A21 point 2)."""
    return [_design_account(mark["provider"], label, _LAMBDA, **({"email": None} if mark.get("email", True) is None else {}))
            for label, mark in world["brought"].items() if label not in _CLAUDE_CODE | _CODEX]


def _link_scenario(name, now):
    """The spec of a link scenario: the state of the Mac it is about, or with "/main" that of the Main Mac behind it."""
    name, _, behind = name.partition("/")
    world = world_of(name)
    if not world["linked"]:
        return _unlinked(name, world, now)
    if behind or world["at"] == MAIN_MAC:
        return _on_main(world, now)
    return _on_linked(world, now, _state(f"{name}/main", now))


def _on_main(world, now):
    """The Main Mac's accounts and its link. A sign-in that is on another Mac, or on its way, is frozen here (owner
    "moved"), as every build since 2.0 sees it; its readings are those the other Mac reports."""
    rows, here = _design(world["limits"], differs=world["differs"]) + _brought_rows(world), world["at"] == MAIN_MAC
    silent = world["heard"] if not here and world["heard"] > 60 else 0        # since when its deck is the last one
    for row in rows:
        row["checked"] -= silent
    for row in (row for row in rows if row["provider"] in LINK_PROVIDERS):
        seat = seat_of(world, MAIN_MAC, row)
        row["link"] = link_fields(world, MAIN_MAC, row, now)
        if row["label"] in waiting(world):  # nothing goes to it before the owner accepts it (§0A A18 point 1 a)
            row.update(switchable=False, apart=("not accepted yet", "left"))
        away = (("needs sign-in", "signin") if seat["holder"] is None else
                (f"on {seat['holder']}", "away") if seat["holder"] != MAIN_MAC else
                (f"moving to {seat['move']['to']}", "away") if seat.get("move") else None)
        if away:
            row.update(active=False, owner="moved", switchable=False, apart=away)
    ids = {(row["provider"], row["label"]): row["id"] for row in rows}
    block, banners = main_scene(world, now, ids)
    named = {row["label"]: row["email"] for row in rows}
    told = _main_alerts(world, now, ids, named) if here else []
    events = [f"{seat['holder']} is using {label}." for label, seat in world["seats"].items()
              if seat.get("in_use") and seat["holder"] != MAIN_MAC] + [
        words.added(mark["mac"], named[label]) for label, mark in waiting(world).items()] + [
        words.did("remove", args["mac"], label=args["label"]) for window, _ago, _label, args in world["alerts"]
        if here and window == "removed_afar"] + [
        line for label, mark in world["brought"].items() if mark["accepted"]
        for line in (words.accepted(named[label], mark["mac"]), words.added(mark["mac"], named[label]))] + [
        f"Linked {mac}." for mac in world["macs"]]
    return {"accounts": rows, "link": block, "antigravity": _design_agy(now), "version": world["version"],
            "steady": True, "settings": {"cli_order": "most_room"}, "events": _link_events(events, now),
            "silent": silent, "pending": _waiting_for_claude(now) if world["waiting"] else None, "banners": banners,
            "alerts": told}


def _main_alerts(world, now, ids, named):
    """The alerts of the Main Mac you sit at, newest first: `added` for each account a Linked Mac added that waits, as
    the alert engine raises it from the state (`_Run.afar`; the running demo leaves these to it), and the world's
    `alerts` (`removed_afar` as the service tells it). (window, how long ago, the label of its account or None, its
    words' arguments with `provider` when it isn't Claude Code), as in `_on_linked`."""
    told = sorted([("added", mark["since"], label, {"provider": mark["provider"], "mac": mark["mac"], "main": MAIN_MAC,
                                                     "email": named[label], "accepted": False})
                   for label, mark in waiting(world).items()] + world["alerts"], key=lambda one: one[1])
    return [_link_alert(len(told) - index, window, now - ago,
                        label and ids[(args.get("provider", "claude_cli"), label)], args)
            for index, (window, ago, label, args) in enumerate(told)]


def main_scene(world, now, ids):
    """(the Main Mac's link block, the link's banners). `ids`: {(app, label): id} of the accounts of its state."""
    here = world["at"] == MAIN_MAC
    block = _link_block(world, now, MAIN_MAC, ids)
    if (invite := world["invite"]) is not None:
        ends = invite["ends"] if "ends" in invite else now + invite["expires_at"]
        block["invite"] = {"expires_at": ends, **{key: invite[key] for key in ("state", "tries_left", "joiner", "text")}}
    _tell(block, world, world["connection"] if here else "ok", now, macs=world["macs"])
    block["notice"] = _link_notices(world["notices" if here else "main_notices"], block, ids, now)
    gaps = [mac for mac, said in world["macs"].items() if said["state"] == "update_needed"]
    unknown = [(label, seat["move"]["to"]) for label, seat in world["seats"].items()
               if seat.get("move") and seat["holder"] == MAIN_MAC and _age(seat["move"], now) >= UNKNOWN_AFTER]
    return block, [_banner("link_update", *words.update_gap(mac, world["macs"][mac]["version"], MAIN_MAC,
                                                            world["version"])) for mac in gaps] + [
        _banner("link_unknown", *words.unconfirmed(label, mac)) for label, mac in unknown]


def _on_linked(world, now, theirs):
    """The MacBook Pro's own state: the accounts of the Main Mac's deck beside what it has itself, and the link. `theirs`
    is the Main Mac's finished state, which says what it would lend."""
    studio, own, rows = {a["id"]: a for a in theirs["accounts"]}, world["own"], []
    for row in _design(world["limits"], differs=world["differs"]) + _brought_rows(world):
        app, label = row["provider"], row["label"]
        if app not in LINK_PROVIDERS:
            continue
        seat = seat_of(world, PRO, studio[row["id"]])
        if seat["holder"] == PRO and not seat.get("move"):
            row = _design_account(app, label, world["here"].get(label, (_CLAUDE_CODE | _CODEX)[label]),
                                  active=seat.get("in_use", False), **own.get(label, {}).get("spec", {}))
            row.update(id=_here(row["id"]), link=link_fields(world, PRO, row, now),
                       **({} if label in own else {"apart": (f"from {MAIN_MAC}", "away")}))
            if world["paid"] and row["active"]:
                row["credits"] = _PAID
        else:
            row.update(active=False, switchable=False, remote=True, credential={**row["credential"], "state": "fresh"}
                       if row["credential"].get("state") == "live" else row["credential"],
                       link=link_fields(world, PRO, studio[row["id"]], now))
            if world["heard"] > 60:
                row["checked"] -= world["heard"]            # nobody has told this Mac anything newer
        row["resets_blocked"] = resets.FROM_MAIN.format(main=MAIN_MAC)      # for everything on the Main Mac's list
        rows.append(row)
    for label in own:
        if label not in _CLAUDE_CODE | _CODEX:
            row = _design_account("claude_cli", label, _LAMBDA)
            rows.append({**row, "id": _here(row["id"]), "link": link_fields(world, PRO, row, now)})
    ids = {(row["provider"], row["label"]): row["id"] for row in rows}
    rows += [{**row, "id": _here(row["id"])} for row in _design() if row["provider"] == "claude" and row["label"] != "Gamma"]
    block, banners = linked_scene(world, now, ids, theirs, [there(aid) for aid in ids.values() if aid != there(aid)])
    return {"accounts": rows, "link": block, "antigravity": _design_agy(now, second=False), "version": "2.4.0",
            "settings": {"cli_order": "most_room"}, "events": _link_events([f"Linked this Mac to {MAIN_MAC}."], now),
            "banners": banners, "update_to": world["version"] if world["connection"] == "update_needed" else None,
            "alerts": [_link_alert(5 - index, window, now - ago, label and ids[("claude_cli", label)], args)
                       for index, (window, ago, label, args) in enumerate(world["alerts"])],
            "codex_running": _codex_running(now, any(row["provider"] == "codex" and row["active"] for row in rows))}


def linked_scene(world, now, ids, theirs, held):
    """(the MacBook Pro's link block, the link's banners). `ids`: {(app, label): id} of the Claude Code and Codex accounts
    of its state, `theirs`: the Main Mac's finished state, `held`: the Main Mac's ids of the accounts this Mac has."""
    state, heard = world["connection"], world["heard"]
    block = _link_block(world, now, PRO, ids)
    _tell(block, world, state, now, heard=heard)
    block.update(
        deck={"at": now - heard, "age_text": words.deck_age(heard)}, remote_actions=reachable(world),
        main={"name": MAIN_MAC, "ref": mac_ref(MAIN_MAC), "kind": _KINDS[MAIN_MAC], "providers": {
            app: {"active_label": next((a["label"] for a in theirs["accounts"] if a["provider"] == app and a["active"]), None),
                  "switching": theirs["providers"][app]["switching"]} for app in LINK_PROVIDERS}},
        requests=[{**request, "since": now + request["since"]} for request in world["requests"]],
        lend={app: _offer(_stop(world, app), app, theirs, held, now, to=mac_ref(PRO), mac=_to_update(world))
              for app in LINK_PROVIDERS},
        notice=_link_notices(world["notices"], block, ids, now),
        slowed_until=_at(now, world["slowed_until"]))
    if world["join"] is not None:
        block["join"] = _join(world["join"])
    if world["merge"]:
        rows = [(app, label) for app, label in ids if label in world["own"]]
        block["merge"] = {"state": world["merge_state"], "deck": {app: sum(a["provider"] == app for a in theirs["accounts"])
                                                     for app in LINK_PROVIDERS},
                          "rows": [_merge_row(world, app, label, ids[(app, label)]) for app, label in rows]}
    banners = []
    if state == "offline":
        banners = [_banner("link_offline", *words.offline(MAIN_MAC, PRO, heard), actions=["link-retry"])]
    elif state == "update_needed":
        banners = [_banner("link_update", *words.update_gap(PRO, "2.4.0", MAIN_MAC, world["version"]))]
    return block, banners


def unlinked_scene(world, now):
    """The link block of a Mac that isn't linked."""
    me, state = world["at"], world["connection"]
    block = standalone_state(me, return_minutes=None, auto_borrow=None, accept_new=None, kind=_KINDS[me],
                             join=_join(world["join"]),
                             ref=None if state == "copied" or state == "off" and not world["join"] else mac_ref(me))
    if state != "off":
        block["connection"].update(
            state=state, level=words.CONNECTION_LEVELS[state], heard_at=None if world["heard"] is None else now - world["heard"],
            text=words.connection(state, role="standalone", main=MAIN_MAC, copied_from=PRO))
    block["notice"] = _link_notices(world["notices"], block, {}, now)
    return block


def _join(state):
    """link.join, as pairing.py has it on the Mac that joins."""
    code, text, main = {None: (None, None, None), "waiting": (None, pairing.WAITING, MAIN_MAC),
                        "show_code": (PAIRING_CODE, pairing.ENTER_CODE, MAIN_MAC), "done": (None, pairing.DONE, MAIN_MAC),
                        "failed": (None, pairing.NOT_PROVEN, None)}[state]
    return state and {"state": state, "code": code, "text": text.format(main=main), "main": main}


_PAID = [{"label": "Usage credits", "enabled": True, "used": 420, "limit": 5000, "balance": None,
          "unit": "minor currency units", "exponent": 2, "currency": "USD", "percent": 8.4}]


def _merge_row(world, app, label, account):
    outcome, waits = world["merge"].get(label, ("retired", None))
    return {"account": account, "label": label, "provider": app, "outcome": outcome, "waits": waits is not None,
            "text": words.merge_row(outcome, label, app, MAIN_MAC, waits=waits), "changed": False}


def _offer(stop, app, theirs, held, now, *, to, mac=None):
    """link.lend of one app: what the Main Mac would give the Mac `to` (its ref), or why it gives none (cli_policy, as
    the deck has it). An account that waits for the owner goes only to the Mac that brought it."""
    if stop:
        return {"pick": None, "why": words.lend_block(stop, app, MAIN_MAC, mac=mac)}
    pick, why = lend_pick(app, theirs["accounts"], theirs["settings"], now, has=held, to=to)
    return {"pick": pick, "why": why and LEND_WHY[why].format(main=MAIN_MAC)}


def _tell(block, world, state, now, *, heard=None, macs=None):
    """link.connection of a linked Mac: `macs` on the Main Mac, whose newest word from one of them it carries."""
    if macs is not None:
        heard = min((mac["heard"] for mac in macs.values()), default=None)
    block["connection"] = {
        "state": state, "level": words.CONNECTION_LEVELS[state], "heard_at": None if heard is None else now - heard,
        "carrier": world["carrier"], "text": words.connection(state, role=block["role"], carrier=world["carrier"],
                                                              main=MAIN_MAC, macs=list(macs or ()), heard=heard)}


def _link_block(world, now, me, ids):
    """What the link block of both kinds of Mac has in common. `ids`: {(app, label): id} of the state it stands in."""
    role = "main" if me == MAIN_MAC else "linked"
    block = standalone_state(me, return_minutes=None, auto_borrow=None, accept_new=None, ref=mac_ref(me),
                             kind=_KINDS[me])
    block.update(role=role, poll_ms=POLL_MS_LINKED if role == "linked" else POLL_MS,
                 setup={"state": "unlinking" if world["unlinking"] and role == "linked" else role, "carrier": world["carrier"],
                        "carrier_text": words.CARRIER[world["carrier"]], "address": world["address"], "put_away": None})
    block["view"]["role"] = role

    def app(label):
        return "codex" if label in _CODEX else "claude_cli"

    for mac in (MAIN_MAC, *world["macs"]):
        said, this = world["macs"].get(mac), mac == me
        if said is None:                    # the Main Mac
            state = {"update_needed": "update_needed"}.get(world["connection"], "ok" if reachable(world) else "offline")
            said = {"heard": world["heard"], "state": state, "version": world["version"], "needs": None, "unusable": (),
                    "review": False}
        state, older = "ok" if this else said["state"], said["version"] < (world["version"] if role == "main" else "2.4.0")
        tries = ["lend_again"] if said["unusable"] and (this or role == "main") else []
        block["macs"].append({
            "ref": mac_ref(mac), "name": mac, "role": "main" if mac == MAIN_MAC else "linked", "this": this,
            "kind": _KINDS[mac], "version": said["version"], "state": state, "heard_at": None if this else now - said["heard"],
            "text": words.mac(mac, this=this, state=state, heard=said["heard"], older=older), "in_use": mac == world["at"],
            "needs": said["needs"] if role == "main" else None, "unusable": list(said["unusable"]), "review": said["review"],
            "holds": [{"account": ids.get((app(label), label)), "provider": app(label), "in_use": seat.get("in_use", False),
                       "kept": seat.get("kept", False)} for label, seat in world["seats"].items()
                      if mac != MAIN_MAC and seat["holder"] == mac and not seat.get("move")],
            "actions": (["remove"] if role == "main" and mac != MAIN_MAC else []) + tries})
    for label, seat in world["seats"].items():
        if seat.get("move") and me in (MAIN_MAC, seat["holder"], seat["move"]["to"]):
            block["moves"].append(_move(now, app(label), label, seat["holder"], seat["move"], ids, me))
    if role == "linked":
        block["moves"] += [_move(now, new["provider"], new["label"], me, {"to": MAIN_MAC, **new}, ids, me, kind="deliver")
                           for new in world["deliveries"]]
    return block


def _move(now, app, label, giver, move, ids, me, *, kind=None):
    to, since = move["to"], _age(move, now)
    unknown = since >= UNKNOWN_AFTER
    return {"ref": move_ref(label, giver, to), "kind": kind or ("return" if to == MAIN_MAC else "lend"),
            "account": ids.get((app, label)), "label": label, "provider": app, "from": mac_ref(giver), "to": mac_ref(to),
            "state": "unknown" if unknown else "moving", "since": now - since,
            "text": words.waiting_for(to) if unknown else words.moving(to, back=to == MAIN_MAC),
            "actions": ["forget"] if since >= FORGET_AFTER and giver == me else []}


def _link_notices(told, block, ids, now):
    rows = []
    for kind, app, args in told:
        args = {**args, **({"until": now + args["until"]} if "until" in args else {})}
        rows.append(words.notice(kind, role=block["role"], me=block["this_mac"]["name"], now=now, provider=app, tz=_UTC,
                                 account=ids.get((app, args.get("label", args.get("new")))), **args))
    return sorted(rows, key=lambda notice: needs.LEVELS.index(notice["level"]))


def _link_alert(number, window, at, account, args):
    return {"id": f"al_{number}", **link_alert(window, at, account=account, **args), "snoozed_until": None,
            "dismissed": False}


def _link_events(messages, now):
    return [{"id": 94 - index, "at": now - 120 - index * HOUR, "kind": "link", "message": message}
            for index, message in enumerate(messages)]


def _unlinked(name, world, now):
    """The MacBook of a scenario in which it has no link."""
    spec = {"accounts": _design(), "link": unlinked_scene(world, now), "events": [],
            "antigravity": _design_agy(now, second=name.startswith("link-pair")),
            "settings": {"cli_order": "most_room"}, "version": "2.4.0", "steady": name != "link-copied"}
    desktop = [row for row in spec["accounts"] if row["provider"] == "claude" and row["label"] != "Gamma"]
    if name == "link-removed":              # what it held stays, and is its own now
        spec["accounts"] = [_design_account("claude_cli", "Beta", _CLAUDE_CODE["Beta"], active=True), *desktop]
        spec["events"] = _link_events([f"{MAIN_MAC} removed this Mac from the link."], now)
    elif name == "link-copied":
        # Alpha, Beta and Codex main came along and are off; Theta was added here since and works. Codex ran while
        # AccountDeck started, so it is still signed in.
        off = {"owner": "moved", "switchable": False, "link": {**account_defaults(), "place_text": words.copied(PRO)}}
        spec["accounts"] = [
            *(_design_account("claude_cli", label, _CLAUDE_CODE[label], **off) for label in ("Alpha", "Beta")),
            _design_account("claude_cli", "Theta", _CLAUDE_CODE["Theta"], active=True),
            _design_account("codex", "Codex main", _CODEX["Codex main"], active=True, **off), *desktop]
        spec["alerts"] = [_link_alert(3, "copied", now - 900, None, world["notices"][0][2])]
    if not any(row["provider"] == "codex" and row.get("active") for row in spec["accounts"]):
        spec["codex_running"] = _codex_running(now, consumers=False)
    return spec


_DECK_BANNERS = ("outage", "degraded", "recovery", "paused", "self_protect")      # what a deck brings of them (§5.1)


def main_view(theirs, own, ids):
    """The Main Mac's view as a Linked Mac answers it (SPEC §5.2): the Main Mac's own state `theirs`, as its deck brings
    it, with what stays this Mac's from `own`, this Mac's own state. `ids` has the Main Mac's id for each account this
    Mac has itself (None where the Main Mac has no such account): an id in the link block is always one of its state.
    Counts what needs the owner there, too, in both states."""
    view = {key: copy.deepcopy(theirs[key]) for key in (
        "app", "now", "ready", "providers", "accounts", "now_band", "resetting_soon", "pending", "report", "recovery",
        "alerts", "events")}
    for account in view["accounts"]:
        account.update(remote=True, link_actions=[], lend_block=None)
    view["providers"]["claude_cli"]["enrollment"] = copy.deepcopy(own["providers"]["claude_cli"]["enrollment"])
    link = copy.deepcopy(own["link"])
    link["view"] = {"ref": link["main"]["ref"], "name": link["main"]["name"], "this": False, "role": "main"}
    named = [*link["moves"], *link["notice"], *(link["merge"] or {"rows": []})["rows"],
             *(held for mac in link["macs"] for held in mac["holds"])]
    for row in named:
        row["account"] = ids.get(row["account"], row["account"])
    ours = [b for b in own["banners"] if b["kind"] in ("demo", "safe_mode") or b["kind"].startswith("link_")]
    view.update({key: copy.deepcopy(own[key]) for key in ("version", "rev", "mode", "safe_mode", "settings", "platform")},
                link=link, read_only=False, notices=[], sessions=[], setup={}, cwd="", last_manifest=None,
                login=own["login"] if (own["login"] or {}).get("provider") == "codex" else None,
                banners=[*copy.deepcopy(ours), *(b for b in copy.deepcopy(theirs["banners"]) if b["kind"] in _DECK_BANNERS)],
                needs=needs.join(theirs["needs"], link, now=theirs["now"], mine=own["needs"]))
    for block in (link, own["link"]):
        block["macs"][0]["needs"] = view["needs"]["count"]
    return view


def example_state(scenario, now=BASE_NOW, mac=None):
    """The /api/state payload for one of ``SCENARIOS`` at ``now`` (clock copy in UTC). ``mac`` is the `ref` of the Mac it
    is asked about: this Mac's own (or None), or on a Linked Mac the Main Mac's, for its view (SPEC §5.2). With "/main"
    after its name a Linked Mac's scenario is the Main Mac's own state behind it, which that view is made from."""
    name, _, behind = scenario.partition("/")
    if name not in SCENARIOS or (behind and scenario not in BEHIND):
        raise KeyError(f"Unknown scenario {scenario!r}; choose one of {', '.join(SCENARIOS)}")
    own, view = _state(scenario, now), None
    link = own["link"]
    if link["role"] == "linked":
        theirs = _state(f"{name}/main", now)
        known = {a["id"] for a in theirs["accounts"]}
        view = main_view(theirs, own, {a["id"]: there(a["id"]) if there(a["id"]) in known else None
                                       for a in own["accounts"] if not a["remote"]})
    if mac in (None, link["this_mac"]["ref"]):
        return own
    if view is None or mac != link["main"]["ref"]:
        raise KeyError(f"{scenario!r} has no state of the Mac {mac!r}")
    return view


def _state(scenario, now):
    """A scenario's state of the Mac it is about. On a Linked Mac the Main Mac's count in `link.macs` is still missing: it
    comes with its view (`main_view`)."""
    tz = _UTC
    spec = _scenario(scenario, now)
    settings = copy.deepcopy({**DEFAULT_SETTINGS, **spec.get("settings", {})})    # callers may edit the payload
    pinned = settings["pinned_model"]
    accounts = [_account(a, now, pinned, tz, index) for index, a in enumerate(spec["accounts"])]
    for account, source in zip(accounts, spec["accounts"], strict=True):
        account.update({**account_defaults(), **(source.get("link") or {})})
        if account["provider"] == "claude_cli":
            account.update(excluded=source.get("excluded", False), health=source.get("health", "ok"), live_expired=False,
                           login_ends_at=_at(now, source.get("login_ends", 20 * 86400)))
    status = {p: spec.get("status", {}).get(p) or _status(p, now) for p in ACCOUNT_PROVIDERS}
    best = {}
    for provider in ACCOUNT_PROVIDERS:          # never Antigravity: nothing recommends its accounts
        best[provider], ranked = rules.recommend(provider, accounts, pinned, now, tz)
        for rank, account in enumerate(ranked, 1):
            account["rank"], account["score"] = rank, round(rules.headroom(account, pinned) / 100, 2)
        if best[provider]["state"] in ("ok", "unknown") and best[provider]["account"] is not None:
            next(a for a in accounts if a["id"] == best[provider]["account"])["recommended"] = True
    strip = rules.strip(accounts, now)
    pending = spec.get("pending")
    switching = {p: pending is not None and pending["provider"] == p for p in PROVIDERS}
    version = spec.get("version", "2.0.0")
    active = {p: next((a["id"] for a in accounts if a["provider"] == p and a["active"]), None) for p in ACCOUNT_PROVIDERS}
    agy = dict(spec.get("antigravity", {}))       # a scenario's Antigravity parts (antigravity_block)
    if spec.get("status", {}).get("antigravity") is not None:
        agy.setdefault("status", spec["status"]["antigravity"])
    apart = {a["id"]: a["apart"] for a in spec["accounts"] if a.get("apart")}
    # What a Main Mac that can't be reached said of itself in its last deck stays as it was then.
    then = now - spec.get("silent", 0)
    state = {
        "app": "accountdeck2", "version": version, "rev": 4812, "now": now,
        "mode": spec.get("mode", "live"), "safe_mode": spec.get("safe_mode", False), "ready": spec.get("ready", True),
        "read_only": spec.get("read_only", False), "settings": settings,
        "providers": {
            "claude": {"status": status["claude"], "active": active["claude"],
                       "running": spec.get("claude_running") or _claude_running(now), "switching": switching["claude"],
                       "paused": settings["refresh_paused"] or switching["claude"], "data_folder": "Application Support",
                       "folder_warning": None},
            "codex": {"status": status["codex"], "active": active["codex"],
                      "running": spec.get("codex_running") or _codex_running(now), "switching": switching["codex"],
                      "paused": settings["refresh_paused"] or switching["codex"]},
            "claude_cli": {"status": status["claude_cli"], "active": active["claude_cli"], "running": {"checked": now},
                           "switching": switching["claude_cli"], "paused": settings["refresh_paused"],
                           "autoswitch": terminal_autoswitch(accounts, settings, then,
                               {"last": {"from": "cli_alpha", "to": "cli_beta", "at": now - 120, "kind": "threshold",
                                "reason": AUTO_REASON, "undo_until": now + 480}} if scenario in ("terminal", "resets-soon")
                               else None, apart=apart),
                           "enrollment": {"phase": "idle", "message": ""}, "readonly_reason": None,
                           "runway": terminal_runway(accounts, settings, then, scenario, steady=spec.get("steady", False)),
                           "watch": terminal_watch(now, scenario), "usage_shape": spec.get("usage_shape"),
                           "signin_due": signin_due(accounts, now), "pool": terminal_pool(accounts, now)},
            "antigravity": antigravity_block(now, switching=switching["antigravity"],
                                             paused=settings["refresh_paused"] or switching["antigravity"], **agy),
        },
        "accounts": accounts,
        "now_band": {"next_reset": rules.next_reset(accounts, strip, now), "best": best, "attention": rules.attention(accounts, now, tz)},
        "resetting_soon": strip,
        "pending": pending, "report": spec.get("report"), "login": None,
        "recovery": spec.get("recovery") or {"pending": False, "count": 0, "provider": None, "from": None, "to": None},
        "notices": spec.get("notices", []),
        "alerts": [{**alert, "provider": None if alert["account"] else provider_of(alert)} for alert in spec.get("alerts", [])],
        "banners": spec.get("banners", []),
        "setup": {"message": "Your settings stay shared.", "note": "Hosted connections are account-specific.", "groups": []},
        "sessions": [], "cwd": settings["cwd"], "events": spec.get("events", []),
        "last_manifest": spec.get("last_manifest"), "platform": platform_block(),
        "health": doctor_report(scenario, now), "build": {"commit": "c58fa73", "dirty": False, "installed_at": now - 86400},
        "service": {"watchdog": {"state": "watching", "tick_age_s": 2.1, "restarts_last_hour": 0, "reads_stuck": 0, "last": None},
                    "db": {"quick_check": {"result": "ok", "at": now - 3600, "ms": 26},
                           "last_backup": {"at": now - 3600, "bytes": 7_100_000}, "backups": 7, "restored_from": None}},
        "update": update_block(scenario, version, now, mode=spec.get("mode", "live"), latest=spec.get("update_to")),
        "link": {**(spec.get("link") or standalone_state(MAIN_MAC, return_minutes=None, auto_borrow=None,
                                                          accept_new=None, kind="desktop")),
                 "return_minutes": settings["link_return_minutes"], "auto_borrow": settings["link_auto_borrow"],
                 # the Main Mac's own; on a Linked Mac the deck's, which in these worlds is the default as well
                 "accept_new": DEFAULT_SETTINGS["link_accept_new"] if (spec.get("link") or {}).get("role") == "linked"
                 else settings["link_accept_new"]},
    }
    state["needs"] = needs.build(state, now=then)      # a Main Mac unheard since: its list as its last deck had it
    for mac in state["link"]["macs"]:
        if mac["this"]:
            mac["needs"] = state["needs"]["count"]
    return state


def next_release(version):
    """The release after `version` in the examples: its next minor version (2.2.0 -> 2.3.0)."""
    major, minor = updates.parse_version(version)[:2]
    return f"{major}.{minor + 1}.0"


def update_block(scenario, version, now, *, mode="live", latest=None):
    """`update` of a scenario, as updates.view makes it: the demo does not check, `loading` has not checked yet,
    `update-available` offers the next minor release (another one the release `latest`), and every other one is up to
    date, checked a few minutes ago (a check runs every 5 minutes)."""
    if mode == "demo":
        return updates.view(updates.load_memory(None), current=version, enabled=True, reason=updates.DEMO)
    memory = updates.load_memory({"checked_at": now - 180, "tried_at": now - 180, "latest": version})
    if scenario == "loading":
        memory = updates.load_memory(None)
    elif scenario == "update-available" or latest:
        memory.update(latest=latest or next_release(version))
    return updates.view(memory, current=version, enabled=True, reason=None)


def doctor_report(scenario, now):
    """`state.health` as doctor.run makes it: none yet while loading, a fail where the scenario has a dead active login."""
    if scenario == "loading":
        return None
    checks = [("service.running", "ok", "AccountDeck 2.1.0 (c58fa73, installed 2026-11-02 18:40) answers on port 53157.", None),
              ("service.ticks", "ok", "Its ticks are moving: the last one finished 3 s ago.", None),
              ("db", "ok", "The database (70 MB, schema 2) passes its integrity check.", None),
              ("cc.binary", "ok", "Claude Code 2.1.312 is installed.", None),
              ("cc.config", "ok", "~/.claude.json has oauthAccount with the keys AccountDeck reads.", None),
              ("account.cli_alpha", "ok", "Alpha (in use): reads ok, last reading 3m ago, login ends Nov 28.", None),
              ("accounts.autoswitch", "ok", "Terminals use Alpha; auto-switch is on; 2 accounts could take over now: Beta, Gamma.", None),
              ("machine.disk", "ok", "412.0 GB of disk space is free.", None)]
    if scenario == "needs-signin":
        checks[5] = ("account.cli_alpha", "fail", "Alpha (in use): reads failing, last reading 3h ago, login ended Nov 2, needs sign-in.",
                     "Choose Sign In Again for Alpha in AccountDeck.")
        checks[6] = ("accounts.autoswitch", "warn", "Terminals use Alpha; auto-switch is on, but no account could take over now "
                     "(Beta: needs sign-in).", "Sign in again or add a terminal account.")
    return {"ok": not any(check[1] == "fail" for check in checks), "at": now - 120,
            "checks": [dict(zip(("id", "level", "text", "action"), check, strict=True)) for check in checks]}


# ---- SwitchPlan fixtures (PLAN §3.4) ----

def terminal_autoswitch(accounts, settings, now, history=None, *, apart=None):
    """`providers.claude_cli.autoswitch` as cli_auto.state makes it. `apart`: {account id: (why auto-switch can't go there,
    its kind in cli_policy.WHY)} for what is the link's to move (cli_auto._apart)."""
    apart = apart or {}
    rows = [a for a in accounts if a["provider"] == "claude_cli" and not a["remote"]]      # the ones this Mac holds
    borrowed = any(a["active"] and a["id"] in apart for a in rows)
    others = (f"{MAIN_MAC} picks the next account", "away") if borrowed else None
    rows = [{**a, "apart": apart.get(a["id"], others)} for a in rows]
    result = evaluate(rows, settings, history or {}, now)
    return {"enabled": settings["cli_autoswitch"], "threshold": settings["cli_threshold"],
            "order_mode": settings["cli_order"], "early_switch": settings["cli_early_switch"],
            "next_up": result["next_up"], "last": (history or {}).get("last"),
            "hold": None if result["leave"] and borrowed else result["hold"],
            "previews": {mode: evaluate(rows, {**settings, "cli_order": mode}, history or {}, now)["next_up"]
                         for mode in ("soonest_reset", "most_room", "manual")}}




def _signature(pairs):
    return "sha256:" + hashlib.sha256(json.dumps(sorted(pairs)).encode()).hexdigest()


def example_plan(name, now=BASE_NOW):
    """The SwitchPlan fixture ``plan-<name>`` (one of ``PLANS``) at ``now``."""
    if name not in PLANS:
        raise KeyError(f"Unknown plan {name!r}; choose one of {', '.join(PLANS)}")
    state = example_state("typical", now)
    accounts = {a["id"]: a for a in state["accounts"]}
    alpha, delta = accounts["acc_1"], accounts["acc_4"]
    sessions = [{k: s[k] for k in ("pid", "name", "status", "since")} for s in state["providers"]["claude"]["running"]["sessions"]]
    dormant = {"code": "dormant", "message": "Delta has not been opened for 24 days; its sign-in may have expired."}
    will = ["Close Claude (2 Code sessions will end)", "Save the current sign-in", "Restore Delta's sign-in",
            "Carry over your local Code session list", "Reopen Claude and check the sign-in"]
    plan = {
        "plan_id": "pl_" + hashlib.sha256(name.encode()).hexdigest()[:32], "expires": now + 120,
        "provider": "claude", "purpose": "switch", "target": rules.plan_target(delta), "current": rules.plan_current(alpha),
        "headroom": {"now": rules.headroom_line(alpha, now), "after": rules.headroom_line(delta, now)},
        "running": {"desktop": True, "sessions": sessions, "busy": 1, "unknown": 0, "foreign_claude": 1, "codex_consumers": []},
        "process_set": [[37408, 133812345678901234], [4464, 133812345680000000], [784, 133812345681000000]],
        "signature": "", "blockers": [],
        "warnings": [{"code": "busy", "message": '1 Code session is working: "Refactor billing".'},
                     {"code": "foreign", "message": "1 Claude Code process outside Claude Desktop stays untouched."}, dormant],
        "tip": None, "will": will, "preserved": list(rules.PRESERVED),
        "account_bound": ["Hosted connectors (may ask you to sign in once on Delta)",
                          "Claude in Chrome pairing and Remote Control"],
        "invisible": "Cowork and Chat activity cannot be detected.", "stop_tier": "managed",
        "confirmation_required": True, "idle": False, "remember_available": False, "default_button": "idle",
        "saves_outgoing": False,
    }
    if name == "idle":
        plan["running"].update(sessions=[s for s in sessions if s["status"] == "idle"], busy=0, foreign_claude=0)
        plan["process_set"] = [[37408, 133812345678901234], [784, 133812345681000000]]
        plan["warnings"] = [dormant]
        plan["will"][0] = "Close Claude (1 Code session will end)"
        plan.update(idle=True, remember_available=True, default_button="now")
    elif name == "blocked":
        plan["blockers"] = [{"code": "recovery", "message": "Finish the pending recovery first."}]
    elif name in ("quit", "add"):
        plan.update(purpose=name, target=None, headroom=None, account_bound=[])
        plan["will"] = (["Close Claude (2 Code sessions will end)"] if name == "quit" else
                        ["Close Claude (2 Code sessions will end)", "Save the current sign-in",
                         "Open Claude's sign-in screen", "Save the new account after you sign in"])
        plan["warnings"] = plan["warnings"][:2]
    elif name == "codex-consumers":
        target = _account(_codex("acc_7", "Codex spare", [_w("five_hour", 10, 4000), _w("seven_day", 25, 300000)],
                                 checked=-400), now, "", _UTC, 6)
        main = accounts["acc_6"]
        consumers = [{"pid": 9001, "kind": "tui", "started": now - 3600, "parent": "Terminal"},
                     {"pid": 9100, "kind": "app_server_child", "started": now - 600, "parent": "Code"}]
        plan.update(
            provider="codex", target=rules.plan_target(target), current=rules.plan_current(main),
            headroom={"now": rules.headroom_line(main, now), "after": rules.headroom_line(target, now)},
            running={"desktop": False, "sessions": [], "busy": 0, "unknown": 0, "foreign_claude": 0,
                     "codex_consumers": consumers},
            process_set=[[9001, 133812300000000000], [9100, 133812340000000000]],
            warnings=[{"code": "consumers",
                       "message": "2 Codex sessions are open. Wait for them to finish or end them one at a time."}],
            will=["Wait for Codex sessions to finish", "Stop Codex's background service", "Save the current sign-in",
                  "Restore Codex spare's sign-in", "Start Codex's background service again"],
            preserved=["Shared Codex settings, MCP servers and sessions"],
            account_bound=["ChatGPT-linked apps and connectors"], invisible=None, stop_tier="manual")
    plan["signature"] = _signature(plan["process_set"])
    return plan


# ---- fixtures and CLI ----

def write_fixtures(directory=FIXTURE_DIR):
    """Writes state-<scenario>.json and plan-<name>.json into ``directory``; returns the paths."""
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for prefix, names, build in (("state", SCENARIOS, example_state), ("plan", PLANS, example_plan)):
        for name in names:
            path = target / f"{prefix}-{name}.json"
            path.write_text(json.dumps(build(name), indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
            written.append(path)
    return written


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m accountdeck.fixtures",
                                     description="Print an example /api/state payload or regenerate the contract fixtures.")
    parser.add_argument("scenario", nargs="?", default="typical", choices=list(SCENARIOS))
    parser.add_argument("--plan", choices=list(PLANS), help="print a SwitchPlan fixture instead")
    parser.add_argument("--mac", metavar="REF", help="the state of this Mac of the scenario (link.macs names them)")
    parser.add_argument("--now", type=float, default=BASE_NOW, help="Unix time of the payload (default BASE_NOW)")
    parser.add_argument("--write-fixtures", nargs="?", const=str(FIXTURE_DIR), metavar="DIR",
                        help=f"write every fixture (default {FIXTURE_DIR})")
    args = parser.parse_args(argv)
    if args.write_fixtures is not None:
        written = write_fixtures(args.write_fixtures)
        print(f"Wrote {len(written)} fixtures to {Path(args.write_fixtures)}")
        return 0
    payload = example_plan(args.plan, args.now) if args.plan else example_state(args.scenario, args.now, args.mac)
    problems = validate_plan(payload) if args.plan else validate_state(payload)
    print(json.dumps(payload, indent=2))
    for problem in problems:
        print(f"contract violation: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
