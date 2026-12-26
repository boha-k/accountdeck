"""Needs you: the one list of what needs the owner, built once for every surface (DESIGN §3 and §4.9, decision D10).

`build(state, now=…)` reads an /api/state payload and answers the `needs` it carries: {"count": how many items need a
person, "items": [{"key", "kind", "level", "provider", "account", "args", "actions"}]}, gathered, merged and in order.
The window, the menu, the menu bar item's dot and the count in the picker only draw it: none gathers, orders or counts
by itself, so they cannot disagree. The words are theirs too. `args` holds what a sentence needs (names, points in
time, numbers), and `title` and `text` only where the server already worded something itself: a notice, an alert, a
banner, a job and its report.

A Linked Mac shows two lists. Its own is built like any other. The Main Mac's was built there and comes in its deck;
`join` adds what only this Mac knows, how its link to the Main Mac is (SPEC §8.6).

Pure: no clock but `now`, no engine, no file. The state may be this Mac's or another's, built by an older or a newer
AccountDeck, so each part is read through the getters below, and what is missing or odd is passed over.
"""
from __future__ import annotations

import math
import re

from . import rules
from .link.protocol import ALERT_HOLDER_UNHEARD

# The order of the list: what blocks work, what will, a job that runs, news, a good result.
LEVELS = ("bad", "warn", "wait", "info", "good")
COUNTED = ("bad", "warn")           # only these need a person: the count every surface shows

# Every kind and its level, in the order of the list within a level; None for the one that takes the level of what it
# shows. The contract refuses any other kind.
KINDS = {
    "keychain": "bad", "copied": "bad", "recover": "bad", "all_out": "bad", "switch_failed": "bad",
    "self_protect": "bad", "stuck": "bad", "damaged": "bad", "health": "bad",
    "link_down": "warn", "link_version": "warn", "signed_out": "warn", "signins_end": "warn", "reconfirm": "warn",
    "runway": "warn", "stopped": "warn", "outage": "warn", "stale": "warn", "agy_missing": "warn", "agy_store": "warn",
    "service": "warn", "link_keys": "warn", "relay_lost": "warn", "claimed": "warn", "added": "warn",
    "unusable": "warn", "keeping": "warn", "move_unknown": "warn", "mac_quiet": "warn", "job_failed": "warn",
    "switching": "wait", "adding": "wait", "job": "wait", "request": "wait", "delivery": "wait",
    "use_it": "info", "suggest_switch": "info", "paused": "info", "degraded": "info", "read_only": "info",
    "pc_import": "info", "link_review": "info", "recall": "info", "by_hand": "info", "swap": "info", "restored": "info",
    "removed": "info", "slowed": "info", "demo": "info", "safe_mode": "info",
    "switched": "good", "linked": "good",
    "notice": None,
}
ITEM_KEYS = ("key", "kind", "level", "provider", "account", "args", "actions")
ACTION_KEYS = ("id", "type", "name", "args", "where", "primary")
# What a button does: an API action (POST /api/action with `args`), a settings patch (POST /api/settings), or it opens
# a sheet, a Settings pane or a web page.
ACTION_TYPES = ("action", "settings", "sheet", "pane", "url")
# Who can press a button when the list is about another Mac: someone at any linked Mac ("any": the request goes to the
# Mac the list is about), only someone sitting at that Mac ("there": drawn off, and the page says where to go), or it
# acts on the Mac you sit at anyway ("here").
WHERE = ("any", "there", "here")
# Every button, and what it can be: its type and the name of the action, sheet or pane.
BUTTONS = {
    "sign_in": (("sheet", "renew"),), "renew": (("sheet", "renew"),),
    "cancel": (("action", "cancel"), ("action", "cancel-login"), ("sheet", "cancel-login")),
    "finish": (("sheet", "add"),),
    "switch": (("sheet", "switch"),), "switch_now": (("sheet", "interrupt"),), "undo": (("sheet", "switch"),),
    "use_reset": (("sheet", "use-reset"),), "recover": (("sheet", "recover"),),
    "check_again": (("action", "verify"),), "resume": (("settings", None),), "status_page": (("url", None),),
    "try_again": (("action", "refresh"), ("action", "link-retry"), ("action", "link-lend-again"),
                  ("action", "link-borrow")),
    "dismiss": (("action", "dismiss"), ("action", "dismiss-alert"), ("action", "dismiss-report"),
                ("action", "link-dismiss")),
    "hide": (("action", "hide-stopped"),), "diagnostics": (("sheet", "diagnostics"),), "update": (("sheet", "update"),),
    "review": (("sheet", "switch"), ("sheet", "import"), ("sheet", "merge")), "forget": (("sheet", "forget-move"),),
    "give_back": (("action", "link-give-back"),), "open_settings": (("pane", "macs"),),
    "relay_again": (("sheet", "link-setup"),), "stop": (("sheet", "link-stop"),),
    "use_here": (("sheet", "link-copy-use"),), "join": (("sheet", "link-join"),),
    "accept": (("action", "link-accept"),), "remove": (("sheet", "remove"),),
}
SHEETS = tuple(sorted({name for does in BUTTONS.values() for type_, name in does if type_ == "sheet"}))
PANES = tuple(sorted({name for does in BUTTONS.values() for type_, name in does if type_ == "pane"}))
# The one blue button of the whole list is the first of these: the kinds whose button puts the thing right at once, or
# is the only way on. Not `copied` nor `added`: each has two ways on, and the riskier must not be the one that is lit
# (SPEC §0A A15, A18).
BLUE = {"recover": "recover", "all_out": "use_reset", "link_down": "try_again", "link_version": "update",
        "signins_end": "renew"}

APPS = ("claude_cli", "codex", "claude", "antigravity")           # the design's order of the apps
COMPANY = {"claude_cli": "anthropic", "claude": "anthropic", "codex": "openai", "antigravity": "google"}
STALE_AFTER = 1200      # an account in use is read every few minutes; as the service has it (engine.STALL_READ)
SHORT_JOB = 5           # a job over this soon is no news: a terminal switch takes a second or two, many times a day
USE_IT_LEFT = 30        # as the alert has it (alerts.USE_IT_LEFT)
# Service alerts whose matter the state shows live, as `stuck` and `damaged`: the alert itself stays for days after.
TOLD_LIVE = ("AccountDeck keeps getting stuck", "AccountDeck found damage in its database")
LEAVE = ("threshold", "out", "login")       # why a borrowed account has to be left, as cli_policy has it
NOTICE_LEVELS = {"info": "info", "good": "good", "warning": "warn", "critical": "bad"}
# On a Linked Mac a link notice stands in this Mac's own list. These are about the Main Mac, so they stand in its list
# instead, and the last two in both (SPEC §8.6).
OF_THE_MAIN_MAC, IN_BOTH = ("deliver", "budget"), ("keys_missing", "relay_lost")
SENTENCE = re.compile(r"(.+?[.!?…][”\"')]?)\s+(?=[A-Z0-9“\"'(])(.+)", re.DOTALL)


# ---- reading a state that may hold anything ----

def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _rows(value):
    return [row for row in _list(value) if isinstance(row, dict)]


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _app(value):
    return value if value in APPS else None


class _View:
    """The state, with the parts several items read. With `joined` the list is the Main Mac's on a Linked Mac, and the
    state holds no more than this Mac's `link` block."""

    def __init__(self, state, now, *, joined=False):
        self.state, self.now, self.joined = state, now, joined
        self.providers = _dict(state.get("providers"))
        self.terminal, self.agy = _dict(self.providers.get("claude_cli")), _dict(self.providers.get("antigravity"))
        self.pending, self.report = _dict(state.get("pending")), _dict(state.get("report"))
        self.service = _dict(state.get("service"))
        self.banners, self.alerts = _rows(state.get("banners")), _rows(state.get("alerts"))

        self.link = _dict(state.get("link"))
        self.role, self.linked = self.link.get("role"), self.link.get("role") == "linked"
        self.connection = _dict(self.link.get("connection"))
        self.copied = self.connection.get("state") == "copied"      # this data came from another Mac (SPEC §6.11)
        self.silent = self.link.get("remote_actions") is False      # on a Linked Mac: no fresh word from the Main Mac
        self.macs = [mac for mac in _rows(self.link.get("macs")) if _text(mac.get("name"))]
        self.others = [mac for mac in self.macs if mac.get("this") is not True]
        this_mac = _dict(self.link.get("this_mac"))
        self.me, self.ref = _text(this_mac.get("name")), _text(this_mac.get("ref"))
        self.main = (self.me if self.role == "main" else _text(_dict(self.link.get("main")).get("name"))
                     or next((mac["name"] for mac in self.macs if mac.get("role") == "main"), None))

        # A Linked Mac also lists the deck's accounts, to switch to one. What they need stands in the Main Mac's list.
        self.accounts = [{**a, "windows": _rows(a.get("windows")), "other_windows": _rows(a.get("other_windows"))}
                         for a in _rows(state.get("accounts"))
                         if _text(a.get("id")) and _text(a.get("label")) and a.get("remote") is not True]
        self.by_id = {a["id"]: a for a in self.accounts}
        self.agy_accounts = [a for a in _rows(self.agy.get("accounts")) if _text(a.get("id")) and _text(a.get("label"))]

        self.settings = _dict(state.get("settings"))
        self.paused = bool(self.banner("paused")) or self.settings.get("refresh_paused") is True
        self.incidents = {}                 # company -> its outage and slowdown banners
        for banner in self.banners:
            if banner.get("kind") in ("outage", "degraded") and _app(banner.get("provider")):
                self.incidents.setdefault(COMPANY[banner["provider"]], []).append(banner)
        # A switch cut short, waiting for Recover. agy keeps its own; of the others the state names the terminals' only.
        self.recovery = {**_dict(state.get("recovery")), "banner": self.banner("recovery")}
        self.cut_short = self.recovery.get("pending") is True or bool(self.recovery["banner"])
        self.cut_short_app = _app(self.recovery.get("provider")) or _app(self.recovery["banner"].get("provider"))

    def app(self, provider):
        if provider == "antigravity":
            return self.agy_accounts
        return [a for a in self.accounts if a.get("provider") == provider]

    def in_use(self, provider):
        return next((a for a in self.app(provider) if a.get("active") is True), None)

    def label(self, provider, account):
        """An account's label by its id, or None."""
        return next((a["label"] for a in self.app(provider) if a["id"] == account), None)

    def mac(self, value):
        """A Mac's name; the state may say its `ref` instead."""
        return next((mac["name"] for mac in self.macs if mac.get("ref") == value), _text(value))

    def linked_mac(self, value):
        """The name of a Mac of the link, by its `ref` or its name; None for one the link doesn't have (any more)."""
        return next((mac["name"] for mac in self.macs if value is not None and value in (mac.get("ref"), mac["name"])),
                    None)

    def banner(self, kind):
        return next((b for b in self.banners if b.get("kind") == kind), {})

    def open_alerts(self, kind):
        return [a for a in self.alerts if a.get("kind") == kind and _text(a.get("id")) and not self.put_away(a)]

    def put_away(self, alert):
        return alert.get("dismissed") is True or self.snoozed(alert)

    def snoozed(self, alert):
        return (_num(alert.get("snoozed_until")) or 0) > self.now

    def recovering(self, provider):
        """Whether a `recover` item speaks for that app."""
        if provider == "antigravity":
            return isinstance(self.agy.get("recovery"), dict)
        named = self.cut_short_app
        return self.cut_short and (provider == named or (named is None and provider != "claude_cli"))


# ---- making an item ----

def _item(kind, args=None, *, key=None, level=None, provider=None, account=None, actions=()):
    return {"key": key or kind, "kind": kind, "level": level or KINDS[kind], "provider": provider,
            "account": _text(account), "args": args or {}, "actions": [action for action in actions if action][:2]}


def _button(button, type_, name=None, where="any", /, **args):
    return {"id": button, "type": type_, "name": name, "args": args, "where": where, "primary": False}


def _diagnostics():
    return _button("diagnostics", "sheet", "diagnostics", "there")


def _dismiss_alert(alert):
    return _button("dismiss", "action", "dismiss-alert", alert=alert["id"])


def _use_reset(holders):
    ids = [a["id"] for a in holders]
    return _button("use_reset", "sheet", "use-reset", provider="claude_cli", ids=ids) if ids else None


def _key(*parts):
    return ":".join(part for part in parts if part)


def _named(accounts):
    return [{"id": a["id"], "label": a["label"]} for a in accounts]


def _only(accounts):
    """The account an item is about, when it is about exactly one."""
    return accounts[0]["id"] if len(accounts) == 1 else None


def _ref(mac):
    """How a key names a Mac."""
    return _text(mac.get("ref")) or _text(mac.get("name"))


# ---- switches: cut short, done, running ----

def _why(report):
    return (_text(_dict(report.get("error")).get("message")) or _text(report.get("verify_reason"))
            or _text(report.get("summary")))


def _failed(report):
    return report.get("outcome") == "failed" or (
        report.get("outcome") == "success" and report.get("verified") == "failed")


def _recover(view):
    """A switch that was cut short: only the owner can say which sign-in the app keeps."""
    waiting, app = [], _app(view.report.get("provider"))
    if view.cut_short:
        waiting.append((view.cut_short_app, _text(view.recovery.get("from")), _text(view.recovery.get("to")),
                        view.recovery["banner"], app != "antigravity" and view.recovering(app)))
    if view.recovering("antigravity"):
        names = {_text(a.get("email")): a["label"] for a in view.agy_accounts}
        before, after = (_text(view.agy["recovery"].get(side)) for side in ("before", "after"))
        waiting.append(("antigravity", names.get(before, before), names.get(after, after), {}, app == "antigravity"))
    tried = _failed(view.report) and view.report.get("kind") in ("switch", "recover")
    for provider, before, after, banner, same in waiting:
        yield _item("recover", {"from": before, "to": after, "title": _text(banner.get("title")),
                                "text": _text(banner.get("message")),
                                "reason": _why(view.report) if tried and same else None},
                    key=_key("recover", provider), provider=provider,
                    actions=[_button("recover", "sheet", "recover", provider=provider)])


def _report(view):
    """The last job's result, until dismissed. A job the owner stopped needs no line, nor does a success that shows by
    itself; a failure the Recover item speaks for is its `reason`."""
    report, op = view.report, _text(view.report.get("op"))
    provider, kind = _app(report.get("provider")), _text(report.get("kind"))
    if op is None or kind is None or report.get("outcome") not in ("success", "failed"):
        return
    label, at = _text(report.get("label")), _num(report.get("finished"))
    about = {"key": f"op:{op}", "provider": provider, "account": report.get("account")}
    dismiss = _button("dismiss", "action", "dismiss-report")
    if _failed(report):
        if kind in ("switch", "recover") and view.recovering(provider):
            return
        if kind == "switch":
            now_on = view.in_use(provider)
            yield _item("switch_failed", {"label": label, "in_use": now_on["label"] if now_on else None,
                                          "reason": _why(report), "at": at}, actions=[dismiss], **about)
        else:
            yield _item("job_failed", {"job": kind, "label": label, "text": _why(report), "at": at},
                        actions=[dismiss], **about)
    elif kind == "switch" and provider != "claude_cli":
        confirmed, back = report.get("verified") != "unconfirmed", _dict(report.get("undo"))
        back_to, back_app = _text(back.get("account")), _app(back.get("provider")) or provider
        if confirmed or provider == "codex":
            button = _button("undo", "sheet", "switch", provider=back_app, id=back_to) if back_to else None
        else:       # only Claude Desktop's sign-in is looked at again after the switch
            button = _button("check_again", "action", "verify") if provider == "claude" else None
        yield _item("switched", {"label": label, "at": at, "verified": confirmed, "from": view.label(back_app, back_to),
                                 "text": _text(report.get("summary"))}, actions=[button, dismiss], **about)


def _job(view):
    pending, op = view.pending, _text(view.pending.get("id"))
    if op is None:
        return
    provider, kind, phase = _app(pending.get("provider")), _text(pending.get("kind")), _text(pending.get("phase"))
    label, account = _text(pending.get("label")), _text(pending.get("account"))
    about = {"key": f"op:{op}", "provider": provider, "account": account}
    text = _text(pending.get("message"))
    cancel = _button("cancel", "action", "cancel", op=op) if pending.get("cancellable") is True else None
    young = view.now - (_num(pending.get("started")) or 0) < SHORT_JOB
    if phase == "needs_reconfirm":          # nothing goes on until someone looks at the new plan
        yield _item("reconfirm", {"label": label, "text": text}, **about,
                    actions=[cancel, _button("review", "sheet", "switch", provider=provider, id=account, op=op)])
    elif kind == "switch" and not (young and provider == "claude_cli"):
        step = next((_text(s.get("label")) for s in _rows(pending.get("steps")) if s.get("status") == "active"), None)
        now = None
        if provider == "claude" and phase == "waiting_idle":
            now = _button("switch_now", "sheet", "interrupt", op=op, provider=provider, id=account)
        sessions = [{"name": _text(s.get("name")), "status": _text(s.get("status"))}
                    for s in _rows(pending.get("waiting_on"))]
        if provider == "codex" and phase == "waiting_idle":
            step = text
        yield _item("switching", {"label": label, "phase": phase, "text": step or text, "sessions": sessions},
                    actions=[cancel, now], **about)
    elif kind and kind != "switch" and not young:
        yield _item("job", {"job": kind, "label": label, "text": text}, **about, actions=[cancel])


def _adding(view):
    """A sign-in that is open in a browser, in an app or in a terminal."""
    login = _dict(view.state.get("login"))
    terminal, agy = _dict(view.terminal.get("enrollment")), _dict(view.agy.get("enrollment"))
    found = []
    if terminal.get("phase") in ("signing_in", "waiting_exit"):
        found.append(("claude_cli", terminal))
    if login.get("provider") in ("codex", "claude"):
        found.append((login["provider"], {"phase": "signing_in", **login}))
    if agy.get("phase") in ("signing_in", "restoring"):
        found.append(("antigravity", agy))
    for provider, login in found:
        account, buttons = _text(login.get("account")), []
        if login["phase"] != "restoring":               # it has ended, and only puts the earlier sign-in back
            if provider in ("claude", "codex"):         # these end through a plan; Finish is the way back to Save
                buttons = [_button("cancel", "sheet", "cancel-login", "there", provider=provider),
                           _button("finish", "sheet", "add", "there", provider=provider)]
            else:
                buttons = [_button("cancel", "action", "cancel-login", "there", provider=provider)]
        yield _item("adding", {"phase": login["phase"], "expires_at": _num(login.get("expires")),
                               "label": view.label(provider, account), "text": _text(login.get("message"))},
                    key=f"adding:{provider}", provider=provider, account=account, actions=buttons)


# ---- accounts: out, signed out, about to end, old readings ----

def _usable(account, now):
    """A Claude Code sign-in the terminals here could use if no limit stopped it."""
    ends = _num(account.get("login_ends_at"))
    return (account.get("saved") is not False and account.get("owner", "v2") == "v2"
            and account.get("health", "ok") in ("ok", None) and (ends is None or ends > now)
            and _dict(account.get("credential")).get("state") != "reauth_required")


def _back_at(account):
    """When the last limit that stops it resets; None when that can't be told: Claude locked one, or it has no time."""
    if rules.held(account):
        return None
    out = [w for w in account["windows"] if w.get("state") == "out"] + rules.meters_out(account)
    resets = [_num(w.get("reset")) for w in out]
    return None if None in resets else max(resets, default=None)


def _with_resets(view):
    return [a for a in view.app("claude_cli") if _dict(a.get("resets")).get("can_use") is True]


def _all_waiting(view):
    """Every Claude Code account the terminals could use, when every one of them is out; else none. Not now_band's
    "all_exhausted": that also stands when no account could be read, or none may be switched to."""
    pool = [] if view.linked else [a for a in view.app("claude_cli") if _usable(a, view.now)]
    return pool if all(rules.account_out(a) for a in pool) else []


def _all_out(view):
    pool = _all_waiting(view)
    if pool:
        first = min((a for a in pool if _back_at(a) is not None), key=_back_at, default=None)
        holders = _with_resets(view)
        yield _item("all_out", {"n": len(pool), "label": first["label"] if first else None,
                                "at": _back_at(first) if first else None, "resets": _named(holders)},
                    provider="claude_cli", actions=[_use_reset(holders)])


def _runway(view):
    """The forecast, when it is bad news: the room ends before any weekly limit resets."""
    runway = _dict(view.terminal.get("runway"))
    ends, refill = _num(runway.get("runs_out_at")), _num(runway.get("next_refill_at"))
    if (ends is None or runway.get("confidence") != "ok" or (refill is not None and refill < ends)
            or view.linked or _all_waiting(view)):
        return
    holders = _with_resets(view)
    yield _item("runway", {"runs_out_at": ends, "reset_at": _num(runway.get("refill_after_out_at")),
                           "reset_label": _text(runway.get("refill_label")), "resets": _named(holders)},
                provider="claude_cli", actions=[_use_reset(holders)])


def _refused(view, provider):
    """The app's accounts that need a new sign-in, the one in use first."""
    if provider == "claude_cli":            # the server's own list: not one that is left out or on hold
        due = [_text(row.get("id")) for row in _rows(view.terminal.get("signin_due"))
               if row.get("state") in ("needs_signin", "ended")]
        rows = [view.by_id[key] for key in due if key in view.by_id]
    elif provider == "antigravity":         # agy says it of the account in use alone
        rows = [a for a in view.agy_accounts if a.get("active") is True
                and _dict(a.get("error")).get("code") in ("reauth_required", "login_needed")]
    else:
        rows = [a for a in view.app(provider) if a.get("saved") is not False and a.get("owner", "v2") == "v2"
                and _dict(a.get("credential")).get("state") == "reauth_required"]
    # With linked Macs a sign-in can be lost between them: the Mac that had it was removed, or its move was forgotten.
    # One that is still on the PC isn't lost.
    rows += [a for a in view.app(provider) if a.get("place") == "nowhere" and a.get("owner") != "on_pc"
             and a.get("excluded") is not True and a not in rows]
    return sorted(rows, key=lambda a: a.get("active") is not True)


def _signed_out(view):
    told = [a for a in view.alerts if a.get("kind") == "credential_expired" and a.get("dismissed") is not True]
    put_off = {_text(a.get("account")) for a in told if view.snoozed(a)}
    for provider in APPS:
        rows = [a for a in _refused(view, provider) if a["id"] not in put_off]
        if rows:
            ids = [a["id"] for a in rows]
            alerts = [a["id"] for a in told if a.get("account") in ids and _text(a.get("id"))]
            # Claude Desktop and agy sign in inside their own app, so only at that Mac.
            where = "any" if provider in ("claude_cli", "codex") else "there"
            yield _item("signed_out", {"n": len(rows), "accounts": _named(rows),
                                       "in_use": rows[0].get("active") is True, "alerts": alerts},
                        key=f"signed_out:{provider}", provider=provider, account=_only(rows),
                        actions=[_button("sign_in", "sheet", "renew", where, provider=provider, ids=ids)])


def _signins_end(view):
    due = [row for row in _rows(view.terminal.get("signin_due")) if row.get("state") == "soon"
           and _text(row.get("id")) in view.by_id and _num(row.get("ends_at")) is not None]
    due.sort(key=lambda row: row["ends_at"])
    if due:
        rows = [{"id": row["id"], "label": view.by_id[row["id"]]["label"], "ends_at": row["ends_at"]} for row in due]
        ids = [row["id"] for row in rows]
        yield _item("signins_end", {"n": len(rows), "accounts": rows}, provider="claude_cli", account=_only(rows),
                    actions=[_button("renew", "sheet", "renew", provider="claude_cli", ids=ids)])


def _stopped(view):
    """Sessions that wait for the owner to type "continue". AccountDeck never types into one."""
    watch = _dict(view.terminal.get("watch"))
    rows = [row for row in _rows(watch.get("stopped")) if _text(row.get("session")) and row.get("hidden") is not True]
    if not rows:
        return
    # "Continue" helps only where there is room: not on an account that is out, nor on the one the last limit error
    # named, unless it was read since.
    now_on, last = view.in_use("claude_cli"), _dict(watch.get("last"))
    hit = bool(now_on) and last.get("account") == now_on["id"] and not (
        (_num(now_on.get("last_good_at")) or 0) > (_num(last.get("at")) or 0))
    hide = _button("hide", "action", "hide-stopped", sessions=[row["session"] for row in rows])
    yield _item("stopped", {"n": len(rows), "wait": now_on is None or hit or rules.account_out(now_on),
                            "in_use": now_on["label"] if now_on else None,
                            "sessions": [{"name": _text(row.get("name")), "project": _text(row.get("project")),
                                          "kind": _text(row.get("kind")), "at": _num(row.get("at"))} for row in rows]},
                provider="claude_cli", actions=[hide if all("hidden" in row for row in rows) else None])


def _overdue(account, now):
    """Its reading is old and nothing explains why. Not one that waits for its app to renew the sign-in, for checks
    that were put off, or for the check that runs now."""
    read, signin = _num(account.get("last_good_at")), _dict(account.get("credential")).get("state")
    return (read is not None and now - read > STALE_AFTER
            and signin not in ("reauth_required", "access_expired", "expired", "web_only")
            and account.get("live_expired") is not True and (_num(account.get("paused_until")) or 0) <= now
            and not (account.get("refreshing") is True and not account.get("error")))


def _stale(view):
    if view.state.get("ready") is False or view.paused:
        return
    old = [(provider, account) for provider in ("claude_cli", "codex", "claude")          # agy is read only when asked
           if COMPANY[provider] not in view.incidents and (account := view.in_use(provider))
           and _overdue(account, view.now)]
    if old:
        oldest = min((account for _, account in old), key=lambda a: a["last_good_at"])
        yield _item("stale", {"at": oldest["last_good_at"], "providers": [provider for provider, _ in old],
                              "error": _text(_dict(oldest.get("error")).get("code"))},
                    provider=old[0][0] if len(old) == 1 else None, actions=[_button("try_again", "action", "refresh")])


def _tips(view):
    """Two alerts that are only advice. They stay in the store for days, so each shows only while it is still true."""
    for alert in view.open_alerts("use_it"):
        account = view.by_id.get(_text(alert.get("account")), {})
        provider = _app(account.get("provider"))
        window = next((w for w in _rows(account.get("windows")) if w.get("id") == alert.get("window")), {})
        left, reset = _num(window.get("left")), _num(window.get("reset"))
        if (provider and left is not None and left >= USE_IT_LEFT and reset is not None and reset > view.now
                and account.get("active") is not True and account.get("switchable") is not False
                and not rules.account_out(account)):
            yield _item("use_it", {"label": account["label"], "at": reset, "left": rules.pct_left(left),
                                   "alerts": [alert["id"]]},
                        key=f"alert:{alert['id']}", provider=provider, account=account["id"],
                        actions=[_button("switch", "sheet", "switch", provider=provider, id=account["id"]),
                                 _dismiss_alert(alert)])
    best = _dict(_dict(view.state.get("now_band")).get("best"))
    for alert in view.open_alerts("suggest_switch"):
        low = view.by_id.get(_text(alert.get("account")))
        provider = _app(_dict(low).get("provider"))
        pick = _dict(best.get(provider))
        target = view.by_id.get(_text(pick.get("account")))
        by_itself = provider == "claude_cli" and view.settings.get("cli_autoswitch", True) is True
        if low and low.get("active") is True and target and pick.get("suggest_switch") is True and not by_itself:
            left = _num(pick.get("headroom"))
            yield _item("suggest_switch", {"label": target["label"], "from": low["label"], "alerts": [alert["id"]],
                                           "left": None if left is None else rules.pct_left(left)},
                        key=f"alert:{alert['id']}", provider=provider, account=target["id"],
                        actions=[_button("switch", "sheet", "switch", provider=provider, id=target["id"]),
                                 _dismiss_alert(alert)])


# ---- the providers, agy, and AccountDeck itself ----

def _incidents(view):
    """One item for each company: Claude Code and Claude Desktop read the same status page. The worse news says it."""
    for company, banners in view.incidents.items():
        kind = "outage" if any(b["kind"] == "outage" for b in banners) else "degraded"
        banners = [b for b in banners if b["kind"] == kind]
        status = {p: _dict(_dict(view.providers.get(p)).get("status")) for p in APPS if COMPANY[p] == company}
        hit = [p for p in status if status[p].get("level") == kind or p in [b["provider"] for b in banners]]
        hit = [p for p in hit if view.app(p)] or hit            # only the apps the owner has accounts for
        said, link = status[banners[0]["provider"]], _text(banners[0].get("link")) or ""
        title = _text(_dict(said.get("incident")).get("title")) or _text(said.get("summary"))
        page = _button("status_page", "url", None, "here", url=link) if link.startswith("https://") else None
        yield _item(kind, {"providers": hit, "title": title}, key=f"{kind}:{company}", actions=[page],
                    provider=hit[0] if len(hit) == 1 else None)


def _agy(view):
    store = _dict(view.agy.get("store"))
    if not any(a.get("saved") is True for a in view.agy_accounts):
        return
    if view.agy.get("installed") is False:
        yield _item("agy_missing", {"mac": view.me}, provider="antigravity")
    elif store.get("state") == "unknown" and store.get("reason") != "not_checked":
        yield _item("agy_store", {"reason": _text(store.get("reason")), "text": _text(store.get("message"))},
                    provider="antigravity")


def _itself(view):
    """What is wrong with AccountDeck: each thing once, in its plainest words."""
    watchdog, db = _dict(view.service.get("watchdog")), _dict(view.service.get("db"))
    said = {f"account.{a['id']}" for provider in APPS for a in _refused(view, provider)}
    said |= {"link.keys", "link.moves"}     # the link's own items say them, and sooner than the next report
    if view.linked or view.copied:          # everyday on a Linked Mac; on a copied one the item `copied` says it
        said.add("cc.signed_out")
    if watchdog.get("state") == "braked":
        said.add("service.ticks")
        yield _item("stuck", {"at": _num(_dict(watchdog.get("last")).get("at"))}, actions=[_diagnostics()])
    if _dict(db.get("quick_check")).get("result") == "damaged":
        said.add("db")
        yield _item("damaged", {"has_backup": (_num(db.get("backups")) or 0) > 0}, actions=[_diagnostics()])
    checks = [{"id": _text(check.get("id")), "text": _text(check.get("text")), "action": _text(check.get("action"))}
              for check in _rows(_dict(view.state.get("health")).get("checks"))
              if check.get("level") == "fail" and _text(check.get("id")) not in said]
    if checks:
        yield _item("health", {"n": len(checks), "checks": checks}, actions=[_diagnostics()])
    for alert in view.open_alerts("service"):
        if _text(alert.get("title")) and not (view.service and alert["title"] in TOLD_LIVE):
            yield _item("service", {"title": alert["title"], "text": _text(alert.get("message")),
                                    "at": _num(alert.get("at")), "alerts": [alert["id"]]},
                        key=f"alert:{alert['id']}", actions=[_dismiss_alert(alert)])


def _standing(view):
    """What stays as it is until someone changes it: banners without a number of their own."""
    if view.banner("self_protect"):
        yield _item("self_protect")
    if view.banner("read_only") or view.state.get("read_only") is True:
        yield _item("read_only")
    if view.paused:
        read = [at for a in view.accounts if (at := _num(a.get("last_good_at"))) is not None]
        yield _item("paused", {"at": max(read, default=None)},
                    actions=[_button("resume", "settings", refresh_paused=False)])
    for kind in ("demo", "safe_mode"):
        if view.banner(kind):
            yield _item(kind)


def _pc_import(view):
    block = _dict(view.state.get("move_import"))
    waiting, imports = _num(_dict(block.get("deferred")).get("count")) or 0, _rows(block.get("imports"))
    banner = view.banner("move_import")
    if not (waiting or imports or banner):
        return
    came = sum(_num(_dict(item.get("counts")).get(outcome)) or 0
               for item in imports for outcome in ("new", "updated", "filled", "deferred"))
    failed = sum(len(_rows(item.get("failures"))) for item in imports)
    text = _text(banner.get("message")) or next((_text(item.get("message")) for item in imports), None)
    yield _item("pc_import", {"n": max(came, waiting), "m": waiting + failed, "text": text},
                actions=[_button("review", "sheet", "import", "there")])


def _notices(view):
    """What the server says in its own words and leaves until dismissed."""
    for notice in _rows(view.state.get("notices")):
        key, message, level = _text(notice.get("id")), _text(notice.get("message")), _text(notice.get("level"))
        if key is None or message is None or notice.get("sticky") is not True:      # a passing one is the page's toast
            continue
        if message == view.report.get("summary"):        # the report of the same job already says it
            continue
        parts = SENTENCE.fullmatch(message.strip())
        title, rest = parts.groups() if parts else (message.strip(), None)
        yield _item("notice", {"title": title.removesuffix("."), "text": rest, "at": _num(notice.get("at"))},
                    key=f"notice:{key}", level=NOTICE_LEVELS.get(level, "info"),
                    actions=[_button("dismiss", "action", "dismiss", notice=key)])


# ---- linked Macs ----
# Each of these belongs to the Mac it is about: a Linked Mac shows some in its own list, some in the Main Mac's, and
# two in both (SPEC §8.6). What is done about the link is done at the Mac it concerns (§0A A5), so in a Mac's own list,
# which may travel in a deck, their buttons are for whoever sits there. That goes for Dismiss too: a Mac that claims an
# account it was never given must not be able to hide that (`claimed`).

def _link_down(view):
    if view.connection.get("state") == "offline":
        yield _item("link_down", {"main": view.main, "me": view.me, "heard_at": _num(view.connection.get("heard_at"))},
                    actions=[_button("try_again", "action", "link-retry", "here")])


def _version(mac):
    return tuple(int(part) for part in re.findall(r"\d+", _text(mac.get("version")) or ""))


def _versions(view):
    """Two Macs can't talk until one of them updates. The Main Mac's own list says it whichever Mac that is; a Linked
    Mac's own list only when it is this Mac: when it is the Main Mac, nothing is to be done here (DESIGN §0 point 25)."""
    if view.joined or view.linked:
        apart = [mac for mac in view.others
                 if mac.get("role") == "main" and view.connection.get("state") == "update_needed"]
    else:
        apart = [mac for mac in view.others if mac.get("state") == "update_needed" and view.role == "main"]
    here = next((mac for mac in view.macs if mac.get("this") is True), {})
    for there in apart:
        mine, theirs = _version(here), _version(there)
        if mine and theirs and mine != theirs:
            behind = mine < theirs
        else:                                   # versions that don't tell: the Mac the state marks, else the other one
            behind = here.get("state") == "update_needed" and there.get("state") != "update_needed"
        if view.linked and not view.joined and not behind:
            continue
        old, new = (here, there) if behind else (there, here)
        update = _button("update", "sheet", "update", "here" if view.joined else "there") if behind else None
        yield _item("link_version", {"mac": _text(old.get("name")), "old": _text(old.get("version")),
                                     "other": _text(new.get("name")), "new": _text(new.get("version"))},
                    key=_key("link_version", _ref(old)), actions=[update])


def _asked(view):
    """What this Mac asked the Main Mac to do and has no answer to yet."""
    for request in _rows(view.link.get("requests")):
        if _text(request.get("ref")):
            yield _item("request", {"main": view.main, "what": _text(request.get("text")),
                                    "since": _num(request.get("since")), "late": request.get("late") is True},
                        key=f"request:{request['ref']}")


def _moves(view):
    """Accounts this Mac gave away that nobody confirmed having. A new sign-in on its way to the Main Mac is `delivery`
    there, and joins these only once it can be forgotten."""
    for move in _rows(view.link.get("moves")):
        ref, other = _text(move.get("ref")), view.mac(move.get("to"))
        forget = "forget" in _list(move.get("actions"))
        if (ref is None or move.get("state") != "unknown" or view.me is None or view.mac(move.get("from")) != view.me
                or (move.get("kind") == "deliver" and not forget)):
            continue
        account = _text(move.get("account"))
        label = _text(move.get("label")) or view.by_id.get(account, {}).get("label") or account
        heard = next((_num(mac.get("heard_at")) for mac in view.others if mac["name"] == other), None)
        if heard is None and view.linked:       # ... which gave it to its only peer, the Main Mac
            heard = _num(view.connection.get("heard_at"))
        yield _item("move_unknown", {"label": label, "mac": other, "since": _num(move.get("since")), "heard_at": heard},
                    key=f"move_unknown:{ref}", provider=_app(move.get("provider")),
                    account=account if account in view.by_id else None,
                    actions=[_button("forget", "sheet", "forget-move", "there", move=ref) if forget else None])


def _quiet_macs(view):
    """A Linked Mac that holds an account and has been silent for days. The Main Mac's alert about it puts it away when
    it is dismissed or snoozed, and tells how long where the state doesn't."""
    for mac in view.others if view.role == "main" else ():
        heard, names = _num(mac.get("heard_at")), _holds(mac, view)
        alerts = [a for a in view.alerts if a.get("kind") == "link" and a.get("window") in ("mac_quiet", None)
                  and _text(a.get("id")) and _mac_of(a, view) is mac and (_num(a.get("at")) or 0) > (heard or 0)]
        if heard is None and alerts:
            heard = min(_num(a.get("at")) or view.now for a in alerts) - ALERT_HOLDER_UNHEARD
        if (mac.get("state") == "ok" or heard is None or view.now - heard < ALERT_HOLDER_UNHEARD
                or not (names or alerts) or any(view.put_away(a) for a in alerts)):
            continue
        names += [view.by_id[a["account"]]["label"] for a in alerts if _text(a.get("account")) in view.by_id]
        yield _item("mac_quiet", {"mac": mac["name"], "heard_at": heard, "names": list(dict.fromkeys(names)),
                                  "alerts": [a["id"] for a in alerts]}, key=f"mac_quiet:{_ref(mac)}",
                    actions=[_button("open_settings", "pane", "macs", "there")])


def _holds(mac, view):
    """The labels of the accounts a Mac holds; its `holds` lists {"account": id, …}, or labels."""
    labels = [view.by_id.get(_text(row.get("account")), {}).get("label") if isinstance(row, dict) else _text(row)
              for row in _list(mac.get("holds"))]
    return [label for label in labels if label]


def _mac_of(alert, view):
    """The Linked Mac an alert is about: the one its title begins with, else the one that holds its account."""
    named = [mac for mac in view.others if (_text(alert.get("title")) or "").startswith(mac["name"])]
    if named:
        return max(named, key=lambda mac: len(mac["name"]))         # "Mac" and "Mac mini"
    label = view.by_id.get(_text(alert.get("account")), {}).get("label")
    return next((mac for mac in view.others if label and label in _holds(mac, view)), None)


def _added(view):
    """Accounts that a Linked Mac brought, which this Mac doesn't use until the owner accepts them here (SPEC §0A A18
    point 1). One item for each, by its e-mail, what the proof showed: the label is the other Mac's word. So the owner
    decides about each, and a Mac in the wrong hands can't slip an account in beside one the owner knows, under one
    button. Not on a Linked Mac: the deck's accounts are the Main Mac's business, and only the Main Mac accepts."""
    for account in view.accounts if not view.linked else ():
        brought, app = account.get("brought"), _app(account.get("provider"))
        if not isinstance(brought, dict) or brought.get("accepted") is True or app is None:
            continue
        key = account["id"]
        yield _item("added", {"mac": view.linked_mac(brought.get("mac")), "email": _text(account.get("email")),
                              "label": account["label"], "main": view.me, "at": _num(brought.get("at"))},
                    key=f"added:{app}:{key}", provider=app, account=key,
                    actions=[_button("accept", "action", "link-accept", "there", provider=app, ids=[key]),
                             _button("remove", "sheet", "remove", "there", provider=app, id=key)])


def _linking(view):
    """What linking does with a new Mac's own sign-ins waits until someone confirms it, which only that Mac can (SPEC
    §0A A8); the Main Mac says where. `linked` ends with the `join` block, ten minutes after the code."""
    merge, join = _dict(view.link.get("merge")), _dict(view.link.get("join"))
    # Not for a row that changed while the plan still runs: its time hasn't come (a session uses the account), and
    # Review… would find nothing to review until the plan is `ready` again (two-Macs re-check R1).
    if view.linked and merge.get("state") in ("waiting", "ready"):
        yield _item("link_review", {"mac": view.me, "main": view.main}, key=_key("link_review", view.ref),
                    actions=[_button("review", "sheet", "merge", "there")])
    elif view.linked and merge.get("state") in ("running", "done") and join.get("state") == "done":
        yield _item("linked", {"main": view.main})
    for mac in view.others if view.role == "main" else ():
        if mac.get("review") is True:
            yield _item("link_review", {"mac": mac["name"], "main": view.me}, key=f"link_review:{_ref(mac)}")


def _link_news(view):
    """`link.notice`: [{"kind", "text", "provider", "account", "args", "actions"}], or one such object from a build that
    shows one at a time. Two kinds also have a connection state, which says it without a notice too."""
    notice = view.link.get("notice")
    notices = [notice] if isinstance(notice, dict) else _rows(notice)
    for kind, state in (("removed", "removed"), ("budget", "slowed")):
        if view.connection.get("state") == state and all(notice.get("kind") != kind for notice in notices):
            notices = [*notices, {"kind": kind, "text": view.connection.get("text")}]
    for notice in notices:
        kind, told = _text(notice.get("kind")), _dict(notice.get("args"))
        if kind is None or (view.linked and kind not in IN_BOTH and view.joined != (kind in OF_THE_MAIN_MAC)):
            continue
        app, account, text = _app(notice.get("provider")), _text(notice.get("account")), _text(notice.get("text"))
        label = _text(told.get("label")) or view.by_id.get(account, {}).get("label")
        labels = [name for name in _list(told.get("labels")) if _text(name)]
        main = None if view.role == "main" else view.mac(told.get("main")) or view.main
        about = {"provider": app, "account": account,
                 "actions": [_link_button(name, notice, view) for name in _list(notice.get("actions"))]}
        one = _key(app, account or label)                       # there is at most one of a kind for each account
        if kind == "keys_missing":
            # `waiting`: the keychain is locked, so nothing can be read, switched or saved until it is open.
            yield _item("keychain" if told.get("waiting") is True else "link_keys",
                        {"mac": view.mac(told.get("mac")) or view.me, "text": text}, **about)
        elif kind == "copied":              # with both ways on, whatever the notice names: only the owner can decide
            yield _item("copied", {"mac": view.mac(told.get("mac")), "text": text,
                                   "signed_in": [name for name in _list(told.get("signed_in")) if _app(name)]},
                        actions=[_button("use_here", "sheet", "link-copy-use", "there"),
                                 _button("join", "sheet", "link-join", "there")])
        elif kind == "relay_lost":
            yield _item("relay_lost", {"main": main, "deleted": told.get("deleted") is True, "text": text}, **about)
        elif kind == "claimed":
            # Made in a goodbye (`left`), it stands after that Mac has gone, which has no ref then (SPEC §0A A36). One
            # for which the Main Mac put nothing of its own away (`away` false) is an item of its own (A38 point 4).
            mac, left, unlent = view.mac(told.get("mac")), told.get("left") is True, told.get("away") is False
            yield _item("claimed", {"mac": mac, "main": view.main, "labels": labels, "text": text,
                                    **({"left": True} if left else {}), **({"away": False} if unlent else {})},
                        key=_key("claimed", "unlent" if unlent else None, mac if left else _ref_of((mac,), view)),
                        **about)
        elif kind == "unusable":
            giver, taker = view.mac(told.get("from")), view.mac(told.get("to"))
            yield _item("unusable", {"from": giver, "to": taker, "label": label, "text": text}, **about,
                        key=_key("unusable", app, view.ref if view.linked else _ref_of((giver, taker), view)))
        elif kind == "keeping":
            leave = told.get("leave") if told.get("leave") in LEAVE else None
            yield _item("keeping", {"label": label, "main": main, "reachable": told.get("reachable") is True,
                                    "why": _text(told.get("why")), "leave": leave, "pays": told.get("pays") is True,
                                    "text": text}, key=_key("keeping", one), **about)
        elif kind == "deliver":
            yield _item("delivery", {"label": label, "main": main, "me": view.me, "text": text},
                        key=_key("delivery", one), **about)
        elif kind == "recall":
            yield _item("recall", {"label": label, "main": main, "text": text}, key=_key("recall", one), **about)
        elif kind == "by_hand":
            have = {"retired": True, "coming": False}.get(_text(told.get("outcome")))
            yield _item("by_hand", {"label": label, "main": main, "me": view.me, "have": have, "text": text},
                        key=_key("by_hand", one), **about)
        elif kind == "swap":
            yield _item("swap", {"old": _text(told.get("old")), "new": _text(told.get("new")), "main": main,
                                 "text": text}, key=_key("swap", one), **about)
        elif kind == "restored":                # `signin`: what asks for a new sign-in; `labels` may then be empty
            signin = [name for name in _list(told.get("signin")) if _text(name)]
            yield _item("restored", {"mac": view.mac(told.get("mac")) or view.me, "other": view.mac(told.get("other")),
                                     "labels": labels, "signin": signin, "text": text}, **about)
        elif kind == "removed":
            yield _item("removed", {"main": main, "text": text}, **about)
        elif kind == "budget":
            until = [at for at in (_num(told.get("until")), _num(view.link.get("slowed_until"))) if at is not None]
            yield _item("slowed", {"main": main, "until": until[0] if until else None, "text": text}, **about)


def _ref_of(names, view):
    """The `ref` of the one among `names` that is another Mac."""
    return next((_ref(mac) for mac in view.others if mac["name"] in names), None)


def _link_button(name, notice, view):
    """A button the notice names (SPEC §8.1), if this build knows it."""
    where, app, account = "here" if view.joined else "there", _app(notice.get("provider")), _text(notice.get("account"))
    if name == "dismiss":                   # a claim's names its notice: the Mac and the kind (SPEC §0A A41 point 5)
        told = _dict(notice.get("args"))
        which = {"mac": told["ref"], "away": told.get("away") is not False} if (
            notice["kind"] == "claimed" and _text(told.get("ref"))) else {}
        return _button("dismiss", "action", "link-dismiss", where, kind=notice["kind"], **which)
    if name == "open_macs":
        return _button("open_settings", "pane", "macs", where)
    if name == "relay_again":
        return _button("relay_again", "sheet", "link-setup", where, again=True)
    if name == "stop":
        return _button("stop", "sheet", "link-stop", where)
    if name == "give_back" and account:
        return _button("give_back", "action", "link-give-back", where, account=account)
    if name == "lend_again" and app and view.linked:
        return _button("try_again", "action", "link-borrow", where, provider=app, again=True)
    if name == "lend_again" and app:
        told = _dict(notice.get("args"))
        other = _ref_of((view.mac(told.get("from")), view.mac(told.get("to"))), view)
        return _button("try_again", "action", "link-lend-again", where, mac=other, provider=app) if other else None
    return None


# ---- the Main Mac's list on a Linked Mac ----

def _known(button):
    """Whether a button of another list is one this build can draw."""
    does, args = (button.get("type"), button.get("name")), button.get("args")
    return (does in BUTTONS.get(_text(button.get("id")), ()) and isinstance(args, dict)
            and (does[0] != "url" or (_text(args.get("url")) or "").startswith("https://")))


def _again(button, where):
    return _button(button["id"], button["type"], button["name"], where, **button["args"])


def _open_here(view):
    """A sign-in for the shared deck runs on the Mac you sit at, whichever view it was started from. Its account goes by
    another id in the other list."""
    for item in _rows(_dict(view.state.get("own_needs")).get("items")):
        key, provider = _text(item.get("key")), item.get("provider")
        if key and item.get("kind") == "adding" and provider in ("claude_cli", "codex"):
            yield _item("adding", _dict(item.get("args")), key=key, provider=provider,
                        actions=[_again(button, "here") for button in _rows(item.get("actions")) if _known(button)])


def _from_the_deck(view):
    """The Main Mac's own items, as far as this build knows them: that Mac may run a newer one. What its list says about
    the Mac you sit at is left out: this Mac's own list says it, with the button. Not so `claimed`, which only the Main
    Mac knows. A button that only works there stays, for the page to draw off and to say where it works (DESIGN §5.1).
    Without a fresh word from the Main Mac nobody knows whether a job still runs, and its readings are old only because
    nothing came, which the item about that says (`stale` would say it in the present tense). Its advice to switch goes
    too: the account may have run out or lost its login since, and nothing can be switched there now. While the two
    can't talk, no deck is shown at all."""
    apart = view.connection.get("state") == "update_needed"
    for item in _rows(_dict(view.state.get("needs")).get("items")) if not apart else ():
        key, kind, level, provider = (_text(item.get(part)) for part in ("key", "kind", "level", "provider"))
        known = kind in KINDS and level in LEVELS and KINDS[kind] in (None, level) and provider in (None, *APPS)
        if (key is None or not known or (view.ref and key.endswith(f":{view.ref}") and kind != "claimed")
                or (view.silent and (level == "wait" or kind in ("reconfirm", "stale", "use_it", "suggest_switch")))):
            continue
        yield _item(kind, _dict(item.get("args")), key=key, level=level, provider=provider, account=item.get("account"),
                    actions=[_again(button, button["where"]) for button in _rows(item.get("actions"))
                             if _known(button) and button.get("where") in WHERE])


# ---- the list ----

OF_THE_LINK = (_versions, _moves, _quiet_macs, _linking, _added, _link_news)
SOURCES = (_recover, _all_out, _report, _standing, _itself, _signed_out, _signins_end, _job, _runway, _stopped,
           _incidents, _stale, _agy, _adding, _tips, _pc_import, _notices) + OF_THE_LINK
JOINED = (_link_down, _versions, _asked, _link_news, _open_here, _from_the_deck)


def build(state, *, now):
    """The `needs` of the Mac that `state` describes."""
    state = _dict(state)
    link = _dict(state.get("link"))
    if _dict(link.get("view")).get("this") is False:    # the Main Mac's view on a Linked Mac: its list came in the deck
        return join(state.get("needs"), link, now=now)
    view, sources = _View(state, now), SOURCES
    if view.copied:         # the moves and the Macs in it are the business of the Mac it was copied from
        sources = [source for source in SOURCES if source is _link_news or source not in OF_THE_LINK]
    return _listed(_gather(sources, view))


def join(theirs, link, *, now, mine=None):
    """The Main Mac's `needs` as a Linked Mac shows it: `theirs`, the list in its deck, and what only this Mac knows,
    how its `link` to the Main Mac is. `mine` is this Mac's own list: a sign-in that is open here for the shared deck
    then stands in both."""
    view = _View({"link": link, "needs": theirs, "own_needs": mine}, now, joined=True)
    return _listed(_gather(JOINED, view), works=("here",) if view.silent else ("any", "here"))


def _gather(sources, view):
    items = []
    for source in sources:
        try:
            for item in source(view):
                items.append(item)
        except Exception:       # another build's state can hold what nothing here foresaw: a part is lost, not the list
            continue
    return items


def _listed(items, *, works=WHERE):
    """The list: each key once, in order, counted, with its one blue button. `works`: the buttons that can be pressed on
    this Mac now, by their `where`. No other is a way on."""
    by_key = {}
    for item in items:
        by_key.setdefault(item["key"], item)
    place = {kind: index for index, kind in enumerate(KINDS)}
    items = sorted(by_key.values(), key=lambda item: (LEVELS.index(item["level"]), place[item["kind"]]))
    for button in (button for item in items for button in item["actions"] if button["id"] == BLUE.get(item["kind"])):
        if button["where"] in works:
            button["primary"] = True
            break
    return {"count": sum(item["level"] in COUNTED for item in items), "items": items}
