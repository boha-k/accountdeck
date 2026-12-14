"""Every text the link shows (SPEC §8), built on the server and display-ready as `rules.py`'s texts are; the page does
not mirror them. P4 fills this module; P0 holds what the standalone state needs and the names the others agree on.

Texts name Macs by their display names and accounts by their labels, never by an identity. A button that acts on
another Mac names it ("Switch Mac Studio to Work…"). Countdowns come as a time plus a text; the page may re-render
the countdown with the mirrored `countdown_text`.
"""
from __future__ import annotations

TEST_MAC = "Test Mac"                      # this Mac's name in safe mode (§4.1)
NOT_LINKED = "This Mac isn't linked."      # link.connection.text while standalone
