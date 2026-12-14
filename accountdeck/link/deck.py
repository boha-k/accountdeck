"""The deck: what the Main Mac publishes (SPEC §5.1) and how a Linked Mac merges it into its own state (§5.2).
P4 fills it; the deck's shape is protocol.DECK.
"""
from __future__ import annotations


def build_deck(engine, raw: dict) -> dict:
    """The deck payload (without the base keys) from the Main Mac's raw state, before enrich_state: rev, at, main,
    the shared settings (public minus config.LOCAL_SETTINGS), the raw claude_cli and codex accounts each with its
    "link" object (protocol.ACCOUNT_LINK), the providers' summaries, the newest DECK_ALERTS alerts and DECK_EVENTS
    events, pending, report, macs, lend, in_use and the recommender state. No Claude Desktop or Antigravity account,
    unsaved row, session, setup, health, update, platform or cwd."""
    raise NotImplementedError("deck.build_deck: P4")


def merge_deck(raw_local: dict, deck: dict | None, link) -> dict:
    """A Linked Mac's raw state from its own and the latest deck (None before the first one), before enrich_state:
    its held, Claude Desktop and unsaved rows (retired rows left out); every deck account it does not hold, with
    "remote": true and switchable false; the deck's shared settings with this Mac's LOCAL_SETTINGS; its own
    providers; alerts with the deck's ids rewritten "lk_<id>"; events merged by time. `link` is the LinkService."""
    raise NotImplementedError("deck.merge_deck: P4")
