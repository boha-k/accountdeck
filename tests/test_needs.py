"""What needs the owner (accountdeck/needs.py): the one list the window, the menu, the dot in the menu bar and the picker
show. An item that is lost is a sign-in that ends unnoticed or a switch nobody recovers; one that is wrong is an alarm
that teaches the owner to look away. The states are small and made by hand, with only the parts their items come from.
"""
import copy
import json
import unittest
from unittest import mock

from tests.helpers import SyntheticTestCase, new_uuid, terminal_login

from accountdeck import alerts, contract, needs
from accountdeck.engine import STALL_READ
from accountdeck.link.protocol import REMOTE_ACTIONS

NOW = 1_797_000_000.0
HOUR, DAY = 3600, 86400
STUDIO, BOOK, AIR = "Mac Studio", "MacBook Pro", "MacBook Air"
REFS = {STUDIO: "mac_5d0001", BOOK: "mac_b00002", AIR: "mac_a10003"}
BLUE = {"recover", "all_out", "link_down", "link_version", "signins_end"}        # whose button may be the blue one
# (app, account) of the items `every_item` lists, by key or kind; both are None for the rest.
ABOUT = {
    ("claude_cli", None): "all_out runway stopped outage degraded stale unusable delivery by_hand swap",
    ("claude_cli", "alpha"): "keeping recall adding:claude_cli",
    ("claude_cli", "beta"): "signed_out:claude_cli signins_end move_unknown job_failed job use_it",
    ("codex", "delta"): "added",
    ("claude", None): "recover:claude adding:claude", ("claude", "alpha"): "signed_out:claude",
    ("claude", "beta"): "switch_failed reconfirm switching suggest_switch switched",
    ("antigravity", None): "recover:antigravity agy_missing agy_store adding:antigravity",
    ("antigravity", "gem"): "signed_out:antigravity op:op_2",
}


# ---- small states ----

def account(label, provider="claude_cli", *, left=60, reset=NOW + 30 * HOUR, **parts):
    """An account as the state has it, with one weekly limit. Its id is its label in lower case."""
    weekly = {"id": "seven_day", "left": left, "reset": reset, "state": "out" if left == 0 else "live", "blocked": None}
    return {"id": label.lower(), "provider": provider, "label": label, "saved": True, "owner": "v2", "active": False,
            "switchable": True, "credential": {"state": "fresh"}, "last_good_at": NOW - 60, "windows": [weekly],
            "other_windows": [], **parts}


def state(*accounts, terminal=None, agy=None, link=None, **parts):
    return {"now": NOW, "ready": True, "accounts": list(accounts),
            "providers": {"claude_cli": terminal or {}, "antigravity": agy or {}},
            "link": link or {"role": "standalone", "this_mac": {"name": STUDIO, "ref": None}}, **parts}


def linked(role, *, this=True, macs=(BOOK,), **parts):
    """The `link` block (SPEC §8.1) on the Mac Studio, the Main Mac, or on the MacBook Pro linked to it. With `this`
    false it belongs to the Mac Studio's view on the MacBook Pro."""
    me = STUDIO if role == "main" else BOOK
    seen = me if this else STUDIO
    rows = [{"ref": REFS[name], "name": name, "role": "main" if name == STUDIO else "linked", "this": name == me,
             "state": "ok", "version": "2.4.0", "heard_at": None if name == me else NOW - 5, "holds": [],
             "review": False} for name in (STUDIO, *macs)]
    return {"role": role, "this_mac": {"name": me, "ref": REFS[me]},
            "main": {"name": STUDIO, "ref": REFS[STUDIO]} if role == "linked" else None,
            "view": {"ref": REFS[seen], "name": seen, "this": this, "role": "main" if seen == STUDIO else "linked"},
            "connection": {"state": "ok", "heard_at": NOW - 5}, "remote_actions": role == "linked", "macs": rows,
            "moves": [], "requests": [], "join": None, "merge": None, "notice": [], "slowed_until": None, **parts}


def on_a_copy(**args):
    """The `link` block on a Mac whose data came from the MacBook Pro: that of a Mac without a link (SPEC §8.1)."""
    return {**linked("linked"), "role": "standalone", "this_mac": {"name": AIR, "ref": None}, "main": None, "macs": [],
            "view": {"ref": None, "name": AIR, "this": True, "role": "standalone"}, "remote_actions": False,
            "connection": {"state": "copied", "heard_at": None}, "notice": [told("copied", mac=BOOK, **args)]}


def brought(label, provider="claude_cli", *, by=BOOK, accepted=False, **parts):
    """An account that a Linked Mac brought to the Main Mac, with the e-mail its proof showed (SPEC §0A A18 1)."""
    return account(label, provider, **{"email": f"{label.lower()}@example.test",
                                       "brought": {"mac": REFS[by], "at": NOW - HOUR, "accepted": accepted}, **parts})


def told(kind, *actions, provider=None, account=None, **args):
    """An entry of `link.notice`."""
    return {"kind": kind, "level": "info", "text": f"About {kind}.", "provider": provider, "account": account,
            "args": args, "actions": list(actions)}


def alert(kind, label=None, *, title="A title", window="seven_day", **parts):
    return {"id": f"al_{len(kind)}", "kind": kind, "level": "warning", "account": label and label.lower(),
            "window": window, "title": title, "message": "A message.", "at": NOW - HOUR, "snoozed_until": None,
            "dismissed": False, **parts}


def banner(kind, **parts):
    return {"kind": kind, "title": "A title", "message": "A message.", "actions": [], "provider": None, "link": None,
            **parts}


def due(label, ends_in, state):
    return {"id": label.lower(), "label": label, "ends_at": NOW + ends_in, "state": state}


def report(**parts):
    return {"op": "op_1", "kind": "switch", "provider": "claude", "account": "beta", "label": "Beta",
            "finished": NOW - 60, "outcome": "success", "verified": "verified", "verify_reason": None,
            "summary": "Claude is now signed in as Beta.", "error": None, **parts}


def pending(**parts):
    return {"id": "op_1", "kind": "switch", "provider": "claude", "account": "beta", "label": "Beta",
            "phase": "waiting_idle", "message": "Waiting for Claude to finish", "cancellable": True,
            "started": NOW - 60, "waiting_on": [], "steps": [], **parts}


def move(giver, kind="lend", **parts):
    return {"ref": "mv_1", "kind": kind, "account": None, "label": "Beta", "provider": "claude_cli", "from": giver,
            "to": STUDIO if giver == BOOK else BOOK, "state": "unknown", "since": NOW - HOUR, "actions": [], **parts}


def check(key, level="fail"):
    return {"id": key, "level": level, "text": "A check.", "action": "Do this."}


def press(button, type_, name, where="any", /, **args):
    """A button, as `every_item` lists them."""
    return button, type_, name, args, where


def every_item():
    """(kind, key, its `args`, its buttons, a state that has this one item): what the surfaces build on, as
    P9-contract.md has it."""
    alpha, beta = account("Alpha", active=True), account("Beta")
    desktop = (account("Alpha", "claude", active=True), account("Beta", "claude"))
    gem = {"id": "gem", "label": "Gem", "email": "gem@example.test", "saved": True, "active": True, "error": None}
    agy = {"installed": True, "accounts": [gem]}

    cancel, dismissed = press("cancel", "action", "cancel", op="op_1"), press("dismiss", "action", "dismiss-report")
    use_reset = press("use_reset", "sheet", "use-reset", provider="claude_cli", ids=["beta"])
    diagnostics = press("diagnostics", "sheet", "diagnostics", "there")
    open_macs = press("open_settings", "pane", "macs", "there")
    status_page = press("status_page", "url", None, "here", url="https://status.example")

    def main(*notice, **parts):
        return state(alpha, beta, link=linked("main", notice=list(notice), **parts))

    def book(*notice, **parts):
        return state(alpha, link=linked("linked", notice=list(notice), **parts))

    def studio(*notice, **parts):
        """The Mac Studio's view on the MacBook Pro."""
        return state(link=linked("linked", this=False, notice=list(notice), **parts))

    def versions(main, other):
        link = linked("main")
        link["macs"][0]["version"] = main
        link["macs"][1].update(version=other, state="update_needed")
        return state(link=link)

    def incident(level):
        status = {"level": level, "incident": {"title": "Elevated errors"}}
        page = banner(level, provider="claude_cli", link="https://status.example")
        return state(alpha, terminal={"status": status}, banners=[page])

    review, quiet = linked("main"), linked("main", macs=(BOOK, AIR))
    review["macs"][1]["review"] = True
    quiet["macs"][2].update(state="offline", heard_at=NOW - 4 * DAY,
                            holds=[{"account": "beta", "provider": "claude_cli"}])
    held = {"provider": "claude_cli", "account": "alpha", "main": STUDIO, "label": "Alpha"}
    by_hand = {"provider": "claude_cli", "main": STUDIO, "label": "Gamma"}
    refused = told("unusable", "lend_again", provider="claude_cli", label="Beta", **{"from": STUDIO, "to": BOOK})

    return (
        # ---- bad ----
        ("keychain", "keychain", {"mac": STUDIO, "text": "About keys_missing."}, [open_macs],
         main(told("keys_missing", "open_macs", mac=STUDIO, waiting=True))),
        ("keychain", "keychain", {"mac": BOOK, "text": "About keys_missing."},
         [press("open_settings", "pane", "macs", "here")],
         studio(told("keys_missing", "open_macs", mac=BOOK, waiting=True))),
        ("copied", "copied", {"mac": BOOK, "signed_in": ["codex"], "text": "About copied."},
         [press("use_here", "sheet", "link-copy-use", "there"), press("join", "sheet", "link-join", "there")],
         state(link=on_a_copy(signed_in=["codex"]))),
        ("recover", "recover:claude",
         {"from": "Alpha", "to": "Beta", "title": "A title", "text": "A message.", "reason": "Claude is open."},
         [press("recover", "sheet", "recover", provider="claude")],
         state(*desktop, recovery={"pending": True, "provider": "claude", "from": "Alpha", "to": "Beta"},
               banners=[banner("recovery")], report=report(verified="failed", verify_reason="Claude is open."))),
        ("recover", "recover:antigravity",
         {"from": "Gem", "to": "new@example.test", "title": None, "text": None, "reason": None},
         [press("recover", "sheet", "recover", provider="antigravity")],
         state(agy={**agy, "recovery": {"before": "gem@example.test", "after": "new@example.test"}})),
        ("all_out", "all_out", {"n": 2, "label": "Beta", "at": NOW + HOUR, "resets": [{"id": "beta", "label": "Beta"}]},
         [use_reset], state(account("Alpha", active=True, left=0, reset=NOW + 2 * HOUR),
                            account("Beta", left=0, reset=NOW + HOUR, resets={"can_use": True}))),
        ("switch_failed", "op:op_1", {"label": "Beta", "in_use": "Alpha", "reason": "Claude didn't open.", "at": NOW - 60},
         [dismissed], state(*desktop, report=report(outcome="failed", error={"message": "Claude didn't open."}))),
        ("self_protect", "self_protect", {}, [], state(banners=[banner("self_protect")])),
        ("stuck", "stuck", {"at": NOW - 9}, [diagnostics],
         state(service={"watchdog": {"state": "braked", "last": {"at": NOW - 9}}})),
        ("damaged", "damaged", {"has_backup": True}, [diagnostics],
         state(service={"db": {"quick_check": {"result": "damaged"}, "backups": 2}})),
        ("damaged", "damaged", {"has_backup": False}, [diagnostics],
         state(service={"db": {"quick_check": {"result": "damaged"}, "backups": 0}})),
        ("health", "health", {"n": 1, "checks": [{"id": "vault", "text": "A check.", "action": "Do this."}]}, [diagnostics],
         state(health={"checks": [check("vault"), check("agy", "warn")]})),

        # ---- warn ----
        ("link_down", "link_down", {"main": STUDIO, "me": BOOK, "heard_at": NOW - 2 * HOUR},
         [press("try_again", "action", "link-retry", "here")],
         studio(connection={"state": "offline", "heard_at": NOW - 2 * HOUR}, remote_actions=False)),
        ("link_version", "link_version:mac_b00002", {"mac": BOOK, "old": "2.4.0", "other": STUDIO, "new": "2.10.0"}, [],
         versions("2.10.0", "2.4.0")),
        ("link_version", "link_version:mac_5d0001", {"mac": STUDIO, "old": "2.4.0", "other": BOOK, "new": "2.10.0"},
         [press("update", "sheet", "update", "there")], versions("2.4.0", "2.10.0")),
        ("signed_out", "signed_out:claude_cli",
         {"n": 1, "accounts": [{"id": "beta", "label": "Beta"}], "in_use": False, "alerts": ["al_18"]},
         [press("sign_in", "sheet", "renew", provider="claude_cli", ids=["beta"])],
         state(alpha, beta, terminal={"signin_due": [due("Beta", DAY, "needs_signin")]}, alerts=[
             alert("credential_expired", "Beta"), alert("credential_expired", "Beta", id="al_1", dismissed=True),
             alert("credential_expired", "Alpha", id="al_2"), alert("low", "Beta", snoozed_until=NOW + 1)])),
        ("signed_out", "signed_out:claude",
         {"n": 1, "accounts": [{"id": "alpha", "label": "Alpha"}], "in_use": True, "alerts": []},
         [press("sign_in", "sheet", "renew", "there", provider="claude", ids=["alpha"])],
         state({**desktop[0], "credential": {"state": "reauth_required"}})),
        ("signed_out", "signed_out:antigravity",
         {"n": 1, "accounts": [{"id": "gem", "label": "Gem"}], "in_use": True, "alerts": []},
         [press("sign_in", "sheet", "renew", "there", provider="antigravity", ids=["gem"])],
         state(agy={**agy, "accounts": [{**gem, "error": {"code": "reauth_required"}}]})),
        ("signins_end", "signins_end", {"n": 1, "accounts": [{"id": "beta", "label": "Beta", "ends_at": NOW + DAY}]},
         [press("renew", "sheet", "renew", provider="claude_cli", ids=["beta"])],
         state(alpha, beta, terminal={"signin_due": [due("Beta", DAY, "soon")]})),
        ("reconfirm", "op:op_1", {"label": "Beta", "text": "A session started."},
         [cancel, press("review", "sheet", "switch", provider="claude", id="beta", op="op_1")],
         state(*desktop, pending=pending(phase="needs_reconfirm", message="A session started."))),
        ("runway", "runway", {"runs_out_at": NOW + DAY, "reset_at": NOW + 3 * DAY, "reset_label": "Beta",
                              "resets": [{"id": "beta", "label": "Beta"}]}, [use_reset],
         state(alpha, {**beta, "resets": {"can_use": True}}, terminal={"runway": {
             "runs_out_at": NOW + DAY, "next_refill_at": NOW + 2 * DAY, "refill_after_out_at": NOW + 3 * DAY,
             "refill_label": "Beta", "confidence": "ok"}})),
        ("stopped", "stopped", {"n": 1, "wait": False, "in_use": "Alpha", "sessions": [
            {"name": "api", "project": "~/api", "kind": "session", "at": NOW - 90}]},
         [press("hide", "action", "hide-stopped", sessions=["s1"])],
         state(alpha, terminal={"watch": {"stopped": [
             {"session": "s1", "name": "api", "project": "~/api", "kind": "session", "at": NOW - 90, "hidden": False}]}})),
        ("outage", "outage:anthropic", {"providers": ["claude_cli"], "title": "Elevated errors"}, [status_page],
         incident("outage")),
        ("stale", "stale", {"at": NOW - HOUR, "providers": ["claude_cli"], "error": "network"},
         [press("try_again", "action", "refresh")],
         state({**alpha, "last_good_at": NOW - HOUR, "error": {"code": "network"}})),
        ("agy_missing", "agy_missing", {"mac": STUDIO}, [], state(agy={**agy, "installed": False})),
        ("agy_store", "agy_store", {"reason": "locked", "text": "It is locked."}, [],
         state(agy={**agy, "store": {"state": "unknown", "reason": "locked", "message": "It is locked."}})),
        ("service", "alert:al_7", {"title": "A title", "text": "A message.", "at": NOW - HOUR, "alerts": ["al_7"]},
         [press("dismiss", "action", "dismiss-alert", alert="al_7")],
         state(alerts=[alert("service")], service={"watchdog": {"state": "ok"}})),
        ("link_keys", "link_keys", {"mac": BOOK, "text": "About keys_missing."}, [open_macs],
         book(told("keys_missing", "open_macs", mac=BOOK, waiting=False))),
        ("relay_lost", "relay_lost", {"main": None, "deleted": False, "text": "About relay_lost."},
         [press("relay_again", "sheet", "link-setup", "there", again=True)],
         main(told("relay_lost", "relay_again", main=STUDIO, deleted=False))),
        ("relay_lost", "relay_lost", {"main": None, "deleted": True, "text": "About relay_lost."},
         [press("stop", "sheet", "link-stop", "there")], main(told("relay_lost", "stop", main=STUDIO, deleted=True))),
        ("relay_lost", "relay_lost", {"main": STUDIO, "deleted": True, "text": "About relay_lost."}, [open_macs],
         book(told("relay_lost", "open_macs", main=STUDIO, deleted=True))),
        ("claimed", "claimed:mac_b00002", {"mac": BOOK, "main": STUDIO, "labels": ["Beta"], "text": "About claimed."},
         [open_macs, press("dismiss", "action", "link-dismiss", "there", kind="claimed")],
         # Its alert, which any Mac can dismiss, was only the notification.
         state(alpha, beta, alerts=[alert("link", title=f"{BOOK} says it has Beta", window="claimed", dismissed=True)],
               link=linked("main", notice=[told("claimed", "open_macs", "dismiss", mac=BOOK, labels=["Beta"])]))),
        ("added", "added:codex:delta",
         {"mac": BOOK, "email": "delta@example.test", "label": "Delta", "main": STUDIO, "at": NOW - HOUR},
         [press("accept", "action", "link-accept", "there", provider="codex", ids=["delta"]),
          press("remove", "sheet", "remove", "there", provider="codex", id="delta")],
         state(alpha, beta, brought("Delta", "codex"), link=linked("main"))),
        ("unusable", "unusable:claude_cli:mac_b00002",
         {"from": STUDIO, "to": BOOK, "label": "Beta", "text": "About unusable."},
         [press("try_again", "action", "link-lend-again", "there", mac="mac_b00002", provider="claude_cli")],
         main(refused)),
        ("unusable", "unusable:claude_cli:mac_b00002",
         {"from": STUDIO, "to": BOOK, "label": "Beta", "text": "About unusable."},
         [press("try_again", "action", "link-borrow", "there", provider="claude_cli", again=True)],
         book(refused)),
        ("keeping", "keeping:claude_cli:alpha",
         {"label": "Alpha", "main": STUDIO, "reachable": True, "why": "None has room.", "leave": "out", "pays": True,
          "text": "About keeping."}, [],
         book(told("keeping", why="None has room.", reachable=True, leave="out", pays=True, **held))),
        ("move_unknown", "move_unknown:mv_1", {"label": "Beta", "mac": BOOK, "since": NOW - HOUR, "heard_at": NOW - 5},
         [press("forget", "sheet", "forget-move", "there", move="mv_1")],
         main(moves=[move(STUDIO, account="beta", label=None, actions=["forget"])])),
        ("mac_quiet", "mac_quiet:mac_a10003",
         {"mac": AIR, "heard_at": NOW - 4 * DAY, "names": ["Beta"], "alerts": ["al_4"]}, [open_macs],
         state(alpha, beta, link=quiet, alerts=[alert("link", title=f"{AIR} is away", window="mac_quiet")])),
        ("job_failed", "op:op_1", {"job": "remove", "label": "Beta", "text": "It couldn't be removed.", "at": NOW - 60},
         [dismissed], state(alpha, report=report(kind="remove", provider="claude_cli", outcome="failed",
                                                 summary="It couldn't be removed."))),

        # ---- wait ----
        ("switching", "op:op_1",
         {"label": "Beta", "phase": "waiting_idle", "text": "Waiting for Claude to finish",
          "sessions": [{"name": "Refactor billing", "status": "busy"}]},
         [cancel, press("switch_now", "sheet", "interrupt", op="op_1", provider="claude", id="beta")],
         state(*desktop, pending=pending(waiting_on=[{"name": "Refactor billing", "status": "busy"}]))),
        ("switching", "op:op_1", {"label": "Beta", "phase": "stopping", "text": "Closing Claude", "sessions": []}, [],
         state(*desktop, pending=pending(phase="stopping", message="Closing Claude", cancellable=False))),
        ("switching", "op:op_2",
         {"label": "Gem", "phase": "waiting_idle", "text": "Waiting for agy to close", "sessions": []},
         [press("cancel", "action", "cancel", op="op_2")],
         state(agy=agy, pending=pending(id="op_2", provider="antigravity", account="gem", label="Gem", steps=[
             {"label": "Checking", "status": "done"}, {"label": "Waiting for agy to close", "status": "active"}]))),
        ("adding", "adding:claude", {"phase": "signing_in", "expires_at": NOW + 800, "label": None, "text": None},
         [press("cancel", "sheet", "cancel-login", "there", provider="claude"),
          press("finish", "sheet", "add", "there", provider="claude")],
         state(login={"provider": "claude", "expires": NOW + 800})),
        ("adding", "adding:claude_cli",
         {"phase": "waiting_exit", "expires_at": None, "label": "Alpha", "text": "Close it."},
         [press("cancel", "action", "cancel-login", "there", provider="claude_cli")],
         state(alpha, terminal={"enrollment": {"phase": "waiting_exit", "account": "alpha", "message": "Close it."}})),
        ("adding", "adding:antigravity", {"phase": "restoring", "expires_at": None, "label": None, "text": None}, [],
         state(agy={**agy, "enrollment": {"phase": "restoring", "account": None, "expires": None}})),
        ("job", "op:op_1", {"job": "use-reset", "label": "Beta", "text": "Using a limit reset."}, [],
         state(alpha, pending=pending(kind="use-reset", provider="claude_cli", message="Using a limit reset.",
                                      cancellable=False))),
        ("request", "request:rq_1",
         {"main": STUDIO, "what": "Switch terminals to Beta", "since": NOW - 70, "late": True}, [],
         studio(requests=[{"ref": "rq_1", "text": "Switch terminals to Beta", "since": NOW - 70, "late": True}])),
        ("delivery", "delivery:claude_cli:Gamma", {"label": "Gamma", "main": STUDIO, "me": BOOK, "text": "About deliver."},
         [], studio(told("deliver", **by_hand))),

        # ---- info ----
        ("use_it", "alert:al_6", {"label": "Beta", "at": NOW + 2 * HOUR, "left": 60, "alerts": ["al_6"]},
         [press("switch", "sheet", "switch", provider="claude_cli", id="beta"),
          press("dismiss", "action", "dismiss-alert", alert="al_6")],
         state(alpha, account("Beta", reset=NOW + 2 * HOUR), alerts=[alert("use_it", "Beta")])),
        ("suggest_switch", "alert:al_14", {"label": "Beta", "left": 60, "from": "Alpha", "alerts": ["al_14"]},
         [press("switch", "sheet", "switch", provider="claude", id="beta"),
          press("dismiss", "action", "dismiss-alert", alert="al_14")],
         state(*desktop, alerts=[alert("suggest_switch", "Alpha")],
               now_band={"best": {"claude": {"account": "beta", "suggest_switch": True, "headroom": 60.0}}})),
        ("paused", "paused", {"at": NOW - 60}, [press("resume", "settings", None, refresh_paused=False)],
         state(alpha, banners=[banner("paused")])),
        ("degraded", "degraded:anthropic", {"providers": ["claude_cli"], "title": "Elevated errors"}, [status_page],
         incident("degraded")),
        ("read_only", "read_only", {}, [], state(read_only=True)),
        ("pc_import", "pc_import", {"n": 12, "m": 2, "text": "12 accounts came."},
         [press("review", "sheet", "import", "there")],
         state(move_import={"deferred": {"count": 1}, "imports": [{
             "counts": {"new": 8, "updated": 1, "filled": 2, "deferred": 1}, "failures": [{"label": "Eta"}],
             "message": "12 accounts came."}]})),
        ("link_review", "link_review:mac_b00002", {"mac": BOOK, "main": STUDIO},
         [press("review", "sheet", "merge", "there")], book(merge={"state": "ready", "rows": []})),
        ("link_review", "link_review:mac_b00002", {"mac": BOOK, "main": STUDIO}, [], state(link=review)),
        ("recall", "recall:claude_cli:alpha", {"label": "Alpha", "main": STUDIO, "text": "About recall."},
         [press("give_back", "action", "link-give-back", "there", account="alpha")],
         book(told("recall", "give_back", **held))),
        ("by_hand", "by_hand:claude_cli:Gamma",
         {"label": "Gamma", "main": STUDIO, "me": BOOK, "have": True, "text": "About by_hand."}, [],
         book(told("by_hand", outcome="retired", **by_hand))),
        ("by_hand", "by_hand:claude_cli:Gamma",
         {"label": "Gamma", "main": STUDIO, "me": BOOK, "have": False, "text": "About by_hand."}, [],
         book(told("by_hand", outcome="coming", **by_hand))),
        ("swap", "swap:claude_cli", {"old": "Beta", "new": "Gamma", "main": STUDIO, "text": "About swap."},
         [press("dismiss", "action", "link-dismiss", "there", kind="swap")],
         book(told("swap", "dismiss", provider="claude_cli", main=STUDIO, old="Beta", new="Gamma"))),
        ("restored", "restored",
         {"mac": BOOK, "labels": ["Delta"], "signin": ["Zeta", "Eta"], "other": STUDIO, "text": "About restored."},
         [press("dismiss", "action", "link-dismiss", "there", kind="restored")],
         book(told("restored", "dismiss", mac=REFS[BOOK], labels=["Delta"], signin=["Zeta", "Eta"], other=REFS[STUDIO]))),
        # §0A A31 point 2: nothing put away, and one account asks for a new sign-in
        ("restored", "restored", {"mac": BOOK, "labels": [], "signin": ["Zeta"], "other": None, "text": "About restored."},
         [press("dismiss", "action", "link-dismiss", "there", kind="restored")],
         book(told("restored", "dismiss", mac=REFS[BOOK], labels=[], signin=["Zeta"], other=None))),
        ("removed", "removed", {"main": STUDIO, "text": "About removed."},
         [press("dismiss", "action", "link-dismiss", "there", kind="removed")],
         state(alpha, link={"role": "standalone", "connection": {"state": "removed"},
                            "notice": [told("removed", "dismiss", main=STUDIO)]})),
        ("slowed", "slowed", {"main": None, "until": NOW + HOUR, "text": "About budget."}, [],
         main(told("budget", until=NOW + HOUR))),
        ("demo", "demo", {}, [], state(banners=[banner("demo")])),
        ("safe_mode", "safe_mode", {}, [], state(banners=[banner("safe_mode")])),

        # ---- good, and the server's own words ----
        ("switched", "op:op_1", {"label": "Beta", "at": NOW - 60, "verified": True, "from": "Alpha",
                                 "text": "Claude is now signed in as Beta."},
         [press("undo", "sheet", "switch", provider="claude", id="alpha"), dismissed],
         state(*desktop, report=report(undo={"provider": "claude", "account": "alpha"}))),
        ("switched", "op:op_1", {"label": "Beta", "at": NOW - 60, "verified": False, "from": None,
                                 "text": "Claude is now signed in as Beta."},
         [press("check_again", "action", "verify"), dismissed], state(*desktop, report=report(verified="unconfirmed"))),
        ("linked", "linked", {"main": STUDIO}, [], book(merge={"state": "done", "rows": []}, join={"state": "done"})),
        ("notice", "notice:n_1", {"title": "Beta was put aside", "text": "Sign in again to use it.", "at": NOW},
         [press("dismiss", "action", "dismiss", notice="n_1")],
         state(notices=[{"id": "n_1", "level": "warning", "message": "Beta was put aside. Sign in again to use it.",
                         "at": NOW, "sticky": True}])),
    )


class NeedsTests(unittest.TestCase):
    def checked(self, block):
        """The list, after the contract had its say."""
        found = contract._Report()
        contract._check_needs(block, found)
        self.assertEqual(found.items, [])
        self.assertLessEqual(len(self.blue(block)), 1)
        json.dumps(block, allow_nan=False)
        return block

    def items(self, given):
        return self.checked(needs.build(given, now=NOW))["items"]

    def kinds(self, given):
        return [item["kind"] for item in self.items(given)]

    def blue(self, block):
        """The kind of the item for each button that is lit."""
        return [item["kind"] for item in block["items"] for button in item["actions"] if button["primary"]]

    def test_every_item_with_the_key_values_and_buttons_the_surfaces_build_on(self):
        about = {name: pair for pair, names in ABOUT.items() for name in names.split()}
        for kind, key, args, buttons, given in every_item():
            with self.subTest(kind, key=key):
                block = self.checked(needs.build(given, now=NOW))
                (item,) = block["items"]
                self.assertEqual((item["kind"], item["key"], item["args"]), (kind, key, args))
                self.assertEqual((item["provider"], item["account"]), about.get(key) or about.get(kind) or (None, None))
                self.assertEqual([tuple(button[part] for part in ("id", "type", "name", "args", "where"))
                                  for button in item["actions"]], buttons)
                self.assertEqual(self.blue(block), [kind] if buttons and kind in BLUE else [])
                for button in item["actions"]:
                    self.assertIn((button["type"], button["name"]), needs.BUTTONS[button["id"]])
                    if button["type"] == "action" and button["where"] == "any":     # the Main Mac refuses any other
                        self.assertIn(button["name"], REMOTE_ACTIONS)
        self.assertEqual({kind for kind, *_ in every_item()}, set(needs.KINDS))
        actions = {name for does in needs.BUTTONS.values() for type_, name in does if type_ == "action"}
        self.assertLessEqual(actions, set(contract.ACTIONS))

    def test_the_order_the_count_and_the_one_blue_button(self):
        accounts = [account("Alpha", "claude", active=True), account("Beta", "claude"), account("Gamma"),
                    account("Delta")]
        given = state(*accounts, report=report(), pending=pending(id="op_2"), recovery={"pending": True},
                      banners=[banner("demo"), banner("paused"), banner("recovery")],
                      terminal={"signin_due": [due("Gamma", -1, "ended"), due("Delta", DAY, "soon")]},
                      notices=[{"id": "n_1", "level": "critical", "message": "It broke.", "at": NOW, "sticky": True}])
        block = self.checked(needs.build(given, now=NOW))
        self.assertEqual([(item["level"], item["kind"]) for item in block["items"]], [
            ("bad", "recover"), ("bad", "notice"), ("warn", "signed_out"), ("warn", "signins_end"),
            ("wait", "switching"), ("info", "paused"), ("info", "demo"), ("good", "switched")])
        self.assertEqual((block["count"], self.blue(block)), (4, ["recover"]))      # a job, news, a result: nobody needed
        # `copied` has two ways on, and the owner reads both: neither is lit, also when nothing else in the list is.
        block = self.checked(needs.build({**given, "link": on_a_copy()}, now=NOW))
        self.assertEqual((block["items"][0]["kind"], self.blue(block)), ("copied", ["recover"]))
        self.assertEqual(self.blue(needs.build(state(link=on_a_copy()), now=NOW)), [])
        given.update(recovery=None, banners=[])
        self.assertEqual(self.blue(needs.build(given, now=NOW)), ["signins_end"])
        for said, level, count in (("info", "info", 0), ("good", "good", 0), ("warning", "warn", 1),
                                   ("critical", "bad", 1)):
            given = state(notices=[{"id": "n_1", "level": said, "message": "News.", "at": NOW, "sticky": True}])
            block = needs.build(given, now=NOW)
            self.assertEqual((block["items"][0]["level"], block["count"]), (level, count))

    def test_sign_ins_are_one_item_for_an_app_the_soonest_first(self):
        refused = {"credential": {"state": "reauth_required"}}
        given = state(*map(account, ("Alpha", "Beta", "Gamma", "Delta", "Zeta")), account("Codex", "codex", **refused),
                      account("Away", "codex", owner="moved", **refused),
                      terminal={"signin_due": [due("Alpha", 0, "needs_signin"), due("Gamma", -DAY, "ended"),
                                               due("Zeta", 3 * DAY, "soon"), due("Beta", DAY, "soon"),
                                               due("Delta", 2 * DAY, "soon")]})
        out, codex, ends = self.items(given)
        self.assertEqual((out["key"], out["args"]["n"], out["account"]), ("signed_out:claude_cli", 2, None))
        self.assertEqual((codex["key"], codex["account"], codex["actions"][0]["where"]),
                         ("signed_out:codex", "codex", "any"))
        self.assertEqual([row["label"] for row in ends["args"]["accounts"]], ["Beta", "Delta", "Zeta"])
        self.assertEqual((ends["args"]["n"], ends["actions"][0]["args"]["ids"]), (3, ["beta", "delta", "zeta"]))
        # A sign-in that no Mac has any more: the Mac it was on was removed. One the owner left out asks for nothing, nor
        # does one that is signed in on the PC.
        lost = [account("Eta", owner="moved", place="nowhere"), account("Kappa", place="nowhere"),
                account("Iota", owner="moved", place="nowhere", excluded=True),
                account("Theta", "codex", owner="on_pc", place="nowhere")]
        (item,) = self.items(state(*lost, terminal={"signin_due": [due("Kappa", 0, "needs_signin")]}))
        self.assertEqual([row["label"] for row in item["args"]["accounts"]], ["Kappa", "Eta"])

    def test_an_alert_put_away_is_gone_and_a_notification_is_no_item(self):
        accounts = [account("Alpha", active=True, left=3), account("Beta")]
        for kind in ("low", "limit_reached", "reset_confirmed", "reset_soon", "switch_result", "runway", "link"):
            self.assertEqual(self.items(state(*accounts, alerts=[alert(kind, "Alpha")])), [], kind)
        for parts, shown in (({}, True), ({"dismissed": True}, False), ({"snoozed_until": NOW + 1}, False),
                             ({"snoozed_until": NOW - 1}, True)):
            self.assertEqual(self.kinds(state(alerts=[alert("service", **parts)])), ["service"] * shown, parts)
        # Signed out is a fact, not news: snoozing puts the account off, dismissing the notification does not.
        refused = {"signin_due": [due("Beta", 0, "needs_signin"), due("Alpha", 0, "needs_signin")]}
        for parts, left in (({"snoozed_until": NOW + 1}, ["Beta"]), ({"dismissed": True}, ["Alpha", "Beta"])):
            put_off = [alert("credential_expired", "Alpha", **parts)]
            (item,) = self.items(state(*accounts, alerts=put_off, terminal=refused))
            self.assertEqual([row["label"] for row in item["args"]["accounts"]], left)          # the one in use first
        # Advice is gone as soon as it is no longer true, though its alert stays for days.
        for parts in ({"active": True}, {"left": 20}, {"reset": NOW - 1}, {"switchable": False}, {"provider": "hal"}):
            self.assertEqual(self.items(state(account("Beta", **parts), alerts=[alert("use_it", "Beta")])), [], parts)
        for active, by_itself, better, kinds in (
                (True, False, True, ["suggest_switch"]), (True, True, True, []), (False, False, True, []),
                (True, False, False, [])):
            best = {"claude_cli": {"account": "beta", "suggest_switch": better, "headroom": 60.0}}
            given = state({**accounts[0], "active": active}, accounts[1], settings={"cli_autoswitch": by_itself},
                          alerts=[alert("suggest_switch", "Alpha")], now_band={"best": best})
            self.assertEqual(self.kinds(given), kinds)

    def test_everything_is_out(self):
        def out(label, back, **parts):
            return account(label, left=0, reset=NOW + back, **parts)

        alpha, beta = out("Alpha", 9 * HOUR, active=True), out("Beta", 2 * HOUR)
        beta["windows"].append({**beta["windows"][0], "id": "five_hour", "reset": NOW + 3 * HOUR})    # back when both are
        locked = account("Locked")
        locked["windows"][0].update(state="out", blocked="locked")
        # None of these could be used if it had room, so none is waited for.
        others = [out("Held", HOUR, health="on_hold"), out("Away", HOUR, owner="moved"), out("Unsaved", HOUR, saved=False),
                  out("Ended", HOUR, login_ends_at=NOW - 1), out("Dead", HOUR, credential={"state": "reauth_required"})]
        for accounts, expected in (
                ((alpha, beta), (2, "Beta", NOW + 3 * HOUR)), ((alpha, beta, *others), (2, "Beta", NOW + 3 * HOUR)),
                ((alpha, locked), (2, "Alpha", NOW + 9 * HOUR)), ((locked,), (1, None, None)),
                ((), None), ((alpha, account("Left", excluded=True)), None), ((alpha, account("Room", left=1)), None)):
            with self.subTest([a["label"] for a in accounts]):
                found = [item["args"] for item in self.items(state(*accounts)) if item["kind"] == "all_out"]
                self.assertEqual([(args["n"], args["label"], args["at"]) for args in found], [expected] if expected else [])

    def test_what_decides_whether_an_item_stands(self):
        alpha, beta, out = account("Alpha", active=True), account("Beta"), account("Alpha", active=True, left=0)
        old = {**alpha, "last_good_at": NOW - HOUR}
        gem = {"id": "gem", "label": "Gem", "saved": True}
        good = {"id": "n_1", "level": "good", "message": "Beta was saved.", "at": NOW, "sticky": True}

        def forecast(**parts):
            return {"runway": {"runs_out_at": NOW + 2 * DAY, "next_refill_at": NOW + 3 * DAY, "confidence": "ok", **parts}}

        def checks(*accounts, failed, **parts):
            return state(*accounts, health={"checks": [check(failed)]}, **parts)

        for kinds, given in (
                # The forecast, while it is bad news and not yet true. A Linked Mac has the one account, so it leaves
                # this and "everything is out" to the Main Mac.
                (["runway"], state(alpha, terminal=forecast())),
                (["runway"], state(alpha, terminal=forecast(next_refill_at=None))),
                ([], state(alpha, terminal=forecast(next_refill_at=NOW + DAY))),
                ([], state(alpha, terminal=forecast(confidence="low"))),
                (["all_out"], state(out, terminal=forecast())),
                ([], state(out, link=linked("linked"), terminal=forecast())),
                ([], state(alpha, link=linked("linked"), terminal=forecast())),
                # A reading is old only where nothing explains it, and only for an account in use.
                (["stale"], state(old, account("Beta", last_good_at=NOW - DAY))),
                (["paused"], state(old, banners=[banner("paused")])),
                (["outage"], state(old, banners=[banner("outage", provider="claude")])),
                ([], state(old, ready=False)),
                *(([], state({**old, **parts})) for parts in (
                    {"active": False}, {"last_good_at": NOW - 600}, {"last_good_at": None}, {"live_expired": True},
                    {"paused_until": NOW + 60}, {"refreshing": True}, *({"credential": {"state": known}} for known in (
                        "expired", "access_expired", "web_only", "reauth_required")))),
                # AccountDeck's own checks, less what another item says. A Linked Mac often uses no account at all, and
                # on a copied Mac AccountDeck signed Claude Code out itself.
                (["signed_out"], checks(alpha, beta, failed="account.beta",
                                        terminal={"signin_due": [due("Beta", 0, "needs_signin")]})),
                (["health"], checks(alpha, failed="cc.signed_out")),
                ([], checks(failed="cc.signed_out", link=linked("linked"))),
                (["copied"], checks(alpha, failed="cc.signed_out", link=on_a_copy())),
                (["copied", "health"], checks(alpha, failed="vault", link=on_a_copy())),
                # An account another Mac brought waits for the owner where it is: not once accepted, not on a Linked Mac
                # (the deck's accounts are the Main Mac's), and on a copied Mac only `copied` speaks of the link.
                (["added"], state(brought("Delta"), link=linked("main"))),
                (["added"], state(brought("Delta", brought={"mac": REFS[BOOK]}), link=linked("main"))),
                ([], state(brought("Delta", accepted=True), link=linked("main"))),
                ([], state(account("Delta", brought=None), link=linked("main"))),
                ([], state(brought("Delta"), link=linked("linked"))),
                ([], state(brought("Delta", "hal"), link=linked("main"))),         # an app this build can't accept
                (["added"], state(brought("Delta"))),                                  # a Mac whose link has ended
                (["copied"], state(brought("Delta"), link=on_a_copy())),
                (["damaged"], checks(failed="db", service={"db": {"quick_check": {"result": "damaged"}}})),
                (["stuck"], checks(failed="service.ticks", service={"watchdog": {"state": "braked"}},
                                   alerts=[alert("service", title=title) for title in needs.TOLD_LIVE[:1]])),
                (["service"], state(alerts=[alert("service", title=needs.TOLD_LIVE[0])])),      # nothing else says it
                (["paused"], state(settings={"refresh_paused": True})),
                (["pc_import"], state(move_import={"deferred": {"count": 2}})),
                # agy is asked only when the owner looks.
                ([], state(agy={"accounts": [gem], "store": {"state": "unknown", "reason": "not_checked"}})),
                # A notice, unless it passes by itself or the report of the same job says it.
                (["notice"], state(notices=[good])), ([], state(notices=[{**good, "sticky": False}])),
                (["switched"], state(report=report(), notices=[{**good, "message": report()["summary"]}])),
                # Linking is done while the code's ten minutes last, not for ever.
                ([], state(link=linked("linked", merge={"state": "done", "rows": []})))):
            with self.subTest(given):
                self.assertEqual(self.kinds(given), kinds)

    def test_an_incident_is_one_item_for_a_company_with_the_apps_it_hits(self):
        accounts = [account("Alpha"), account("Beta", "claude")]
        given = state(*accounts, terminal={"status": {"level": "outage", "summary": "Major outage"}}, banners=[
            banner("outage", provider="claude_cli"), banner("degraded", provider="claude"),
            banner("degraded", provider="codex")])
        given["providers"]["claude"] = {"status": {"level": "outage"}}
        anthropic, openai = self.items(given)
        self.assertEqual((anthropic["key"], anthropic["provider"], anthropic["args"]),
                         ("outage:anthropic", None, {"providers": ["claude_cli", "claude"], "title": "Major outage"}))
        self.assertEqual((openai["key"], openai["provider"]), ("degraded:openai", "codex"))
        given["accounts"].pop()                                 # no Claude Desktop account to worry about
        self.assertEqual(self.items(given)[0]["args"]["providers"], ["claude_cli"])

    def test_continue_is_said_only_where_there_is_room(self):
        def sessions(*rows, last=None):
            return {"watch": {"stopped": [{"session": key, "at": NOW - 90, **parts} for key, parts in rows], "last": last}}

        shown, hidden = ("s1", {"hidden": False}), ("s2", {"hidden": True})
        alpha, out = account("Alpha", active=True), account("Alpha", active=True, left=0)        # read a minute ago
        for accounts, last, wait in (
                ([alpha], None, False), ([], None, True), ([out], None, True),
                ([alpha], {"account": "alpha", "at": NOW - 30}, True),
                ([alpha], {"account": "alpha", "at": NOW - 90}, False),
                ([alpha], {"account": "beta", "at": NOW - 30}, False)):
            (item,) = [item for item in self.items(state(*accounts, terminal=sessions(shown, hidden, last=last)))
                       if item["kind"] == "stopped"]
            self.assertEqual((item["args"]["n"], item["args"]["wait"]), (1, wait), last)
        self.assertEqual(self.items(state(alpha, terminal=sessions(hidden))), [])
        (item,) = self.items(state(alpha, terminal=sessions(("s1", {}))))           # a build that can't hide them yet
        self.assertEqual(item["actions"], [])

    def test_a_switch_is_one_item_from_its_start_to_its_report(self):
        desktop = [account("Alpha", "claude", active=True), account("Beta", "claude")]
        for kind, parts in (("switching", {"pending": pending()}),
                            ("reconfirm", {"pending": pending(phase="needs_reconfirm")}),
                            ("switched", {"report": report(verified="unconfirmed")}),
                            ("switch_failed", {"report": report(verified="failed")})):
            (item,) = self.items(state(*desktop, **parts))
            self.assertEqual((item["kind"], item["key"]), (kind, "op:op_1"))
        self.assertEqual(self.items(state(*desktop, report=report(outcome="cancelled"))), [])       # the owner stopped it
        # The terminals switch many times a day, in a second or two: only one that hangs or fails is news.
        terminals = {"provider": "claude_cli", "account": "beta"}
        failed = report(**terminals, outcome="failed")
        for kinds, parts in (([], {"pending": pending(**terminals, started=NOW - 2)}),
                             (["switching"], {"pending": pending(**terminals, started=NOW - 20)}),
                             (["switching"], {"pending": pending(started=NOW - 2)}),            # any other app
                             ([], {"pending": pending(kind="remove", started=NOW - 2)}),
                             ([], {"report": report(**terminals)}),
                             (["switch_failed"], {"report": failed}),
                             # One cut short in Claude Desktop speaks for that app's failed switch, not the terminals'.
                             (["recover"], {"report": report(outcome="failed"), "recovery": {"pending": True}}),
                             (["recover", "switch_failed"], {"report": failed, "recovery": {"pending": True}})):
            self.assertEqual(self.kinds(state(account("Alpha", active=True), account("Beta"), **parts)), kinds)

    def test_linked_macs_show_each_item_in_the_list_it_belongs_to(self):
        """SPEC §8.6, its table: a Linked Mac's own list, the Main Mac's list there, and the Main Mac's own."""
        def notice(kind, **args):
            return {"notice": [told(kind, provider="claude_cli", main=STUDIO, label="Beta", **args)]}

        for parts, own, there, main in (
                ({"connection": {"state": "offline"}}, [], ["link_down"], []),
                ({"connection": {"state": "slowed"}, "slowed_until": NOW + HOUR}, [], ["slowed"], ["slowed"]),
                ({"requests": [{"ref": "rq_1", "text": "Rename Beta", "since": NOW, "late": False}]}, [], ["request"], []),
                (notice("deliver"), [], ["delivery"], None), (notice("budget"), [], ["slowed"], ["slowed"]),
                (notice("keys_missing", waiting=True), ["keychain"], ["keychain"], ["keychain"]),
                (notice("keys_missing"), ["link_keys"], ["link_keys"], ["link_keys"]),
                (notice("copied"), ["copied"], [], ["copied"]),
                (notice("relay_lost"), ["relay_lost"], ["relay_lost"], ["relay_lost"]),
                (notice("unusable"), ["unusable"], [], ["unusable"]), (notice("restored"), ["restored"], [], ["restored"]),
                (notice("keeping"), ["keeping"], [], None), (notice("recall"), ["recall"], [], None),
                (notice("by_hand"), ["by_hand"], [], None), (notice("swap"), ["swap"], [], None),
                ({"notice": told("removed", main=STUDIO)}, ["removed"], [], None),      # one object, as P0 has it
                ({"merge": {"state": "waiting", "rows": []}}, ["link_review"], [], None),
                ({"merge": {"state": "ready", "rows": [{"label": "Beta", "changed": True}]}}, ["link_review"], [], None),
                ({"merge": {"state": "running", "rows": [{"label": "Beta", "changed": True}]}}, [], [], None),
                ({"moves": [move(STUDIO)]}, [], [], ["move_unknown"]),
                ({"moves": [move(REFS[STUDIO])]}, [], [], ["move_unknown"]),
                ({"moves": [move(BOOK, "return")]}, ["move_unknown"], [], []),
                ({"moves": [move(STUDIO, state="moving")]}, [], [], []), ({"moves": [move(BOOK, "deliver")]}, [], [], []),
                ({"moves": [move(BOOK, "deliver", actions=["forget"])]}, ["move_unknown"], [], [])):
            with self.subTest(parts):
                self.assertEqual(self.kinds(state(link=linked("linked", **parts))), own)
                self.assertEqual(self.kinds(state(link=linked("linked", this=False, **parts))), there)
                if main is not None:
                    self.assertEqual(self.kinds(state(link=linked("main", **parts))), main)
        # On a copy of the Mac Studio the moves and the Macs are the Mac Studio's business: the copy hears nobody.
        for connection, kinds in (("ok", ["copied", "move_unknown", "mac_quiet", "paused", "link_review"]),
                                  ("copied", ["copied", "paused"])):
            copied = linked("main", macs=(BOOK, AIR), connection={"state": connection}, moves=[move(STUDIO)],
                            notice=[told("copied", mac=STUDIO)])
            copied["macs"][1]["review"] = True
            copied["macs"][2].update(state="offline", heard_at=NOW - 4 * DAY, holds=["Beta"])
            self.assertEqual(self.kinds(state(link=copied, banners=[banner("paused")])), kinds)
        # Two that can't talk. When the Main Mac must update, the Main Mac's list there says it and this Mac's own list
        # stays as it is; when this Mac must, its own list says it too, with Update… (DESIGN §0 point 25).
        apart = linked("linked", connection={"state": "update_needed"})
        apart["macs"][0]["state"] = "update_needed"
        self.assertEqual(self.items(state(link=apart)), [])                     # versions that don't tell: the one marked
        apart["macs"][1]["version"] = "2.10.0"
        self.assertEqual(self.items(state(link=apart)), [])
        apart["macs"][0]["version"], apart["macs"][1]["version"] = "2.10.0", "2.4.0"
        (item,) = self.items(state(link=apart))
        self.assertEqual((item["key"], item["args"], [(b["id"], b["where"], b["primary"]) for b in item["actions"]]),
                         (f"link_version:{REFS[BOOK]}", {"mac": BOOK, "old": "2.4.0", "other": STUDIO, "new": "2.10.0"},
                          [("update", "there", True)]))
        # Accounts of the deck in a Linked Mac's own list are the Main Mac's business.
        away = account("Beta", "codex", remote=True, credential={"state": "reauth_required"})
        self.assertEqual(self.items(state(away, link=linked("linked"))), [])

    def test_what_the_words_of_a_link_notice_go_by(self):
        """SPEC §8.1. A value another build leaves out, or has in its own way, is the harmless one."""
        for kind, said, args in (
                ("copied", {}, {"signed_in": []}), ("copied", {"signed_in": "codex"}, {"signed_in": []}),
                ("copied", {"signed_in": ["claude_cli", "hal", None, "codex"]}, {"signed_in": ["claude_cli", "codex"]}),
                ("keeping", {}, {"main": STUDIO, "leave": None, "pays": False}),
                ("keeping", {"leave": "threshold", "pays": False}, {"leave": "threshold", "pays": False}),
                ("keeping", {"leave": "out", "pays": True}, {"leave": "out", "pays": True}),
                ("keeping", {"leave": "login"}, {"leave": "login", "pays": False}),
                ("keeping", {"leave": "refilled", "pays": "no"}, {"leave": None, "pays": False})):
            with self.subTest(kind, said=said):
                (item,) = self.items(state(link=linked("linked", notice=[told(kind, **said)])))
                self.assertEqual({name: item["args"][name] for name in args}, args)

    def test_an_account_another_mac_brought_waits_for_the_owner_there(self):
        """SPEC §0A A18 1: one item for each account, by the e-mail its proof showed; both buttons reach that account,
        work only at the Main Mac, and neither is ever blue. Its neighbour `claimed` comes first."""
        accounts = [account("Alpha", active=True), brought("Delta"), brought("Eta", "codex", by=AIR, email=None),
                    brought("Iota", brought={"mac": "mac_9a0004", "at": None, "accepted": False}),
                    brought("Kappa", accepted=True)]
        claimed = told("claimed", "open_macs", "dismiss", mac=BOOK, labels=["Mu"])
        given = state(*accounts, link=linked("main", macs=(BOOK, AIR), notice=[claimed]),
                      terminal={"signin_due": [due("Alpha", DAY, "soon")]})
        theirs = self.checked(needs.build(given, now=NOW))
        self.assertEqual([item["key"] for item in theirs["items"]], [
            "signins_end", f"claimed:{REFS[BOOK]}", "added:claude_cli:delta", "added:codex:eta", "added:claude_cli:iota"])
        added = theirs["items"][2:]
        # Whose it is, by its e-mail; the Mac that brought it, while the link has that Mac.
        self.assertEqual([(item["args"]["mac"], item["args"]["email"], item["args"]["label"]) for item in added],
                         [(BOOK, "delta@example.test", "Delta"), (AIR, None, "Eta"), (None, "iota@example.test", "Iota")])
        for item in added:
            accept, remove = item["actions"]
            self.assertEqual((accept["args"], remove["args"]), ({"provider": item["provider"], "ids": [item["account"]]},
                                                                {"provider": item["provider"], "id": item["account"]}))
            self.assertEqual({button["where"] for button in item["actions"]}, {"there"})
        self.assertEqual((theirs["count"], self.blue(theirs)), (5, ["signins_end"]))
        # The Main Mac's list on a Linked Mac, also on the one that brought them: there, as they are, drawn off.
        for parts in ({}, {"connection": {"state": "offline", "heard_at": NOW - HOUR}, "remote_actions": False}):
            block = self.join(theirs, **parts)
            self.assertEqual([item for item in block["items"] if item["kind"] == "added"], added)
        # Without a Mac it names none, also not one whose own `ref` isn't known: it never blames the wrong Mac.
        nameless = linked("main")
        nameless["macs"][0]["ref"] = None
        (item,) = self.items(state(brought("Delta", brought={"mac": None, "at": NOW, "accepted": False}), link=nameless))
        self.assertIsNone(item["args"]["mac"])

    def test_a_mac_that_is_silent_for_days_while_it_holds_an_account(self):
        alerted = alert("link", title=f"{AIR} hasn't been heard from in 3 days", window="mac_quiet")
        held = [{"account": "beta", "provider": "claude_cli", "in_use": False, "kept": False}]
        for heard, holds, alerts_, shown in (
                (NOW - 4 * DAY, held, [], True), (NOW - 2 * DAY, held, [], False), (NOW - 4 * DAY, [], [], False),
                (NOW - 4 * DAY, held, [{**alerted, "dismissed": True}], False),
                (NOW - 4 * DAY, held, [{**alerted, "snoozed_until": NOW + 9}], False),
                # The alert put away was about an earlier silence, or about another Mac.
                (NOW - 4 * DAY, held, [{**alerted, "dismissed": True, "at": NOW - 30 * DAY}], True),
                (NOW - 4 * DAY, held, [{**alerted, "dismissed": True, "title": f"{BOOK} is away"}], True),
                (None, ["Beta"], [alerted], True), (None, ["Beta"], [], False)):                        # no `heard_at`
            with self.subTest(heard=heard, holds=holds, alerts=alerts_):
                block = linked("main", macs=(BOOK, AIR))
                block["macs"][2].update(state="offline", heard_at=heard, holds=holds)
                found = self.items(state(account("Beta"), link=block, alerts=alerts_))
                self.assertEqual([(item["key"], item["args"]["names"]) for item in found],
                                 [(f"mac_quiet:{REFS[AIR]}", ["Beta"])] * shown)

    def main_macs_list(self):
        """What the Mac Studio's deck brings: some with a button for whoever sits there, some about the MacBook Pro."""
        link = linked("main", macs=(BOOK, AIR), notice=[
            told("claimed", "open_macs", "dismiss", mac=BOOK, labels=["Gamma"]),
            told("unusable", "lend_again", provider="codex", label="Beta", **{"from": STUDIO, "to": AIR})])
        for mac in link["macs"][1:]:
            mac["review"] = True
        return needs.build(state(
            account("Alpha", "claude", active=True, credential={"state": "reauth_required"}), account("Beta", "claude"),
            account("Gamma"), link=link, pending=pending(), login={"provider": "codex"},
            terminal={"signin_due": [due("Gamma", DAY, "soon")]},
            banners=[banner("degraded", provider="codex", link="https://status.example")]), now=NOW)

    def join(self, theirs, mine=None, **parts):
        return self.checked(needs.join(theirs, linked("linked", this=False, **parts), now=NOW, mine=mine))

    def test_the_main_macs_list_on_a_linked_mac(self):
        theirs = self.main_macs_list()
        signed_out, ends, degraded = theirs["items"][0], theirs["items"][1], theirs["items"][6]
        self.assertEqual([item["kind"] for item in theirs["items"]], [
            "signed_out", "signins_end", "claimed", "unusable", "switching", "adding", "degraded", "link_review",
            "link_review"])
        # Everything as that Mac has it, also the buttons that only work there: the page draws them off and says where.
        # Less what it says about this Mac: this Mac's own list says that, with the button. But `claimed` stays: only the
        # Main Mac knows it, and only there it can be put away.
        expected = [item for item in copy.deepcopy(theirs["items"]) if item["key"] != f"link_review:{REFS[BOOK]}"]
        # That Mac may run a newer build: an item, an app and buttons this one can't draw are left out and not counted.
        # The rest of its list stays.
        theirs["items"][:0] = [{**signed_out, "key": "k1", "kind": "from_the_future"}, {**signed_out, "key": None},
                               {**signed_out, "key": "k2", "provider": "hal"}, {**signed_out, "key": "k3", "level": "bad"},
                               {**signed_out, "key": "k4", "kind": "notice", "level": "grave"}]
        ends["actions"] += [{**ends["actions"][0], "id": "ask_a_friend"},
                            {**degraded["actions"][0], "args": {"url": "file:///etc/passwd"}},
                            {**ends["actions"][0], "where": "on the moon"}]
        ends["actions"][0]["hint"] = "new here"
        theirs["count"] += 4
        before = copy.deepcopy(theirs)
        block = self.join(theirs)
        self.assertEqual((block["count"], block["items"]), (4, expected))
        self.assertEqual([(item["kind"], *(button["where"] for button in item["actions"])) for item in block["items"]], [
            ("signed_out", "there"), ("signins_end", "any"), ("claimed", "there", "there"), ("unusable", "there"),
            ("switching", "any", "any"), ("adding", "there", "there"), ("degraded", "here"), ("link_review",)])
        self.assertEqual(self.blue(block), ["signins_end"])
        self.assertEqual(theirs, before)
        given = {**state(link=linked("linked", this=False)), "needs": theirs}
        self.assertEqual(self.checked(needs.build(given, now=NOW)), block)              # `build` does it by itself
        # Its own blue button is here too only if it works from here. Else the next one that does is the way on.
        newer = linked("main", macs=(BOOK, AIR))
        newer["macs"][2].update(state="update_needed", version="2.10.0")
        theirs = needs.build(state(account("Gamma"), link=newer, terminal={"signin_due": [due("Gamma", DAY, "soon")]}),
                             now=NOW)
        self.assertEqual((self.blue(theirs), self.blue(self.join(theirs))), (["link_version"], ["signins_end"]))

    def test_a_silent_main_macs_old_readings_are_said_once(self):
        old = account("Alpha", active=True, last_good_at=NOW - HOUR)
        theirs = needs.build(state(old, account("Beta", last_good_at=NOW - DAY)), now=NOW)
        kinds = lambda block: [item["kind"] for item in block["items"]]                       # noqa: E731
        offline = {"connection": {"state": "offline", "heard_at": NOW - HOUR}, "remote_actions": False}
        # Heard from: its own word that the readings are old. Silent: they are old because nothing came (review P2).
        self.assertEqual((kinds(theirs), kinds(self.join(theirs)), kinds(self.join(theirs, **offline))),
                         (["stale"], ["stale"], ["link_down"]))

    def test_a_silent_main_mac_gives_no_advice_to_switch(self):
        """Its advice is from its last deck: the account may have run out or lost its login since, and nothing can be
        switched there now. It once named an account whose sign-in had ended meanwhile."""
        now = {"key": "alert:7", "level": "info", "provider": "claude_cli", "account": "beta", "args": {}, "actions": []}
        theirs = {"count": 0, "items": [{**now, "kind": "use_it"}, {**now, "kind": "suggest_switch", "key": "alert:8"}]}
        kinds = lambda block: [item["kind"] for item in block["items"]]                       # noqa: E731
        offline = {"connection": {"state": "offline", "heard_at": NOW - HOUR}, "remote_actions": False}
        self.assertEqual((kinds(self.join(theirs)), kinds(self.join(theirs, **offline))),
                         (["use_it", "suggest_switch"], ["link_down"]))

    def test_the_main_macs_list_while_the_link_has_trouble(self):
        theirs = self.main_macs_list()
        # No fresh word from it: none of its buttons is the way on, and whether its jobs still run, nobody knows.
        standing = ["signed_out", "signins_end", "claimed", "unusable", "degraded", "link_review"]
        for trouble in ("connecting", "relay_lost"):
            block = self.join(theirs, connection={"state": trouble}, remote_actions=False)
            self.assertEqual([item["kind"] for item in block["items"]], standing)
            self.assertEqual(self.blue(block), [])
        # Out of reach for longer: first that, with the one button that still works.
        offline = {"connection": {"state": "offline", "heard_at": NOW - HOUR}, "remote_actions": False}
        block = self.join(theirs, **offline)
        self.assertEqual([item["kind"] for item in block["items"]], ["link_down", *standing])
        self.assertEqual((block["count"], self.blue(block)), (5, ["link_down"]))
        asks = needs.build(state(account("Beta", "claude"), pending=pending(phase="needs_reconfirm")), now=NOW)
        self.assertEqual([[item["kind"] for item in self.join(asks, **parts)["items"]] for parts in ({}, offline)],
                         [["reconfirm"], ["link_down"]])
        # Versions that can't talk: no deck is shown, so nothing of it is listed.
        apart = linked("linked", this=False, connection={"state": "update_needed"})
        apart["macs"][0]["version"] = "2.10.0"
        block = self.checked(needs.join(theirs, apart, now=NOW))
        self.assertEqual([(item["key"], item["actions"][0]["where"]) for item in block["items"]],
                         [(f"link_version:{REFS[BOOK]}", "here")])
        self.assertEqual(self.blue(block), ["link_version"])
        # A sign-in that is open on this Mac, for the shared deck, can be ended from here. The Main Mac's own can't, and
        # nothing else of this Mac's own list is the Main Mac's business.
        own = account("Own", "codex", credential={"state": "reauth_required"})
        mine = needs.build(state(own, link=linked("linked"), login={"provider": "codex"},
                                 agy={"enrollment": {"phase": "signing_in"}},
                                 terminal={"enrollment": {"phase": "signing_in"}}), now=NOW)
        self.assertEqual(mine["items"][0]["key"], "signed_out:codex")
        block = self.join(theirs, mine)
        self.assertEqual({item["key"]: (item["args"].get("phase"), [button["where"] for button in item["actions"]])
                          for item in block["items"] if item["kind"] == "adding"},
                         {"adding:codex": ("signing_in", ["here", "here"]), "adding:claude_cli": ("signing_in", ["here"])})
        self.assertNotIn("signed_out:codex", [item["key"] for item in block["items"]])

    def test_odd_input_costs_a_part_and_never_the_list(self):
        for given in (None, [], "x", {}, {"accounts": None, "providers": [], "link": "x"}):
            self.assertEqual(needs.build(given, now=NOW), {"count": 0, "items": []})
            self.assertEqual(needs.join(given, given, now=NOW, mine=given), {"count": 0, "items": []})
        odd = (None, [], {}, "", "x", 5, True, [None, 5, "x", {}], {"id": 5}, [{"id": ["x"], "kind": {}, "provider": []}],
               float("nan"))

        def places(value, path=()):
            """Every place in a state that another build could fill in its own way."""
            pairs = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
            for key, below in pairs:
                yield (*path, key)
                yield from places(below, (*path, key))

        def swapped(value, path, other):
            """`value` with `other` in one place, sharing the rest."""
            if not path:
                return other
            new = copy.copy(value)
            new[path[0]] = swapped(value[path[0]], path[1:], other)
            return new

        for kind, _, _, _, given in every_item():
            before = json.dumps(given)
            for path in places(given):
                for other in odd:
                    self.checked(needs.build(swapped(given, path, other), now=NOW))
            self.assertEqual(json.dumps(given), before, kind)               # it only reads
        theirs = self.main_macs_list()
        for path in places(theirs):
            for other in odd[:-1]:                                          # a NaN never comes through the link (crypto.py)
                self.join(swapped(theirs, path, other), swapped(theirs, path, other))
        # What nothing foresaw ends one source, and the rest of the list stands.
        with mock.patch.object(needs, "SOURCES", (lambda view: view.nothing_like_it, *needs.SOURCES)):
            self.assertEqual(self.kinds(state(banners=[banner("paused")])), ["paused"])

    def test_the_contract_refuses_a_list_that_would_mislead(self):
        good = needs.build(state(account("Beta"), banners=[banner("paused")],
                                 terminal={"signin_due": [due("Beta", DAY, "soon")]}), now=NOW)
        for message, change in (
                ("needs.count", lambda b: b.update(count=2)),
                ("must come in the order", lambda b: b["items"].reverse()),
                ("is not one of", lambda b: b["items"][0].update(kind="other")),
                ("item is info", lambda b: b["items"][1].update(level="good")),
                ("duplicate key", lambda b: b["items"][1].update(key="signins_end")),
                ("missing 'args'", lambda b: b["items"][0].pop("args")),
                ("the blue one", lambda b: b["items"][1]["actions"][0].update(primary=True)),
                ("at most two buttons", lambda b: b["items"][0]["actions"].extend(b["items"][1]["actions"] * 2))):
            with self.subTest(message):
                found, bad = contract._Report(), copy.deepcopy(good)
                contract._check_needs(bad, found)
                self.assertEqual(found.items, [])
                change(bad)
                contract._check_needs(bad, found)
                self.assertIn(message, " ".join(found.items))

    def test_what_it_knows_of_other_modules_is_still_so(self):
        self.assertEqual(set(needs.TOLD_LIVE), {alerts.restarts_braked("stuck", 3, NOW)["title"],
                                                alerts.database_damaged(True, NOW)["title"]})
        self.assertEqual((needs.USE_IT_LEFT, needs.STALE_AFTER), (alerts.USE_IT_LEFT, STALL_READ))


class EngineTests(SyntheticTestCase):
    def test_every_state_carries_the_list_and_a_terminal_switch_adds_nothing_to_it(self):
        alpha, beta = new_uuid(), new_uuid()
        self.sign_in_terminal(*terminal_login(alpha, "alpha@example.test", token="alpha"))
        engine = self.make_engine(owners={"refresh-alpha": alpha, "refresh-beta": beta})
        self.terminal.refresh = lambda credentials, timeout=None: credentials          # a switch renews its target first
        key = self.save_terminal(engine, *terminal_login(beta, "beta@example.test", token="beta"))
        before = engine.snapshot()
        plan = engine.action("switch-plan", {"id": key})["plan"]
        engine.action("switch", {"id": key, "plan_id": plan["plan_id"]})
        self.assertTrue(engine.runner.wait(10))
        self.assertEqual(engine.runner.report()["outcome"], "success")
        after = engine.snapshot()
        self.assertEqual(after["needs"], needs.build(after, now=after["now"]))
        # The card has changed, and that is the report (DESIGN §4.6). With auto-switch there are many a day.
        self.assertEqual([item["key"] for item in after["needs"]["items"]],
                         [item["key"] for item in before["needs"]["items"]])


if __name__ == "__main__":
    unittest.main()
