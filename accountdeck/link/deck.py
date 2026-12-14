"""The deck: what the Main Mac publishes (SPEC §5.1) and how a Linked Mac shows it: its own state with the Main Mac's
accounts beside its own, and the Main Mac's view (§5.2). P4 fills it; the deck's shape is protocol.DECK.
"""
from __future__ import annotations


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
