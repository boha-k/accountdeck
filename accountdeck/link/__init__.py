"""Linked Macs (2.4): one Main Mac keeps every sign-in, the account list and the shared settings; each Linked Mac is a
live window on it that holds only what it borrowed. The Macs talk only through sealed notes left with a carrier
(the owner's relay, or a shared folder). Linking is off until the owner sets it up; an unlinked Mac behaves as 2.3.

    protocol.py     versions, slots, payload shapes and their checks, move states and reasons, timings
    store.py        the link_* tables (inside schema 2) and LinkStore over the engine's Store
    crypto.py       sealed notes, one-time keys, invites and the pairing code
    keyring.py      two login keychain items: "AccountDeck2 link", this Mac's keys; "AccountDeck2 link ledger", what
                    a data folder put back from a copy must not wind back
    pairing.py      setting up, inviting and joining
    carrier.py      the carrier interface; the folder and in-memory carriers
    relay.py        the relay carrier (HTTPS to the owner's Cloudflare Worker)
    fake_relay.py   a loopback stand-in for the Worker, for tests
    moves.py        a sign-in moving between two Macs ("freeze, then send; take, then confirm")
    merge.py        what becomes of the sign-ins a Linked Mac already had
    service.py      LinkService: the engine's one handle on all of it
    deck.py         the Main Mac's published state and how a Linked Mac merges it
    words.py        every text the link shows

This package imports nothing at import time: `core` reads the tables' DDL from `store` while it opens a database.
"""
