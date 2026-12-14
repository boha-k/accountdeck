"""LinkService: the engine's one handle on the link (SPEC §5, §7). P4 fills it. In P0 it is the standalone stub every
other package builds against: a Mac that is not linked, which behaves exactly as 2.3 did, and whose state carries the
`link` block and the account fields of §8 with their standalone values.

Where the engine calls it (engine.py):
- `Engine.__init__`: `self.link = LinkService(self)`.
- `Engine._build`, before `intel.enrich_state`: `raw["link"] = self.link.state(now)` and
  `raw["banners"] += self.link.banners(now)`; after it, `self.link.decorate(state["accounts"], now)` (enrich keeps
  only the account keys it knows), then `contract.validate_state`.
P4 adds the rest where the spec places it: start, stop and tick beside the engine's own; `deck.merge_deck` before
enrich on a Linked Mac (§5.2); `route` first in `Engine.action` (§5.3); `watched` from `server._state` and
`Engine.looked` (§5.4); `pending` in /_health (§3.7).
"""
from __future__ import annotations

import socket
import subprocess
import threading

from ..config import safe_mode
from . import protocol, words
from .store import LinkStore

# The per-account fields of §8.2 on a standalone Mac, and for the per-Mac apps (Claude Desktop) on any Mac.
ACCOUNT_DEFAULTS = {"place": None, "in_use_on": None, "place_text": None, "remote": False, "returns_at": None,
                    "returns_text": None, "kept": False, "link_actions": [], "lend_block": None}


def account_defaults():
    """A fresh copy of ACCOUNT_DEFAULTS (its list is the caller's to change)."""
    return {**ACCOUNT_DEFAULTS, "link_actions": []}


def standalone_state(name, *, return_minutes, auto_borrow, ref=None, join=None):
    """The `link` block of a Mac that is not linked (§8.1). `ref` stays None until the Mac has an identity (its first
    link action makes one); `join` is the pairing in progress on a Mac joining a link (it is linked only at P7)."""
    return {"role": "standalone", "this_mac": {"name": name, "ref": ref}, "main": None,
            "connection": {"state": "off", "text": words.NOT_LINKED, "level": "info", "heard_at": None,
                           "carrier": None},
            "deck": None, "remote_actions": False, "poll_ms": protocol.POLL_MS, "macs": [], "moves": [],
            "requests": [], "setup": {"state": "off", "carrier": None, "carrier_text": None}, "invite": None,
            "join": join, "merge": None, "notice": None, "return_minutes": return_minutes, "auto_borrow": auto_borrow,
            "slowed_until": None}


def computer_name():
    """This Mac's display name (§4.1): its computer name, else its host name; "Test Mac" in safe mode, where no
    command runs."""
    if safe_mode():
        return words.TEST_MAC
    try:
        done = subprocess.run(["/usr/sbin/scutil", "--get", "ComputerName"], capture_output=True, text=True,
                              timeout=2, check=False)
        name = done.stdout.strip() if done.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        name = ""
    return name or socket.gethostname().split(".")[0] or "This Mac"


class LinkService:
    """The link of one engine. `role` is "standalone", "main" or "linked" (protocol.ROLES); `store` is the link's
    rows (LinkStore over the engine's Store). Every method is safe to call on a standalone Mac, where it answers as
    2.3 would, except `remote`, `action`, `swap_needed` and the ones under "for pairing.py and moves.py", which only a
    linked or joining Mac reaches.

    Pairing(service) and Moves(service) are given this object and use only these names on it, so their tests can
    stand in for it with a small object: engine, store, role, name(), keyring, carrier, pairing, moves, and the
    methods under "for pairing.py and moves.py"."""

    def __init__(self, engine):
        self.engine = engine
        self.store = LinkStore(engine.store)
        self.role = "standalone"
        # The parts: keyring.Keyring, pairing.Pairing and moves.Moves, which P4 makes here, and the carrier.Carrier in
        # use, None while this Mac is neither linked nor joining (`connect` sets it).
        self.keyring = self.pairing = self.moves = self.carrier = None
        self._name, self._name_lock = None, threading.Lock()

    def name(self):
        """This Mac's display name, read once. P4: link_meta's `name` while linked (editable in Settings)."""
        with self._name_lock:
            if self._name is None:
                self._name = computer_name()
            return self._name

    # ---- the engine's life ----
    def start(self):
        """Starts the link's threads (`ad2-link` for the carrier, `ad2-link-act` for remote actions) when this Mac is
        linked and owns the sign-ins; never in read-only mode (§7.1). Standalone: nothing to start."""

    def stop(self):
        """Stops the link's threads; returns once they have ended. Standalone: nothing to stop."""

    def tick(self, now, machine):
        """Once per engine tick: moves' idle counting and automatic returns (Moves.tick), deck publishing, reconcile.
        `machine` is the tick's ProcessSet (sessions decide "in use", §6.10). Standalone: nothing."""

    # ---- the state ----
    def state(self, now):
        """The `link` block of /api/state (§8.1). `connection.heard_at`: on a Linked Mac, when the Main Mac was last
        heard; on the Main Mac, the newest note from any Linked Mac (None before the first). `macs[].holds` lists what
        a Linked Mac holds and is empty for the Main Mac, whose rows say it themselves."""
        prefs = self.engine.prefs
        return standalone_state(self.name(), return_minutes=prefs.get("link_return_minutes"),
                                auto_borrow=prefs.get("link_auto_borrow"))

    def banners(self, now):
        """The link's banners (§8.3: link_offline, link_update, link_reconcile, link_unknown, link_removed,
        link_slowed), each as engine.py's `banner` makes them. The contract requires link_offline on a Linked Mac
        whose connection is offline. Standalone: none."""
        return []

    def decorate(self, accounts, now):
        """Sets the per-account fields of §8.2 on each account of the enriched state, in place: place, in_use_on,
        place_text, remote, returns_at, returns_text, kept, link_actions, lend_block. Standalone: the defaults."""
        for account in accounts:
            account.update(account_defaults())

    # ---- actions (§5.3) ----
    def route(self, name, body):
        """Where `Engine.action(name, body)` goes: "local" (run here as today), "remote" (a request to the Main
        Mac), "link" (`action`), or "refuse" (DeckError "Import it on Mac Studio."). Standalone: always "local"."""
        return "local"

    def remote(self, name, body, *, query=False):
        """A remote action on a Linked Mac: the request {"id": <16 hex>, "action", "body"} goes in the next ctl, sent at
        once; waits ACTION_WAIT (QUERY_WAIT with `query`). Returns the result's body; raises DeckError(error, code)
        for a refused one. On timeout an action returns {"ok": True, "queued": True, "request": id} and a query
        raises DeckError("Mac Studio didn't answer in time. Try again.", "network")."""
        raise NotImplementedError("LinkService.remote: P4")

    def action(self, name, body):
        """A `link-*` action (contract.ACTIONS, bodies in §8.3) on this Mac; its answer as `Engine.action` returns it.
        `link-invite` answers {"text", "expires_at"}: the only place an invite ever appears (§4.6)."""
        raise NotImplementedError("LinkService.action: P4")

    # ---- for pairing.py and moves.py ----
    def identity(self):
        """This Mac's crypto.Identity from the keychain item, read once; None before its first link action (Pairing
        then makes one and saves the item). KeychainError when the keychain cannot be read."""
        raise NotImplementedError("LinkService.identity: P4")

    def next_seq(self):
        """The next number of this Mac's one note counter (§4.3); every note it seals takes one, whoever seals it. A
        new block is reserved first when the counter passes the last one: in the keychain item, then
        LinkStore.raise_seq_block."""
        raise NotImplementedError("LinkService.next_seq: P4")

    def open_carrier(self, settings, *, group, member, token):
        """The carrier.Carrier for `settings` (link_meta's `carrier`: {"kind": "relay", "url"} or {"kind": "folder",
        "path"}) on which this Mac is `member`: its id, or "invite-<id>" while it joins. `token` is the member's relay
        token, None for a folder. Tests answer with a MemoryCarrier here."""
        raise NotImplementedError("LinkService.open_carrier: P4")

    def connect(self, carrier):
        """Makes `carrier` the one in use: the link thread (started when it is not running) fetches from it, the one
        before is closed, and `role` is read again from the store. Pairing calls it when the Main Mac is set up, when
        a join starts (as the invite's member, still standalone) and when the join is done (as this Mac, linked)."""
        raise NotImplementedError("LinkService.connect: P4")

    def raise_ledger(self):
        """After a durable step of a move and before any note tells of it: LinkStore.bump_ledger, then the keychain
        item (§3.4, §6.1)."""
        raise NotImplementedError("LinkService.raise_ledger: P4")

    def send_soon(self):
        """This Mac's ctl changed (a move, an answer, a request): the link thread builds and sends it now instead of
        at its next turn. Returns at once; safe under the account locks."""
        raise NotImplementedError("LinkService.send_soon: P4")

    # ---- what the rest of the app asks ----
    def deliver(self, provider, record):
        """A sign-in just made on a Linked Mac (Add, Sign In Again) goes to the Main Mac instead of being saved here
        (§6.5): cli_accounts.py and switch_codex.py call this when `role` is "linked", and Moves.deliver does it.
        Answers {"move": <id>}."""
        raise NotImplementedError("LinkService.deliver: P4")

    def watched(self, visible):
        """The page polled /api/state (`visible`: with visible=1) or the menu opened (§5.4). Standalone: nothing."""

    def pending(self):
        """True while a move of this Mac is in `freezing` or `taking`: /_health's `pending`, which install.sh waits on
        before it counts accounts (§3.7). Standalone: False."""
        return False

    def in_use(self):
        """True when this Mac is the Mac in use (§7.3), so its desktop notifications are delivered
        (Notifier.poll(..., in_use=)). Standalone: True; it notifies as today."""
        return True

    def reachable(self, within=protocol.REACHABLE_WITHIN):
        """True when the Main Mac was heard within `within` seconds (a Linked Mac's automatic returns, §6.4; the
        99 % rule, §6.6). Standalone: False: there is no Main Mac to reach."""
        return False

    def swap_needed(self, provider, reason):
        """A Linked Mac's auto-switch says its borrowed account of `provider` must be left (§6.6): sends link-borrow
        with swap_for, or keeps it to 99 % when that cannot happen. Only a Linked Mac calls it."""
        raise NotImplementedError("LinkService.swap_needed: P4")

    def reconciling(self):
        """True while this Mac reconciles (§6.11): no account with link history is read, renewed, switched to or
        moved. Standalone: False."""
        return False
