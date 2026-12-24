"""The deck: what the Main Mac publishes (SPEC §5.1) and how a Linked Mac shows it: its own state with the Main Mac's
accounts beside its own, and the Main Mac's view (§5.2). P4 fills it; the deck's shape is protocol.DECK.
"""
from __future__ import annotations

import copy
import json

from .. import __version__, cli_policy, diagnostics
from ..config import LOCAL_SETTINGS
from ..core import is_frozen
from ..platform import idle
from . import protocol, words

DECK_BANNERS = ("outage", "degraded", "recovery", "paused", "self_protect")     # what of the banners travels (§5.1)
DECK_APPS = ("claude", *protocol.LINK_PROVIDERS)                                # whose saved rows travel
CLAUDE_APPS = ("claude", "claude_cli")                                          # whose rows carry `claude_ref`
# How many levels below each part of the deck its free part starts (protocol.DECK): protocol.check counts FREE_DEPTH_MAX
# from there, and so does what `build_deck` cuts.
FREE_BELOW = {"providers": 1, "accounts": 1, "alerts": 1, "events": 1, "banners": 1, "macs": 1, "needs": 2}


def account_fields(seat, *, view, me, main, now, minutes, reachable=True, block=None):
    """The fields of §8.2 of one Claude Code or Codex account in the state that describes the Mac `view`, asked on the
    Mac `me`: the same Mac in its own state, and the Main Mac (`main`) in that one's view on a Linked Mac. Macs go by
    their names. `seat` says where the sign-in is:

    - "holder": the Mac that has it, None for nobody; "in_use": that Mac's terminals, or its Codex, are on it;
    - "kept", "recalled", and "returns_at", the time it goes back or None while a session uses it, for one a Linked Mac
      borrows;
    - "own": a Linked Mac's own sign-in, not merged yet or made there by hand (§7.4): nothing is given back;
    - "move": None, or the open one: {"to", "unknown", "forget"}; "forget" says that it can be forgotten.

    `minutes` is link_return_minutes. On a Linked Mac `reachable` says whether the Main Mac can be asked, and `block` is
    the text why it doesn't give this account away, or None."""
    own, holder, move = view == me, seat["holder"], seat.get("move")
    # What is on its way stands in the deck only: its sign-in here is frozen already, or not here yet (§5.2).
    fields = {"place": None, "in_use_on": None, "place_text": None,
              "remote": not own or (me != main and (holder != me or move is not None)), "returns_at": None,
              "returns_text": None, "kept": False, "recalled": False, "link_actions": [], "lend_block": None}
    if move is not None:
        fields.update(place="unknown" if move["unknown"] else "moving", place_text=(
            words.waiting_for(move["to"]) if move["unknown"] else words.moving(move["to"], back=move["to"] == main)),
            link_actions=["forget"] if own and move["forget"] else [])
        return fields
    if holder is None:
        fields.update(place="nowhere", place_text=words.SIGN_IN_AGAIN)
        return fields
    in_use, kept, recalled = seat.get("in_use", False), seat.get("kept", False), seat.get("recalled", False)
    if in_use:
        fields["in_use_on"] = holder
    if holder == view:
        fields["place"] = "here"
        if holder == main or seat.get("own"):
            return fields
        returns_at = None if kept or recalled or not reachable else seat.get("returns_at")
        fields.update(kept=kept, recalled=recalled, returns_at=returns_at, returns_text=words.returns(
            main, minutes, remaining=None if returns_at is None else returns_at - now, reachable=reachable, kept=kept,
            recalled=recalled))
        # One that was asked back goes as soon as no session uses it, kept or not (§6.7): keeping it would say nothing.
        fields["link_actions"] = ["give_back"] if recalled else ["give_back", "stop_keeping" if kept else "keep_here"]
    elif holder == main:                    # in a Linked Mac's own state
        fields.update(place="main", place_text=words.held_by(main, True) if in_use else None, lend_block=block,
                      link_actions=[] if block else ["use_here"])
    else:
        fields.update(place="other", place_text=words.held_by(holder, in_use))
        if view == main:
            fields.update(kept=kept, recalled=recalled, returns_at=None if kept or recalled else seat.get("returns_at"),
                          returns_text=words.returns_there(holder, minutes, kept=kept, recalled=recalled))
            if own:
                fields["link_actions"] = ["never_mind" if recalled else "ask_back"]
    return fields


def read_there(account: dict, reading: dict, now: float) -> None:
    """Puts on `account`, a raw row of the Main Mac, what the Mac that has it reads (`LinkService.shown_reading`), in
    place. `reading.at` is its last look, also one that failed; the numbers are as old as `usage.checked`, and that is
    the row's `last_good_at`, which its age, its refills and its alerts go by. The Main Mac's own numbers stay while
    they are the newer ones, as just after a lend. A clock that runs ahead there makes no reading of the future here."""
    usage, own = reading["usage"], account["last_good_at"]
    if usage:
        said = usage.get("checked")
        at = min(said if isinstance(said, (int, float)) and not isinstance(said, bool) else reading["at"], now)
        if own is None or not account["usage"] or at >= own:
            account.update(usage=usage, last_good_at=at)
    account.update(error=reading["error"], checked=reading["at"])


def build_deck(engine, raw: dict, mac: str) -> dict:
    """The deck payload (without the base keys) for Linked Mac `mac`, from the Main Mac's raw state before enrich_state,
    so that the Linked Mac can enrich it with its own clock: rev, at, main, ready, the shared settings (public minus
    config.LOCAL_SETTINGS), the raw accounts of every saved Claude Code, Codex and Claude Desktop row, the first two
    each with its "link" object (protocol.ACCOUNT_LINK), all four apps' provider blocks, pending, report, recovery,
    needs, the newest DECK_ALERTS alerts each with `for` (the Mac that notifies it, §7.3), the newest DECK_EVENTS
    events, banners, macs, lend, in_use and the recommender state. What "now" counts from travels as a point in time
    (`expires_at`). Only lend, lend_block and sure depend on `mac`. §5.1 lists what is never in it: unsaved rows,
    sessions, setup, health, update, platform, cwd and the link block among them."""
    link, now = engine.link, engine.clock()
    me, to = link.store.meta("mac"), protocol.short_ref("mac", mac)
    state = engine.snapshot()                       # what `lend` and `lend_block` are worked out from (cli_policy)
    enriched = {account["id"]: account for account in state["accounts"]}
    rows = {row["id"]: row for row in engine.store.accounts()}
    held, marks, claimed = link.moves_say("codex_held", set()), link.brought(), _claimed(link)
    marked = _marked(link, mac)                     # sign-ins of these apps from here didn't work there (§7.2)
    accounts = []
    for account in raw["accounts"]:
        row = rows.get(account["id"])
        if account["provider"] not in DECK_APPS or not account.get("saved") or row is None:
            continue
        one = _timeless(account, raw.get("now", now))      # the raw state's times count from its own "now"
        if account["provider"] in CLAUDE_APPS and row["org"]:
            one["claude_ref"] = protocol.account_ref("claude", f"{row['identity']}|{row['org']}")
        if account["provider"] in protocol.LINK_PROVIDERS:
            one["link"] = _account_link(link, row, enriched.get(account["id"], account), me=me, to=to, mac=mac, now=now,
                                        held=held, brought=marks.get(account["id"]), claimed=claimed,
                                        marked=marked)
            holder = one["link"]["holder"]
            said = next((held for held in link.said.get(holder, ()) if (held["provider"], held["identity"]) == (
                row["provider"], row["identity"])), None) if holder not in (None, me) and link.speaker(
                    (row["provider"], row["identity"])) == holder else None
            # Whether its sign-in works, as the Mac that has it says (§4.5 `holdings`; `dead`, §5.1), when its word
            # counts (`speaker`: not a holder that only a claim named, §0A A38 point 3); a Codex row has no `health` of
            # its own, so it says what its credential says. A refused look is no word on the sign-in: it travels as
            # `link.refused`, and the row shows it as any failed reading (§0A A29 point 1).
            if said is not None and said.get("health"):
                one["health"] = "needs_signin" if said["health"] == "needs_signin" else "ok"
            elif account["provider"] == "codex":
                one["health"] = "needs_signin" if one["credential"].get("state") == "reauth_required" else "ok"
            # The Mac that has it reads it (§4.5 `readings`): what it reads is shown also where its word doesn't count,
            # its credential is taken only where it does (`reading`, which T5 and T7 go by; §0A A42 point 3).
            shown = link.shown_reading(account["id"]) if holder not in (None, me) else None
            reading = link.reading(account["id"]) if holder not in (None, me) else None
            if shown is not None:
                read_there(one, shown, now)
            if reading is not None:
                one.update(credential={**one["credential"], **{key: value for key, value in (
                    reading["credential"] or {}).items() if key in ("state", "expires_at", "last_outcome")}})
            if link.recordless(row):            # no sign-in behind it, whatever the row says (P8-14)
                one.update(health="needs_signin", credential={**one["credential"], "state": "reauth_required"})
        accounts.append(bounded(one))
    if len(accounts) > protocol.ACCOUNTS_MAX:       # an honest sender never sends more (§0A A18): cut, and said
        diagnostics.log("link.deck_cut", lvl="warning", accounts=len(accounts), kept=protocol.ACCOUNTS_MAX)
        accounts = accounts[:protocol.ACCOUNTS_MAX]
    providers, sent_ids = copy.deepcopy(raw["providers"]), {account["id"] for account in accounts}
    for app in DECK_APPS:                           # the account in use isn't saved, or was cut: no row of it travels
        if (block := providers.get(app)) and block.get("active") not in sent_ids:
            block["active"] = None
    providers.get("claude_cli", {}).pop("enrollment", None)
    settings = {key: value for key, value in raw["settings"].items() if key not in LOCAL_SETTINGS}
    sent = raw["alerts"][:protocol.DECK_ALERTS]
    aimed = link.alerts_for(sent)
    alerts = [{**alert, "for": aimed.get(alert["id"], me)} for alert in sent]
    lend = {}
    for provider in protocol.LINK_PROVIDERS:
        if provider in marked:                      # no pick until the owner says Try Again (§7.2)
            lend[provider] = {"pick": None, "why": words.lend_block("unusable", provider, link.name())}
            continue
        has = {key for key, row in rows.items() if row["provider"] == provider and _there(link, row, mac)}
        pick, why = cli_policy.lend_pick(provider, state["accounts"], state["settings"], now, held=held, has=has,
                                         to=to, no_answer=link.moves_say("silent", False, provider))
        lend[provider] = {"pick": pick, "why": why and cli_policy.LEND_WHY[why].format(main=link.name())}
    said = {
        "rev": raw["rev"], "at": now, "main": {"mac": me, "name": link.name(), "kind": idle.mac_kind()},
        "ready": bool(raw["ready"]), "settings": settings, "accounts": accounts, "providers": providers,
        "pending": raw["pending"], "report": raw["report"], "recovery": raw["recovery"] or {},
        "needs": raw.get("needs") or {"count": 0, "items": []}, "alerts": alerts,
        "events": raw["events"][:protocol.DECK_EVENTS],
        "banners": [banner for banner in raw["banners"] if banner.get("kind") in DECK_BANNERS],
        "macs": _macs(link, me), "lend": lend, "in_use": link.mac_in_use(),
        "accept_new": bool(engine.prefs.get("link_accept_new")),
        "recommender": engine.prefs.get("recommender_state") or {}}
    return {key: bounded(value, -FREE_BELOW.get(key, 0)) for key, value in said.items()}


def comparable(deck):
    """What a deck says, for "has it changed" (§5.1): without `rev`, `at`, the Macs' `heard`, every key `checked` and
    the runway's `basis_s`, which grow with the clock alone (the runway's `confidence` says when its basis matters). The
    next deck that goes for another reason, at the latest the heartbeat's, carries them."""
    def strip(value):
        if isinstance(value, dict):
            return {key: strip(item) for key, item in value.items() if key not in ("checked", "basis_s")}
        if isinstance(value, list):
            return [strip(item) for item in value]
        return value
    said = {key: value for key, value in deck.items() if key not in ("rev", "at", "macs")}
    said["macs"] = [{key: value for key, value in mac.items() if key != "heard"} for mac in deck.get("macs") or ()]
    return json.dumps(strip(said), sort_keys=True, default=str)


def bounded(value, depth=0):
    """`value` cut to what a note's free parts may hold (protocol.FREE_*): longer lists keep their newest (last)
    items, longer texts are cut, what is deeper is left out: where the reader would refuse it, and not before (§0A A50).
    A control character (but a tab and a new line in a text), a character UTF-8 can't carry and a number beyond the
    protocol's go too. So a deck, a reading, a request or its result is never dropped for its size or its characters.
    `depth`: `value`'s own in its free part, below 0 for what holds such parts."""
    if isinstance(value, str):
        return protocol.FREE_CONTROL.sub("", _utf8(value))[:protocol.FREE_TEXT_MAX]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value if -protocol.SEQ_MAX <= value <= protocol.SEQ_MAX else None
    if isinstance(value, (dict, list)) and depth >= protocol.FREE_DEPTH_MAX:
        return None
    if isinstance(value, dict):
        return {protocol.CONTROL.sub("", _utf8(str(key)))[:protocol.TEXT_MAX]: bounded(item, depth + 1)
                for key, item in list(value.items())[:protocol.FREE_ITEMS_MAX]}
    if isinstance(value, list):
        return [bounded(item, depth + 1) for item in value[-protocol.FREE_ITEMS_MAX:]]
    return value


def _utf8(text):
    return text.encode("utf-8", "replace").decode("utf-8")


def _timeless(account, now):
    """A raw account as it travels: what counts from "now" as a point in time, in whole seconds (§5.1 Times)."""
    one = copy.deepcopy(account)
    credential = dict(one.get("credential") or {})
    expires_in, days = credential.pop("expires_in", None), credential.pop("session_expires_in_days", None)
    credential["expires_at"] = None if expires_in is None else round(now + expires_in)
    credential["session_expires_at"] = None if days is None else round(now + days * 86400)
    one["credential"] = credential
    return one


def _account_link(link, row, account, *, me, to, mac, now, held, brought, claimed, marked=frozenset()):
    """`link` of one Claude Code or Codex account in the deck for Linked Mac `mac` (§5.1). `marked`: the apps whose
    sign-ins from here didn't work on that Mac (§7.2). `refused` also says that the holder's word doesn't count: neither
    this Mac nor the one `speaker` names (§0A A42 point 1). Its sign-in is then nobody's word, as after a refused look
    (A29 point 1): no Mac counts it as a working copy elsewhere (rule 1, T1) or sends one back for it (T6)."""
    provider, identity = row["provider"], row["identity"]
    ref, known = protocol.account_ref(provider, identity), link.store.account(provider, identity)
    if known is None:                               # a row the link never moved: the Main Mac's while it works
        holder, status, epoch, keep, recall = (None, "signin", 0, False, None) if is_frozen(row) else (
            me, "held", 0, False, None)
    else:
        holder, status, epoch = known["holder"], known["status"], known["epoch"]
        keep, recall = keeps(link, holder, provider, identity), known["recall"]
        status = status if status in protocol.DECK_STATUSES else "held" if holder else "signin"
    move, to_mac = link.store.open_move(provider, identity), None
    if move is not None and move["kind"] != "retire":
        status = "unknown" if now - (move["updated"] or move["created"] or now) >= protocol.UNKNOWN_AFTER else "moving"
        to_mac = move["receiver"]
    waits = isinstance(brought, dict) and not brought.get("accepted")
    block = "unusable" if provider in marked else "accept" if waits and brought.get("mac") != to else (
        cli_policy.lend_block(account, now, held=held))
    return {"ref": ref, "holder": holder, "to": to_mac, "status": status, "epoch": epoch,
            "sure": None if move is not None else link.sure(holder, mac), "dead": link.dead(ref), "keep": keep,
            "recall": recall, "returns_at": returns_at(link, provider, identity, holder, me, keep, recall),
            "lend_block": block, "brought": brought, "claimed": claimed.get(ref),
            "refused": link.refused(ref) or holder not in (None, me) and link.speaker((provider, identity)) != holder}


def keeps(link, mac, provider, identity):
    """Whether Linked Mac `mac` keeps this account, by its newest holdings. Keep It Here is pressed there and only that
    Mac acts on it (§6.4): the Main Mac's own link row never has it."""
    return any(one.get("keep") for one in link.said.get(mac, ())
               if (one["provider"], one["identity"]) == (provider, identity))


def returns_at(link, provider, identity, holder, me, keep, recall):
    """When an account a Linked Mac borrows goes back (§6.4), as its newest holdings say. None while a session uses it:
    then nobody knows."""
    if holder in (None, me) or keep or recall is not None:
        return None
    peer = link.store.peer(holder)
    said = next((one for one in link.said.get(holder, ()) if (one["provider"], one["identity"]) == (provider, identity)),
                None)
    idle = (said or {}).get("idle_s") or 0
    if peer is None or peer["heard"] is None or said is None or said.get("keep") or idle < 1:
        return None
    return round(peer["heard"] + max(0.0, link.engine.prefs.get("link_return_minutes") * 60 - idle))


def _claimed(link):
    """{account_ref: {"gone": None | unix}} of what a Mac claimed (`info.claimed`, §6.11, §0A A19). A removed Mac's
    claim counts while it stands: one made in its goodbye (§0A A36 point 1). A claim that stands is not hidden by one
    that was put away."""
    found = {}
    for peer in link.store.peers(removed=True):
        for ref, gone in (peer["info"].get("claimed") or {}).items():
            if (peer["removed"] is None or gone is None) and (found.get(ref) or {"gone": 0})["gone"] is not None:
                found[ref] = {"gone": gone}
    return found


def _there(link, row, mac):
    """Whether Linked Mac `mac` has this account, by the link's row or by its own newest word."""
    known = link.store.account(row["provider"], row["identity"])
    return (known is not None and known["holder"] == mac) or any(
        (one["provider"], one["identity"]) == (row["provider"], row["identity"]) for one in link.said.get(mac, ()))


def _macs(link, me):
    """The Macs of the link, the Main Mac first, then the Linked Macs in the order they were linked (§5.1)."""
    macs = [{"mac": me, "name": link.name(), "role": "main", "kind": idle.mac_kind(), "app": __version__, "heard": None,
             "there": True, "holds": []}]
    for peer in link.store.peers():
        holds = [{"account": one["main_id"], "provider": one["provider"], "in_use": (one.get("idle_s") or 0) < 1,
                  "kept": bool(one.get("keep"))} for one in link.said.get(peer["mac"], ()) if one.get("main_id") and (
                 link.store.account(one["provider"], one["identity"]) or {}).get("holder") == peer["mac"]]
        macs.append({"mac": peer["mac"], "name": peer["name"], "role": "linked", "kind": peer["info"].get("kind"),
                     "app": peer["app"], "heard": peer["heard"], "there": link.there(peer["mac"]),
                     "holds": holds[:protocol.LIST_MAX], "unusable": sorted(_marked(link, peer["mac"]))})
    return macs[:protocol.MACS_MAX]


def _marked(link, mac):
    """The apps whose sign-ins from this Mac didn't work on Mac `mac`: its peer `info.unusable` (§7.2)."""
    peer = link.store.peer(mac) if mac else None
    return {app for app in ((peer or {}).get("info") or {}).get("unusable") or () if app in protocol.LINK_PROVIDERS}


def merge_deck(raw: dict, deck: dict | None, link, *, now=None) -> dict:
    """A Linked Mac's own raw state, before enrich_state, with the accounts of the latest deck it has no usable row of
    (None before the first one): each `remote` true, `active` and `switchable` false. A row this Mac holds stays and
    takes the deck's label and order; frozen rows with a link row are left out. Everything else is this Mac's own:
    nothing of the Main Mac's alerts, events, job or report is in it. `link` is the LinkService; `now` the raw state's.
    The ids are as state_ids says."""
    if deck is None:
        return raw
    now, rows = link.engine.clock() if now is None else now, {row["id"]: row for row in link.engine.store.accounts()}
    mine = {}
    for account in raw["accounts"]:
        row = rows.get(account["id"])
        if row is not None and account["provider"] in protocol.LINK_PROVIDERS and not is_frozen(row):
            mine[protocol.account_ref(row["provider"], row["identity"])] = account
    merged = []
    for theirs in deck.get("accounts") or ():
        ref = (theirs.get("link") or {}).get("ref")
        if theirs["provider"] not in protocol.LINK_PROVIDERS or ref is None:
            continue                            # Claude Desktop and Antigravity stay on each Mac
        account = mine.get(ref)
        if account is not None:                 # its readings here are fresher
            merged.append({**account, "label": theirs["label"], "sort_order": theirs.get("sort_order",
                                                                                         account["sort_order"])})
            continue
        account = _with_now(theirs, now)        # only shown here: never in use here, nothing to do with it but look
        account.update(active=False, switchable=False)
        if account["credential"].get("state") == "live":
            account["credential"]["state"] = "fresh"
        merged.append(account)
    listed = {account["id"] for account in merged}      # a copied Main Mac's own frozen rows have the deck's ids
    return {**raw, "accounts": merged + [account for account in raw["accounts"] if account["id"] not in listed]}


def state_ids(engine, deck):
    """{the deck's id of a Claude Code or Codex account: its id in this Linked Mac's own state} (merge_deck): this
    Mac's usable row's where it has one, else the deck's."""
    mine = {protocol.account_ref(row["provider"], row["identity"]): row["id"] for row in engine.store.accounts()
            if row["provider"] in protocol.LINK_PROVIDERS and not is_frozen(row)}
    return {one["id"]: mine.get((one.get("link") or {}).get("ref"), one["id"]) for one in (deck or {}).get("accounts") or ()
            if one.get("provider") in protocol.LINK_PROVIDERS and (one.get("link") or {}).get("ref") is not None}


def main_raw(engine, deck: dict, now: float, *, own=None) -> dict:
    """The raw state of the Main Mac's view on a Linked Mac (§5.2): the deck's accounts, all `remote`, its providers,
    jobs, alerts, events and needs, with this Mac's service, clock and settings. `own`: this Mac's own finished state
    of the same moment (Engine.snapshot)."""
    own = own if own is not None else engine.snapshot()
    providers = copy.deepcopy(deck["providers"])
    providers["claude_cli"]["enrollment"] = copy.deepcopy(own["providers"]["claude_cli"].get("enrollment"))
    ours = [banner for banner in own["banners"] if banner["kind"] in ("demo", "safe_mode")
            or banner["kind"].startswith("link_")]
    login = own.get("login")
    return {"app": "accountdeck2", "version": own["version"], "rev": own["rev"], "mode": own["mode"],
            "safe_mode": own["safe_mode"], "ready": bool(deck.get("ready")), "read_only": False,
            "settings": copy.deepcopy(own["settings"]), "providers": providers,
            "accounts": [_with_now(account, now) for account in deck.get("accounts") or ()],
            "pending": copy.deepcopy(deck.get("pending")), "report": copy.deepcopy(deck.get("report")),
            "login": login if (login or {}).get("provider") == "codex" else None,
            "recovery": copy.deepcopy(deck.get("recovery") or {}), "notices": [],
            "alerts": [{key: value for key, value in alert.items() if key != "for"} for alert in deck.get("alerts") or ()],
            "banners": [*copy.deepcopy(ours), *(banner for banner in copy.deepcopy(deck.get("banners") or ())
                                                if banner.get("kind") in DECK_BANNERS)],
            "setup": {}, "sessions": [], "cwd": "", "events": copy.deepcopy(deck.get("events") or []),
            "last_manifest": None, "platform": copy.deepcopy(own["platform"]),
            "needs": copy.deepcopy(deck.get("needs") or {"count": 0, "items": []})}


def _with_now(account, now):
    """A deck's account as this Mac's raw state has it: times counted from this Mac's "now" again (§5.1 Times), and
    without what only the link reads."""
    one = {key: copy.deepcopy(value) for key, value in account.items() if key not in ("link", "claude_ref")}
    credential = dict(one.get("credential") or {})
    expires_at, session_at = credential.pop("expires_at", None), credential.pop("session_expires_at", None)
    credential["expires_in"] = None if expires_at is None else expires_at - now
    credential["session_expires_in_days"] = None if session_at is None else (session_at - now) / 86400
    one["credential"] = credential
    if one["provider"] == "codex":
        one.pop("health", None)                 # the deck's word for `dead` (§5.1); a Codex row has none of its own
    return one
