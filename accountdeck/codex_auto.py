"""Pick the next saved ChatGPT workspace and, when asked, switch before the next Codex start.

The picker and the operation use the same rule. Recent readings can suggest an account even
while a session is open. Only a closed Codex can act on the suggestion. The operation checks
the selected account read-only and decides again before replacing anything.
"""

from . import cli_policy, diagnostics
from .cli_policy import number
from .core import DeckError, is_frozen
from .operations import OperationCancelled
from .usage import codex_restriction

MAX_AGE = 15 * 60
RESET_WAIT = 5 * 60
RETRY = 10 * 60
MARGIN = 10                 # percentage points below the switch point for a destination
LOGIN_MARGIN = 86400        # a manual switch would first renew a login closer to its end
HISTORY = "codex_switch_history"
OLD = "Waiting for a fresh reading"
NO_READY = "No other saved account is ready."
CHECK_AGAIN = 5 * 60


def _limits(row, now, active):
    """The tightest ordinary window and the weekly reset, or why we cannot rely on this
    reading. A model-only limit never makes us leave the current workspace."""
    at = number(row.get("last_good_at"))
    usage = row.get("last_good_usage") or {}
    if at is None or not 0 <= now - at <= MAX_AGE:
        return None, OLD
    if not isinstance(usage, dict) or not isinstance(usage.get("windows"), list):
        return None, "Missing account limits"
    if any(not isinstance(w, dict) for w in usage["windows"]):
        return None, "Missing account limits"
    windows = [w for w in usage["windows"] if w.get("kind") in ("session", "weekly")]
    # Older builds also marked the first model bucket as a session or weekly
    # limit when Codex returned no ordinary bucket. Ask for a new reading.
    if any(w.get("id") not in ("codex:primary", "codex:secondary") for w in windows):
        return None, OLD
    if not windows or any(number(w.get("used")) is None or not 0 <= w["used"] <= 100 for w in windows):
        return None, "Missing account limits"
    # A known full account-wide quota is a reason to leave. A workspace restriction,
    # an unknown permission, or a model-specific block by itself is never one.
    exhausted = active and any(w.get("blocked") == "rate_limit_reached" and w["used"] == 100 for w in windows)
    if restriction := codex_restriction(usage):
        return None, restriction
    if usage.get("ordinaryUsageAllowed") is False and not exhausted:
        return None, "OpenAI has restricted usage"
    if any(w.get("blocked") and not (exhausted and w["blocked"] == "rate_limit_reached") for w in windows):
        return None, "A limit is blocked"
    if not active and any(w.get("kind") == "model" and (w.get("blocked") or (number(w.get("used")) or 0) >= 100)
                          for w in usage["windows"]):
        return None, "A model limit is exhausted"
    if any(number(w.get("reset")) is not None and w["reset"] <= now for w in windows):
        return None, OLD
    tight = max(windows, key=lambda w: (w["used"], number(w.get("reset")) or 0))
    weekly = next((w for w in windows if w["kind"] == "weekly"), {})
    return {"id": row["id"], "label": row["label"], "room": 100 - tight["used"],
            "limit": tight.get("label") or tight["kind"], "reset": number(tight.get("reset")),
            "weekly_reset": number(weekly.get("reset"))}, None


def _skip(row, now, active, excluded, unavailable):
    flags = row["flags"]
    if row["id"] in excluded:
        return "Left out of auto-switch"
    if is_frozen(row) or row["owner"] != "v2" or row["id"] in unavailable:
        return "Unavailable on this Mac"
    if (not flags.get("restorable", True) or flags.get("refused")
            or row["credential_state"] in ("reauth_required", "access_expired")):
        return "Check the sign-in"
    if (number(row.get("paused_until")) or 0) > now or row.get("error_code") or row.get("error"):
        return "Usage check failed or paused"
    if not active and ((number(row.get("expires_at")) or 0) <= now + LOGIN_MARGIN
                       or row["credential_state"] not in ("live", "fresh")):
        return "Waiting for a sign-in check"
    return None


def evaluate(rows, identity, settings, history, now, *, unavailable=()):
    """One decision, with only local account ids and display text in the result."""
    threshold, order = settings["codex_threshold"], settings["codex_order"]
    current, skipped, candidates = None, {}, []
    hold = "Save the current Codex sign-in first." if identity else "Sign in to Codex first."
    for row in rows:
        if row["provider"] != "codex":
            continue
        active = row["identity"] == identity
        why = _skip(row, now, active, settings["codex_excluded"], unavailable)
        limits, why = (None, why) if why else _limits(row, now, active)
        if active:
            current, hold = limits, why + "." if why else None
        elif not why:
            if limits["room"] < 100 - threshold + MARGIN:
                why = "Too close to the switch point"
            else:
                candidates.append(limits)
        if why:
            skipped[row["id"]] = why
    ready = [item["id"] for item in cli_policy.ordered(candidates, order, settings.get("codex_manual_order", ()))]
    due = current is not None and current["room"] <= 100 - threshold
    reason = None
    if due:
        reason = f"The {current['limit'].lower()} limit reached {100 - current['room']:g}% used."
        if current["reset"] is not None and current["reset"] <= now + RESET_WAIT:
            hold = "The current limit resets within five minutes."
    if current and isinstance(history, dict):
        at = number(history.get("at"))
        if at is not None and history.get("account") == current["id"]:
            if history.get("manual") and 0 <= now - at < cli_policy.MANUAL_HOLD:
                hold = "Keeping your manual choice for two hours."
            elif 0 <= now - at < RETRY:
                hold = "Waiting ten minutes after the last switch attempt."
    return {"enabled": settings["codex_autoswitch"], "threshold": threshold, "order_mode": order,
            "next_up": ready[0] if ready else None, "ready": ready, "skipped": skipped, "due": due,
            "reason": reason, "hold": hold or (None if ready else NO_READY)}


def _hold(engine, machine, now, op):
    if engine.read_only or engine.holds or engine.recovery or engine.updating():
        return "Waiting for AccountDeck to finish its current work."
    if engine.link.role not in ("standalone", "main") or engine.link.copied or engine.link.newer:
        return "Use the Main Mac to manage Codex auto-switch."
    if engine.prefs.get("refresh_paused"):
        return "Usage checks are paused."
    if not engine.identity_known["codex"]:
        return "The current Codex sign-in could not be identified."
    if engine.codex_new_login:
        return "A new sign-in is ready for the current Codex account."
    if engine.login or (op is None and (engine.runner.busy or engine.runner.pending())):
        return "Waiting for the current action to finish."
    if machine.fingerprint == ("unavailable",):
        return "AccountDeck can’t check whether Codex is closed."
    if machine.consumers:
        return "Waiting for all Codex sessions to close."
    if machine.kinds["codex_daemon"]:
        return "Waiting for the Codex daemon to exit."
    if engine.status("codex", now)["level"] in ("outage", "degraded"):
        return "OpenAI is reporting service problems."
    return None


def state(engine, rows=None, identities=None, machine=None, *, op=None):
    rows = [r for r in (engine.store.accounts() if rows is None else rows) if r["provider"] == "codex"]
    identity = (engine.active_identity if identities is None else identities).get("codex")
    now = engine.clock()
    unavailable = {r["id"] for r in rows if engine.resets.open_request(r)}
    if rows and engine.link.role == "main":
        held = engine.link.waiting("codex")
        held.update(m["identity"] for m in engine.link.store.moves(open_only=True) if m["provider"] == "codex")
        unavailable.update(r["id"] for r in rows if r["identity"] in held)
    result = evaluate(rows, identity, engine.prefs.public(), engine.store.setting(HISTORY, {}), now,
                      unavailable=unavailable)
    result["hold"] = _hold(engine, machine or engine._observe(), now, op) or result["hold"]
    return result


def check(engine, op):
    """Only the operation this check belongs to may be busy. Never retarget a queued switch."""
    result = state(engine, op=op)
    if not result["enabled"] or result["hold"] or not result["due"] or result["next_up"] != op.account:
        raise OperationCancelled("Codex auto-switch is no longer due. The current sign-in stays in place.")
    return result["reason"]


def finished(engine, op, report, now):
    if op.provider != "codex" or op.kind != "switch":
        return
    automatic = bool(getattr(op, "automatic", False))
    if not automatic and report["outcome"] != "success":
        return
    current = engine.store.find("codex", engine.active_identity.get("codex"))
    if current:
        engine.store.set_setting(HISTORY, {"at": now, "account": current["id"], "manual": not automatic})


def tick(engine):
    if not engine.prefs.get("codex_autoswitch") or engine.runner.busy or engine.runner.pending():
        return
    result = state(engine)
    if result["hold"] in (None, NO_READY, OLD + ".") and (result["due"] or result["hold"] == OLD + "."):
        # The scheduler normally keeps readings fresh. After sleep or an overdue
        # refill, ask once for a new look without fighting a failed read's backoff.
        now = engine.clock()
        for key, why in result["skipped"].items():
            if why == OLD:
                row = engine.store.account(key)
                if row and now - (number(row["flags"].get("checked")) or 0) >= CHECK_AGAIN:
                    engine.scheduler.request(key, now)
    if result["hold"] or not result["due"]:
        return
    from .switch_codex import start_automatic
    try:
        start_automatic(engine, result["next_up"])
    except DeckError as exc:
        # A planning failure (e.g. a missing executable) must not run on every tick.
        current = engine.store.find("codex", engine.active_identity.get("codex"))
        if current:
            engine.store.set_setting(HISTORY, {"at": engine.clock(), "account": current["id"], "manual": False})
        diagnostics.log("codex.auto_deferred", code=exc.code)
        if exc.code != "busy":
            engine.notice(f"Codex auto-switch is waiting. {exc}", level="warning", sticky=False)
