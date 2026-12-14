"""Needs you: the one list of what needs the owner, built once for every surface (DESIGN §3 and §4.9, decision D10).

`build(state, now=…)` reads an /api/state payload and answers the `needs` it carries. The window, the menu, the menu
bar item's dot and the count in the picker only draw that: none gathers, orders or counts by itself.
"""
from __future__ import annotations

LEVELS = ("bad", "warn", "wait", "info", "good")        # the order of the list: blocks work, will block it, a job, news, a result
COUNTED = ("bad", "warn")                               # only these need a person: the count every surface shows

# Every kind and its level; None for the one kind that takes the level of what it shows.
KINDS = {"notice": None}

ITEM_KEYS = ("key", "kind", "level", "provider", "account", "args", "actions")
ACTION_KEYS = ("id", "type", "name", "args", "where", "primary")
ACTION_TYPES = ("action", "settings", "sheet", "pane", "url")
# Who can press a button of a list that is about another Mac: someone at any linked Mac ("any": the request goes to the
# Mac the list is about), only someone sitting at that Mac ("there"), or it acts on the Mac you sit at anyway ("here").
WHERE = ("any", "there", "here")
BUTTONS = ("dismiss",)
SHEETS = ()
PANES = ()


def build(state, *, now):
    """{"count": how many items need a person, "items": [...]} for the Mac `state` describes."""
    return {"count": 0, "items": []}
