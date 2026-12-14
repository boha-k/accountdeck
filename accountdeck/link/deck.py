"""The deck: what the Main Mac publishes (SPEC §5.1) and how a Linked Mac shows it: its own state with the Main Mac's
accounts beside its own, and the Main Mac's view (§5.2). P4 fills it; the deck's shape is protocol.DECK.
"""
from __future__ import annotations

from . import words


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
    raise NotImplementedError("deck.build_deck: P4")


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
