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


def account_fields(seat, *, view, me, main, now, minutes, reachable=True, block=None):
    """The fields of §8.2 of one Claude Code or Codex account in the state that describes the Mac `view`, asked on the
    Mac `me`: the same Mac in its own state, and the Main Mac (`main`) in that one's view on a Linked Mac. Macs go by
    their names. `seat` says where the sign-in is:

    - "holder": the Mac that has it, None for nobody; "in_use": that Mac's terminals, or its Codex, are on it;
    - "kept", "recalled", and "returns_at", the time it goes back while no session uses it, for one a Linked Mac borrows;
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
                                        held=held, brought=marks.get(account["id"]), claimed=claimed)
            holder = one["link"]["holder"]
            said = next((held for held in link.said.get(holder, ()) if (held["provider"], held["identity"]) == (
                row["provider"], row["identity"])), None) if holder not in (None, me) else None
            # Whether its sign-in works, as the Mac that has it says (§4.5 `holdings`; `dead`, §5.1); a Codex row has
            # no `health` of its own, so it says what its credential says.
            if said is not None and said.get("health"):
                one["health"] = said["health"]
            elif account["provider"] == "codex":
                one["health"] = "needs_signin" if one["credential"].get("state") == "reauth_required" else "ok"
            reading = link.reading(account["id"]) if holder not in (None, me) else None
            if reading is not None:             # the Mac that has it reads it (§4.5 `readings`)
                one.update(usage=reading["usage"], error=reading["error"], checked=reading["at"],
                           credential={**one["credential"], **{key: value for key, value in (
                               reading["credential"] or {}).items() if key in ("state", "expires_at", "last_outcome")}})
        accounts.append(bounded(one))
    if len(accounts) > protocol.ACCOUNTS_MAX:       # an honest sender never sends more (§0A A18): cut, and said
        diagnostics.log("link.deck_cut", lvl="warning", accounts=len(accounts), kept=protocol.ACCOUNTS_MAX)
        accounts = accounts[:protocol.ACCOUNTS_MAX]
    providers = copy.deepcopy(raw["providers"])
    providers.get("claude_cli", {}).pop("enrollment", None)
    settings = {key: value for key, value in raw["settings"].items() if key not in LOCAL_SETTINGS}
    alerts = [{**alert, "for": link.alert_for(alert)} for alert in raw["alerts"][:protocol.DECK_ALERTS]]
    lend = {}
    for provider in protocol.LINK_PROVIDERS:
        has = {key for key, row in rows.items() if row["provider"] == provider and _there(link, row, mac)}
        pick, why = cli_policy.lend_pick(provider, state["accounts"], state["settings"], now, held=held, has=has,
                                         to=to, no_answer=link.moves_say("silent", False, provider))
        lend[provider] = {"pick": pick, "why": why and cli_policy.LEND_WHY[why].format(main=link.name())}
    return bounded({
        "rev": raw["rev"], "at": now, "main": {"mac": me, "name": link.name(), "kind": idle.mac_kind()},
        "ready": bool(raw["ready"]), "settings": settings, "accounts": accounts, "providers": providers,
        "pending": raw["pending"], "report": raw["report"], "recovery": raw["recovery"] or {},
        "needs": raw.get("needs") or {"count": 0, "items": []}, "alerts": alerts,
        "events": raw["events"][:protocol.DECK_EVENTS],
        "banners": [banner for banner in raw["banners"] if banner.get("kind") in DECK_BANNERS],
        "macs": _macs(link, me), "lend": lend, "in_use": link.mac_in_use(),
        "accept_new": bool(engine.prefs.get("link_accept_new")),
        "recommender": engine.prefs.get("recommender_state") or {}})


def comparable(deck):
    """What a deck says, for "has it changed" (§5.1): without `rev`, `at`, the Macs' `heard` and every key `checked`."""
    def strip(value):
        if isinstance(value, dict):
            return {key: strip(item) for key, item in value.items() if key != "checked"}
        if isinstance(value, list):
            return [strip(item) for item in value]
        return value
    said = {key: value for key, value in deck.items() if key not in ("rev", "at", "macs")}
    said["macs"] = [{key: value for key, value in mac.items() if key != "heard"} for mac in deck.get("macs") or ()]
    return json.dumps(strip(said), sort_keys=True, default=str)


def bounded(value, depth=0):
    """`value` cut to what a note's free parts may hold (protocol.FREE_*): longer lists keep their newest (last)
    items, longer texts are cut, what is deeper is left out. So a deck or a reading is never dropped for its size."""
    if isinstance(value, str):
        return value[:protocol.FREE_TEXT_MAX]
    if isinstance(value, (dict, list)) and depth >= protocol.FREE_DEPTH_MAX - 1:
        return None
    if isinstance(value, dict):
        return {str(key)[:protocol.TEXT_MAX]: bounded(item, depth + 1)
                for key, item in list(value.items())[:protocol.FREE_ITEMS_MAX]}
    if isinstance(value, list):
        return [bounded(item, depth + 1) for item in value[-protocol.FREE_ITEMS_MAX:]]
    return value


def _timeless(account, now):
    """A raw account as it travels: what counts from "now" as a point in time, in whole seconds (§5.1 Times)."""
    one = copy.deepcopy(account)
    credential = dict(one.get("credential") or {})
    expires_in, days = credential.pop("expires_in", None), credential.pop("session_expires_in_days", None)
    credential["expires_at"] = None if expires_in is None else round(now + expires_in)
    credential["session_expires_at"] = None if days is None else round(now + days * 86400)
    one["credential"] = credential
    return one


def _account_link(link, row, account, *, me, to, mac, now, held, brought, claimed):
    """`link` of one Claude Code or Codex account in the deck for Linked Mac `mac` (§5.1)."""
    provider, identity = row["provider"], row["identity"]
    ref, known = protocol.account_ref(provider, identity), link.store.account(provider, identity)
    if known is None:                               # a row the link never moved: the Main Mac's while it works
        holder, status, epoch, keep, recall = (None, "signin", 0, False, None) if is_frozen(row) else (
            me, "held", 0, False, None)
    else:
        holder, status, epoch = known["holder"], known["status"], known["epoch"]
        keep, recall = bool(known["keep"]), known["recall"]
        status = status if status in protocol.DECK_STATUSES else "held" if holder else "signin"
    move = link.store.open_move(provider, identity)
    if move is not None and move["kind"] != "retire":
        status = "unknown" if now - (move["updated"] or move["created"] or now) >= protocol.UNKNOWN_AFTER else "moving"
    waits = isinstance(brought, dict) and not brought.get("accepted")
    block = "accept" if waits and brought.get("mac") != to else cli_policy.lend_block(account, now, held=held)
    return {"ref": ref, "holder": holder, "status": status, "epoch": epoch,
            "sure": None if move is not None else link.sure(holder, mac), "dead": link.dead(ref), "keep": keep,
            "recall": recall, "returns_at": _returns_at(link, provider, identity, holder, me, keep, recall),
            "lend_block": block, "brought": brought, "claimed": claimed.get(ref)}


def _returns_at(link, provider, identity, holder, me, keep, recall):
    """When an account a Linked Mac borrows goes back while no session uses it (§6.4), as its newest holdings say."""
    if holder in (None, me) or keep or recall is not None:
        return None
    peer = link.store.peer(holder)
    said = next((one for one in link.said.get(holder, ()) if (one["provider"], one["identity"]) == (provider, identity)),
                None)
    if peer is None or peer["heard"] is None or said is None or said.get("keep"):
        return None
    minutes = link.engine.prefs.get("link_return_minutes")
    return round(peer["heard"] + max(0.0, minutes * 60 - (said.get("idle_s") or 0)))


def _claimed(link):
    """{account_ref: {"gone": None | unix}} of what a Mac claimed (`info.claimed`, §6.11, §0A A19)."""
    found = {}
    for peer in link.store.peers():
        for ref, gone in (peer["info"].get("claimed") or {}).items():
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
                  "kept": bool(one.get("keep"))} for one in link.said.get(peer["mac"], ()) if one.get("main_id")]
        macs.append({"mac": peer["mac"], "name": peer["name"], "role": "linked", "kind": peer["info"].get("kind"),
                     "app": peer["app"], "heard": peer["heard"], "there": link.there(peer["mac"]),
                     "holds": holds[:protocol.LIST_MAX]})
    return macs[:protocol.MACS_MAX]


def merge_deck(raw: dict, deck: dict | None, link) -> dict:
    """A Linked Mac's own raw state, before enrich_state, with the accounts of the latest deck it has no usable row of
    (None before the first one): each `remote` true, `active` and `switchable` false. A row this Mac holds stays and
    takes the deck's label and order; frozen rows with a link row are left out. Everything else is this Mac's own:
    nothing of the Main Mac's alerts, events, job or report is in it. `link` is the LinkService."""
    raise NotImplementedError("deck.merge_deck: P4")


def main_raw(engine, deck: dict, now: float) -> dict:
    """The raw state of the Main Mac's view on a Linked Mac (§5.2): the deck's accounts, all `remote`, its providers,
    jobs, alerts, events and needs, with this Mac's service, clock and settings."""
    raise NotImplementedError("deck.main_raw: P4")
