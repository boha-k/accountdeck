"""LinkService: the engine's one handle on the link (SPEC §5, §7). P4 fills it. In P0 it is the standalone stub every
other package builds against: a Mac that is not linked, which behaves exactly as 2.3 did, and whose state carries the
`link` block and the account fields of §8 with their standalone values.

Where the engine calls it (engine.py):
- `Engine.__init__`: `self.link = LinkService(self)`.
- `Engine._build`, before `intel.enrich_state`: `raw["link"] = self.link.state(now)` and
  `raw["banners"] += self.link.banners(now)`; after it, `self.link.decorate(state["accounts"], now)` (enrich keeps
  only the account keys it knows), then `contract.validate_state`.
P4 adds the rest where the spec places it: `recover` right after the link is made, before any step that settles,
adopts, rescues, restores or senses an account (§6.11); start, stop and tick beside the engine's own; `deck.merge_deck`
before enrich on a Linked Mac, and `deck.main_raw` for the Main Mac's view there (§5.2); `route` first in
`Engine.action` (§5.3); `watched` from `server._state` and the menu (§5.4); `pending` in /_health (§3.7).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import threading
import time
import zlib
from pathlib import Path

from .. import __version__, core, diagnostics
from ..config import LOCAL_SETTINGS, SafetyViolation, safe_mode
from ..core import DeckError, is_frozen
from ..platform import idle, keychain
from ..platform.keychain import KeychainError
from . import crypto, deck as deck_module, keyring as keyring_module, protocol, words
from .carrier import CarrierError, FolderCarrier
from .keyring import Keyring, NewerItem, NoteCounter, came_along
from .moves import Moves
from .pairing import Pairing, numbered
from .relay import RelayCarrier
from .store import LinkStore

# The per-account fields of §8.2 on a standalone Mac, and for the per-Mac apps (Claude Desktop) on any Mac.
ACCOUNT_DEFAULTS = {"place": None, "in_use_on": None, "place_text": None, "remote": False, "returns_at": None,
                    "returns_text": None, "kept": False, "recalled": False, "link_actions": [], "lend_block": None,
                    "brought": None}
# What waits while the start waits for the keychain (§6.11): every move, and what makes a Mac's link. The rest of the
# `link-*` actions only show or end something, and say themselves what is in their way.
WAITS_FOR_THE_KEYCHAIN = ("link-setup", "link-join", "link-invite", "link-confirm", "link-recall", "link-remove",
                          "link-stop", "link-lend-again", "link-merge", "link-borrow", "link-give-back", "link-keep",
                          "link-unlink", "link-forget", "link-copy-use", "link-accept")
# An account that a delivery from a Linked Mac made where there was no row is marked in its row's flags (§3.1, §0A A18
# point 1, A21, A23): {"mac": that Mac's id, or null when nothing names it any more, "name": its name then, "at",
# "accepted": when the owner accepted it, or null}. Moves writes it at R5; the mark stays with the row, also after the
# link has ended, and only Remove This Mac takes an account that still waits.
BROUGHT_FLAG = "brought"

# The link thread (§4.10, §5.4). A stopping service waits this long for its threads; one that is held up by a folder's
# read or a keychain dialog ends with the process. How many dropped reasons `dropped` keeps, for the tests and doctor.
STOP_WAIT = 10.0
DROPPED_KEPT = 100
DECK_KEEP_EVERY = 60.0              # a Linked Mac stores the deck it shows at most this often (link_meta `deck`, §3.1)
# Whether core.full_sync takes the database's ledger number (§0A A27 point 3, P1). Before it does, the stamp reads as
# behind, which makes a start too careful, never too trusting.

# ---- where an action runs (§5.3) ----
# Every name of contract.ACTIONS is a `link-*` one, or in protocol.REMOTE_ACTIONS, or in one of the next two: a new one
# is put where it belongs, or tests/test_link_service.py fails. `route` refuses what it doesn't know.
# What only somebody at that Mac does: it opens a window or a file there, or changes AccountDeck itself.
HERE_ONLY = ("capture", "open", "open-folder", "test-notification", "demo-clock", "import-bundle-preview", "import-bundle",
             "import-bundle-dismiss", "check-update", "skip-update", "start-update", "agy-accept-notice")
# A sign-in runs on the Mac where the button is pressed, and what it made goes to the Main Mac (§6.5).
SIGN_IN = ("add", "finish-login", "cancel-login")
# In a Linked Mac's own view these change the Main Mac's list, so they are refused there for its accounts.
OF_THE_LIST = ("rename", "remove", "reorder", "cli-exclude", "reset-plan", "use-reset")
# The `link-*` actions and the roles of the Macs they are done on (§8.3). `link-setup` and `link-join` aren't here: they
# say themselves what is in their way.
LINK_ACTIONS = {
    "link-relay-again": ("main",), "link-invite": ("main",), "link-invite-cancel": ("main", "standalone"),
    "link-confirm": ("main",), "link-recall": ("main",), "link-remove-plan": ("main",), "link-remove": ("main",),
    "link-stop-plan": ("main",), "link-stop": ("main",), "link-lend-again": ("main",),
    "link-merge-plan": ("linked",), "link-merge": ("linked",), "link-borrow": ("linked",), "link-give-back": ("linked",),
    "link-keep": ("linked",), "link-unlink": ("linked",), "link-forget-plan": ("main", "linked"),
    "link-forget": ("main", "linked"), "link-retry": ("main", "linked"), "link-copy-use-plan": ("standalone",),
    "link-copy-use": ("standalone",),
    # An account another Mac brought waits on the Mac that keeps it, also once that Mac is on its own (§0A A21).
    "link-accept": ("main", "standalone")}


def account_defaults():
    """A fresh copy of ACCOUNT_DEFAULTS (its list is the caller's to change)."""
    return {**ACCOUNT_DEFAULTS, "link_actions": []}


def standalone_state(name, *, return_minutes, auto_borrow, accept_new, ref=None, kind=None, join=None):
    """The `link` block of a Mac that is not linked (§8.1). `ref` stays None until the Mac has an identity (its first
    link action makes one); `kind` is "laptop", "desktop" or None; `join` is the pairing in progress on a Mac joining a
    link (it is linked only at P7). `return_minutes`, `auto_borrow` and `accept_new` are the settings `link_*`."""
    return {"role": "standalone", "view": {"ref": ref, "name": name, "this": True, "role": "standalone"},
            "this_mac": {"name": name, "ref": ref, "kind": kind}, "main": None,
            "connection": {"state": "off", "text": words.NOT_LINKED, "level": "info", "heard_at": None,
                           "carrier": None},
            "deck": None, "remote_actions": False, "poll_ms": protocol.POLL_MS, "macs": [], "moves": [],
            "requests": [], "setup": {"state": "off", "carrier": None, "carrier_text": None, "address": None},
            "invite": None, "join": join, "merge": None, "lend": None, "notice": [], "return_minutes": return_minutes,
            "auto_borrow": auto_borrow, "accept_new": accept_new, "slowed_until": None}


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
    2.3 would, except `remote`, `action`, `deliver`, `swap_needed` and the ones under "for pairing.py and moves.py",
    which only a linked or joining Mac reaches.

    Pairing(service) and Moves(service) are given this object and use only these names on it, so their tests can
    stand in for it with a small object: engine, store, role, name(), keyring, carrier, pairing, moves, and the
    methods under "for pairing.py and moves.py" (`fresh` and `alert` among them)."""

    def __init__(self, engine):
        self.engine = engine
        self.store = LinkStore(engine.store)
        self.role = "standalone"
        self._name, self._name_lock = None, threading.Lock()
        # The parts: the keychain's two items and the note counter over them, pairing and the moves, and the
        # carrier.Carrier in use, None while this Mac is neither linked nor joining (`connect` sets it). Made here, and
        # none of them asks the keychain before `recover`.
        self.keyring = Keyring(engine.paths.data_dir)
        self.counter = NoteCounter(self.keyring, self.store)
        self.carrier = None
        self.pairing = Pairing(self)
        self.moves = Moves(self)
        # How the start went (§6.11). `ready`: `recover` is through. `copied`: the folder is another Mac's, and nothing
        # of its link runs here. `newer`: a newer AccountDeck wrote the items. `keys_missing`: the link's secrets are
        # gone. `locked`: the KeychainError the start waits on, None when it waits on nothing.
        self.ready = self.copied = self.newer = self.keys_missing = False
        self.locked = None
        self.told = None                    # what a restore put right (Moves.restore), for its words
        self._readopted = None              # the rows Engine.readopt_restored gave back at this start
        self._doc = None                    # the secrets item, once the start has read it
        self.hello = os.urandom(16).hex()   # this start's, in every ctl; in memory only (§6.11)
        self.unsent = True                  # a ctl is due to every peer
        # The link thread `ad2-link` fetches; `ad2-link-send` sends what `send_soon` asks for while a fetch waits. The
        # turn lock keeps a send and the taking of a note apart; the carrier's own calls wait outside it but for puts.
        self._lock, self._turn = threading.RLock(), threading.RLock()
        self._threads, self._started, self._renew = [], False, False
        self._stopping, self._wake, self._kick = threading.Event(), threading.Event(), threading.Event()
        # Since this start (times are `real_uptime`): each peer's newest hello, who echoed mine (`greeted`), when a fresh
        # ctl came from each (`heard`), when each of mine went (`ctls`, by number) and the last one to each (`sent_to`),
        # the number of each peer's first fresh ctl (`first`), which Linked Macs said they watch (`watchers`), which
        # are owed an answer to a presence note (`owed`), and when each one's deck was last looked at (`looked`).
        self.hellos, self.greeted, self.heard, self.ctls, self.first = {}, set(), {}, {}, {}
        self.sent_to, self.watchers, self.owed, self.looked = {}, {}, set(), {}
        self.started_at = self.listening = self._uptime()       # since when this Mac reached its carrier (§5.4)
        self.failures, self.failing, self.retry_at, self.last_error, self._logged = 0, None, 0.0, None, None
        self.answered, self.locked_sends, self.fetched = False, 0, 0
        # The Main Mac, of each Linked Mac: the deck it was sent last (what it said, its number, when), and its newest
        # fresh holdings and readings. A Linked Mac: the deck it shows, its number, the number of the newest one the Main
        # Mac says it sent, and when it came (this Mac's clock).
        self.decks, self.said, self.readings = {}, {}, {}
        self.deck = self.deck_number = self.deck_seq = self.deck_heard = None
        self._deck_kept = None
        self.unlinked = False               # from U5 on every ctl says so (§6.8)
        self.watching_until = 0.0           # a Linked Mac watches until then (§5.4)
        self.needs = 0                      # this Mac's own count of what needs the owner, as its last state had it
        self.dropped = []                   # why notes were dropped, the newest DROPPED_KEPT
        self.budget_day, self.budget_used, self.slowed_until = None, 0, None      # §4.13

    def name(self):
        """This Mac's display name: the one its owner gave it (link_meta's `name`), else its own, read once."""
        with self._name_lock:
            if self._name is None:
                self._name = self.store.meta("name") or computer_name()
            return self._name

    # ---- the engine's life ----
    def recover(self):
        """The link's part of a start (§6.11): what Keyring.check found is put right, then the moves left open. False
        while the keychain can't be read: the engine's own steps (Engine._finish_start) wait, and each tick asks again.
        Standalone, with no link before this one: True. Called again after True it answers True and does nothing.

        In safe mode with no keychain of a test (the login keychain is refused there) nothing can be read and nothing
        was ever written: this is a Mac without a link, as in 2.3."""
        if self.ready:
            return True
        try:
            if self._readopted is None:        # first, so that the ledger item finds those rows (§6.11)
                self._readopted = self.engine.readopt_restored(believed=self._believes_restore())
            standing = self.keyring.check(self.store, self.moves.epoch_of)
            self._recover(standing)
        except SafetyViolation:
            self.role = "standalone"
        except NewerItem:                       # never written over: the accounts work, and no note is sent
            diagnostics.log("link.newer_item", lvl="error")
            self.newer, self.role = True, self.store.role()
        except KeychainError as exc:
            if not self._may_go_on():
                return self._wait(exc)
            self.role = "standalone"            # no item: nothing of a link is in this keychain (§6.11)
        held, self.ready, self.locked = self.locked is not None, True, None
        if held:
            self.engine.release_readings("link")
        self._open_link()
        return True

    def _recover(self, standing):
        """What `recover` does with Keyring.check's answer (§6.11's table). The order is the spec's: a copied Mac first,
        then a folder put back, a start that finishes leaving, a ledger item behind the database; the open moves last."""
        if standing.keys == "copied":           # F1 and F2: then a Mac without a link
            self._moves_step("freeze_copy", standing)
            self.copied, self.role = True, "standalone"
            return
        if standing.data == "restored":        # whatever its `status` says: a folder put back is put right first
            self.told = self._moves_step("restore", standing)
        elif standing.data == "ahead":
            self.keyring.record(self.store)
        meta = self.store.all_meta()
        if standing.keys == "none" and standing.data == "none" and standing.doc is not None:
            self.keyring.delete()               # a set-up, a join or an ending cut short; the ledger item stays
        self._brought_again(standing)
        self.role = self.store.role()
        self.keys_missing = standing.keys == "missing"
        if meta.get("status") == "leaving" and self.role != "standalone":
            copied = meta.get("copied")
            if not isinstance(copied, dict) or copied.get("decided"):      # X2 would end the other Mac's link (§6.11)
                self._moves_step("finish_leaving")
            self.role = self.store.role()
        elif self.role != "standalone":
            if standing.data != "restored" and "copied" not in meta and any(
                    came_along(row) for row in self.engine.store.accounts()):
                self._moves_step("copy_gone")   # J3, cut short after the ledger item (§6.11)
            self.moves.recover()
        self._doc = standing.doc if standing.keys == "ok" else None

    def _moves_step(self, name, *args):
        """One of Moves' steps of a start. One that the moves engineer hasn't built yet is logged and left out, so that
        the start goes on as far as it can (and says so in the log)."""
        step = getattr(self.moves, name, None)
        try:
            if step is None:
                raise NotImplementedError(name)
            return step(*args)
        except NotImplementedError:
            diagnostics.log("link.recover_skipped", lvl="error", step=name)
            return None

    def _believes_restore(self):
        """Whether `db_restored` is believed (§6.11, N62, §0A A19, A23): only when the number in `link-sync` is the
        ledger item's. Before the keyring can tell (Keyring.stamped), and on a Mac that never had a link: yes."""
        stamped = getattr(self.keyring, "stamped", None)
        if stamped is None:
            return True
        try:
            return self.keyring.load_ledger() is None or bool(stamped())
        except SafetyViolation:
            return True

    def _brought_again(self, standing):
        """Rows that `readopt_restored` gave back wait for the owner again when the ledger item says so (the sixth
        element of `held`, §3.4): as brought by another Mac, which nothing here names any more (§0A A21)."""
        held = standing.ledger.held if standing.ledger is not None else {}
        now = self.engine.clock()
        for key in sorted(self._readopted or ()):
            row = self.engine.store.account(key)
            mark = held.get(protocol.account_ref(row["provider"], row["identity"])) if row is not None else None
            if mark is not None and getattr(mark, "waits", False) and not _waits((row["flags"] or {}).get(BROUGHT_FLAG)):
                self.engine.store.update(key, flags={**(row["flags"] or {}), BROUGHT_FLAG: {
                    "mac": None, "name": None, "at": now, "accepted": None}})

    def _may_go_on(self):
        """A locked keychain still says whether an item is there (§6.11). None of the two, and nothing in the database
        of a link or of a copy: there is nothing to wait for."""
        if self.store.role() != "standalone" or "copied" in self.store.all_meta():
            return False
        try:
            return not any(keychain.attributes(service, self.keyring.account, keychain=self.keyring.keychain)
                           for service in (keyring_module.SERVICE, keyring_module.LEDGER_SERVICE))
        except (DeckError, OSError):
            return False

    def _wait(self, exc):
        """The start waits for the keychain: readings are held, every switch, save, renewal, Add and move is refused as
        `busy` (Engine.action, `action`), and each tick asks again (§6.11). Logged once."""
        if self.locked is None:
            diagnostics.log("link.keychain_waits", lvl="warning", reason=getattr(exc, "reason", None))
            self.engine.hold_readings("link")
        self.locked = exc
        return False

    def start(self):
        """Starts the link's threads (`ad2-link` for the carrier, `ad2-link-send` for what goes out while a fetch waits)
        when this Mac has a carrier: it is linked, or it joins a link; never in read-only mode (§7.1). A carrier that
        comes later (`connect`) starts them then. Standalone: nothing to start."""
        self._started = True
        if self.carrier is not None:
            self._threads_up()

    def stop(self):
        """Stops the link's threads; returns once they have ended (at most STOP_WAIT each). Standalone: nothing to
        stop."""
        self._stopping.set()
        with self._lock:
            carrier, self.carrier = self.carrier, None
            threads, self._threads = self._threads, []
        if carrier is not None:
            _close(carrier)
        self._wake.set()
        self._kick.set()
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(STOP_WAIT)
                if thread.is_alive():
                    diagnostics.log("link.stop_slow", lvl="warning", thread=thread.name)

    def tick(self, now, machine):
        """Once per engine tick: the moves' idle counting and automatic returns (Moves.tick), the merge's next step
        (merge.step), a changed deck. `machine` is the tick's ProcessSet (sessions decide "in use", §6.10). A Mac
        without a link has nothing to do, unless a copy is waiting for its owner or a login waits to go back into its
        app after a link's end (§6.11, F3, C5). Nothing before `recover` is through, nor while an item is newer."""
        if not self.ready or self.newer:
            return
        if self.copied or self.role != "standalone" or self.store.all_meta().get("resume"):
            self.moves.tick(now, machine)

    def woke(self):
        """The Mac woke from sleep. The old connection may be dead and could need 35 s to notice, so the carrier is
        closed and the link thread opens a new one and asks at once (§4.10). Since the wake this Mac counts as listening
        anew (`there`, §5.4). Standalone: nothing."""
        self.listening = self._uptime()
        carrier = self.carrier
        if carrier is not None and self.role != "standalone":
            self._renew = self.unsent = True
            _close(carrier)
            self._wake.set()

    # ---- the state ----
    def rows(self, rows):
        """The accounts (Store.accounts) that this Mac's own state is made from: on a Linked Mac without those that are
        frozen and have a link row, which were given back, put away or lost. The deck shows them, and auto-switch, the
        runway and the rest never see them (§5.2). The first thing the engine asks for a state."""
        if self.role != "linked":
            return rows
        known = {(link["provider"], link["identity"]) for link in self.store.accounts()}
        return [row for row in rows if not (is_frozen(row) and (row["provider"], row["identity"]) in known)]

    def state(self, now, *, main=False):
        """The `link` block of /api/state (§8.1). `connection.heard_at`: on a Linked Mac, when the Main Mac was last
        heard; on the Main Mac, the newest note from any Linked Mac (None before the first). `macs[].holds` lists what
        a Linked Mac holds and is empty for the Main Mac, whose rows say it themselves. `main`: for the Main Mac's
        view on a Linked Mac (§5.2); only which Mac it is about and the ids of accounts held here differ then."""
        prefs = self.engine.prefs
        return standalone_state(self.name(), kind=idle.mac_kind(), return_minutes=prefs.get("link_return_minutes"),
                                auto_borrow=prefs.get("link_auto_borrow"), accept_new=prefs.get("link_accept_new"))

    def banners(self, now, *, main=False):
        """The link's banners (§8.3: link_offline, link_update, link_unknown), each as engine.py's `banner` makes them;
        `main` as in `state`. The contract requires link_offline on a Linked Mac whose connection is offline.
        Standalone: none."""
        return []

    def with_deck(self, raw, now):
        """This Mac's raw state, before enrich_state, with the accounts of the Main Mac's deck beside its own
        (deck.merge_deck). On the Main Mac, and on one that isn't linked: `raw`."""
        return raw

    def decorate(self, accounts, now, *, main=False):
        """Sets the per-account fields of §8.2 on each account of the enriched state, in place: place, in_use_on,
        place_text, remote, returns_at, returns_text, kept, recalled, link_actions, lend_block, brought; `main` as in
        `state`. Standalone: the defaults, but for the mark of an account another Mac brought (`brought`)."""
        marks = self.brought()
        for account in accounts:
            account.update(account_defaults(), brought=marks.get(account["id"]))

    def count_needs(self, state, now):
        """Fills in `link.macs[].needs` where the finished state knows it: this Mac's own count, and on a Linked Mac the
        count of the Main Mac's view (needs.join over the deck's list), so that the picker and the view agree. A Linked
        Mac's changed count goes to the Main Mac in its next ctl, which is sent soon (§5.4)."""
        count = state["needs"]["count"]
        for mac in state["link"]["macs"]:
            if mac["this"]:
                mac["needs"] = count
        if state["link"]["view"]["this"] and count != self.needs:
            self.needs = count
            if self.role == "linked":
                self.send_soon()

    def main_view(self, own):
        """The finished state of the Main Mac's view on a Linked Mac (§5.2; deck.main_raw). `own` is this Mac's own state
        of the same moment: the view has its link block, settings, banners and an open sign-in from there."""
        raise DeckError(words.GONE, "not_found")

    def login_ends(self, row):
        """When the sign-in of an account that is frozen here ends, as the Mac that has it says; None when no Mac says so."""
        return None

    # ---- accounts another Mac brought (§0A A18 point 1, A21) ----
    def brought(self):
        """{account id: {"mac", "at", "accepted"}}, as an account's `brought` says it (§8.2), of each account here that
        another Mac brought. `mac` is that Mac's ref, also once the link doesn't know it any more, and null when nothing
        names it ("another Mac", §0A A23); `accepted` is true once the owner accepted it."""
        found = {}
        for row in self.engine.store.accounts():
            mark = row["flags"].get(BROUGHT_FLAG)
            if isinstance(mark, dict):
                mac, at = mark.get("mac"), mark.get("at")
                found[row["id"]] = {"mac": protocol.short_ref("mac", mac) if isinstance(mac, str) and mac else None,
                                    "at": at if isinstance(at, (int, float)) and not isinstance(at, bool) else None,
                                    "accepted": not _waits(mark)}
        return found

    def waiting(self, provider=None):
        """The identities of the accounts here that wait for the owner: another Mac brought them, and nobody accepted
        them yet. No switch goes to one, auto-switch never picks one, and only the Mac that brought it borrows it (§0A
        A18 point 1 a, b). `provider`: of that app only."""
        return {row["identity"] for row in self.engine.store.accounts()
                if provider in (None, row["provider"]) and _waits(row["flags"].get(BROUGHT_FLAG))}

    def added(self, account_id):
        """The history line of an account that R5 marked (`flags.brought`), once its transaction is committed: "MacBook
        Pro added alpha@example.com." (§4.9, §6.5). The e-mail is what the provider said, never the note (§0A A21 point
        2): without one, "MacBook Pro added an account." The alert and the Needs you item `added` come from the state."""
        row = self.engine.store.account(account_id)
        mark = row and row["flags"].get(BROUGHT_FLAG)
        if isinstance(mark, dict):
            self.engine.store.event("link", words.added(mark.get("name") or self._known_as(mark.get("mac")),
                                                        row["email"]))

    def _known_as(self, mac):
        """The name of the Mac with the id `mac`, while the link knows it."""
        peer = self.store.peer(mac) if isinstance(mac, str) and self.role != "standalone" else None
        return peer["name"] if peer is not None else None

    # ---- actions (§5.3) ----
    def macs(self):
        """The Macs of the link, as `target` and `route` know them: {ref: {"name", "role", "this"}}, this Mac among
        them once it has an identity."""
        mac = self.store.meta("mac")
        if mac is None:
            return {}
        found = {protocol.short_ref("mac", mac): {"name": self.name(), "role": self.role, "this": True}}
        for peer in self.store.peers() if self.role != "standalone" else ():
            found[protocol.short_ref("mac", peer["mac"])] = {"name": peer["name"], "role": peer["role"], "this": False}
        return found

    def target(self, ref):
        """Which Mac `ref` (mac_<6 hex>, as the state names it) is: "this" (this Mac's own, or None), "main" (the Main
        Mac, on a Linked Mac) or "linked" (any other Mac of the link). `not_found` for any other: a page can still show
        a Mac that has gone."""
        if ref is None:
            return "this"
        mac = self.macs().get(ref) if isinstance(ref, str) else None
        if mac is None:
            raise DeckError(words.GONE, "not_found")
        return "this" if mac["this"] else "main" if mac["role"] == "main" else "linked"

    def of_main(self, ref):
        """Whether `ref` (`target`) is the Main Mac, seen from a Linked Mac. Refuses another Linked Mac: whatever is to be
        seen or done there is there."""
        where = self.target(ref)
        if where == "linked":
            raise DeckError(words.do_this_on(self.macs()[ref]["name"]), "unsupported")
        return where == "main"

    def main_name(self):
        """The Main Mac's name on a Linked Mac, else None."""
        return next((mac["name"] for mac in self.macs().values() if mac["role"] == "main" and not mac["this"]), None)

    def deck_account(self, body, *, held=False):
        """The label of the account `body` names (`id`, or the first such one of `ids`) when this Mac only shows it: a row
        of the Main Mac's deck. With `held` also of one this Mac has from there, or is sending there, which is on the
        Main Mac's list just the same. None for any other, and on a Mac that isn't linked."""
        if self.role != "linked":
            return None
        ids = body.get("ids") if isinstance(body.get("ids"), list) else [body.get("id")]
        for key in (one for one in ids if isinstance(one, str)):
            row = self.engine.store.account(key) if held else None
            if row is not None and self._the_main_macs(row):
                return row["label"]
        return None

    def _the_main_macs(self, row):
        """Whether the account of this row of this Linked Mac is on the Main Mac's list: this Mac has it from there (it
        lists it in `holdings`), or a move of it is open, a delivery among them (§5.3; the code review's F4)."""
        if row["provider"] not in protocol.LINK_PROVIDERS:
            return False
        who = row["provider"], row["identity"]
        if self.store.open_move(*who) is not None or self.store.waiting(*who):
            return True
        known = self.store.account(*who)
        return known is not None and known["holder"] == self.store.meta("mac") and (
            known["status"] in protocol.HOLDING_STATUSES)

    def route(self, name, body):
        """Where `Engine.action(name, body)` goes: "local" (run here as today), "remote" (a request to the Main Mac,
        `remote`) or "link" (`action`). An action that isn't done on the Mac `body` names, or not from here, raises the
        sentence that says where it is done (`unsupported`). On a Mac that isn't linked everything else is "local"."""
        if name.startswith("link-"):
            return "link"               # its `mac`, where it has one, is the Linked Mac it is about
        if self.of_main(body.get("mac")):
            if name in protocol.REMOTE_ACTIONS:
                return "remote"
            if name in SIGN_IN and body.get("provider") in protocol.LINK_PROVIDERS:
                return "local"
            raise DeckError(words.do_this_on(self.main_name()), "unsupported")
        if (label := self.deck_account(body, held=name in OF_THE_LIST)) is not None:
            raise DeckError(words.change_there(self.main_name(), label), "unsupported")
        return "local"

    def remote(self, name, body, *, query=False):
        """A remote action on a Linked Mac: the request {"id": <16 hex>, "action", "body"} goes in the next ctl, sent at
        once; waits ACTION_WAIT (QUERY_WAIT with `query`). Returns the result's body; raises DeckError(error, code)
        for a refused one. On timeout an action returns {"ok": True, "queued": True, "request": id} and a query
        raises DeckError("Mac Studio didn't answer in time. Try again.", "network")."""
        raise NotImplementedError("LinkService.remote: P4")

    def serve(self, name, body, via):
        """On the Main Mac: runs what the Linked Mac `via` asked for (`remote` there), as a click here would. What isn't in
        protocol.REMOTE_ACTIONS is refused, and so is a setting every Mac keeps for itself."""
        if name not in protocol.REMOTE_ACTIONS:
            raise DeckError(words.do_this_on(self.name()), "unsupported")
        if name == "history":
            return self.engine.history(body.get("id"), body.get("since"), body.get("limit") or 700)
        if name == "settings":
            patch = body.get("patch")
            if not isinstance(patch, dict) or LOCAL_SETTINGS & set(patch):
                raise DeckError("These settings belong to each Mac.", "invalid")
            return self.engine.update_settings(patch)
        return self.engine.action(name, {**body, "via": via})

    def action(self, name, body):
        """A `link-*` action (contract.ACTIONS, bodies in §8.3) on this Mac; its answer as `Engine.action` returns it.
        Each is a method of its name (`_link_borrow`). P4 writes them; the demo has its own.
        `link-invite` answers {"text", "expires_at"}: the only place an invite ever appears (§4.6)."""
        from .pairing import NOT_MAIN, OTHER_OWNER        # pairing.py reaches this module through its tests' stand-ins
        if not self.engine.owns_login:
            raise DeckError(OTHER_OWNER, "read_only")
        if body.get("via") is not None:     # done only by someone at this Mac (`serve` never brings one here)
            raise DeckError(words.do_this_on(self.name()), "unsupported")
        if not self.ready and name in WAITS_FOR_THE_KEYCHAIN:
            raise DeckError(words.KEYCHAIN_WAIT, "busy")
        roles = LINK_ACTIONS.get(name, protocol.ROLES)
        if self.role not in roles:
            raise DeckError(words.do_this_on(self.main_name()) if self.role == "linked" and "main" in roles else
                            words.ON_A_LINKED_MAC if self.role == "main" and "linked" in roles else
                            words.NOT_COPIED if roles == ("standalone",) else
                            NOT_MAIN if "main" in roles else words.NOT_LINKED, "unsupported")
        handler = getattr(self, "_" + name.replace("-", "_"), None)
        if handler is None:
            raise NotImplementedError(f"LinkService: {name} (P4)")
        return handler(body)

    def _link_accept(self, body):
        """Use It Here on accounts another Mac brought (§0A A18 point 1 d, A21, A23): each is an account like any other
        from now on, and its mark stays, with the time it was accepted. One that doesn't wait is no error. Only here:
        `action` refuses a request from afar, and a Linked Mac. While linked the same transaction raises `ledger`, and
        the ledger item follows (its `held` stops saying that the account waits); on a Mac on its own no item follows."""
        provider, ids = body.get("provider"), body.get("ids")
        if provider not in protocol.LINK_PROVIDERS or not isinstance(ids, list) or not ids or not all(
                isinstance(key, str) for key in ids):
            raise DeckError("Choose the accounts to use here.", "invalid")
        known = {row["id"]: row for row in self.engine.store.accounts()}
        if any(key not in known or known[key]["provider"] != provider for key in ids):
            raise DeckError("That account no longer exists.", "not_found")
        linked, now, accepted = self.role != "standalone", self.engine.clock(), []
        with self.store.transaction():
            for key in dict.fromkeys(ids):
                row = self.engine.store.account(key)
                mark = row and row["flags"].get(BROUGHT_FLAG)
                if _waits(mark):
                    self.store.update_account(key, flags={**row["flags"], BROUGHT_FLAG: {**mark, "accepted": now}})
                    accepted.append((row, mark))
            if accepted and linked:
                self.store.bump_ledger()
        if accepted and linked:
            try:
                self.raise_ledger()
            except (DeckError, OSError) as exc:     # the item follows with the next step; until then no note leaves
                diagnostics.log("link.ledger_waits", lvl="warning", code=getattr(exc, "code", None))
        for row, mark in accepted:
            self.engine.store.event("link", words.accepted(row["email"], self._known_as(mark.get("mac")) or
                                                           mark.get("name")))
        return {}

    # ---- for pairing.py and moves.py ----
    def identity(self):
        """This Mac's crypto.Identity, asked of the keyring (`keyring.load().identity`) each time, because a set-up and
        a join make new keys; None before the first one. It answers during a join already, so it is no sign of a link:
        `store.role()` is. KeychainError when the keychain cannot be read."""
        doc = self.keyring.load()
        return doc.identity if doc is not None else None

    def next_seq(self):
        """The next number of this Mac's one note counter (§4.3); every note it seals takes one, whoever seals it. A
        new block is reserved first when the counter passes the last one: in the keychain item, then
        LinkStore.raise_seq_block."""
        return self.counter.next()

    def open_carrier(self, settings, *, group, member, token):
        """The carrier.Carrier for `settings` (link_meta's `carrier`: {"kind": "relay", "url"} or {"kind": "folder",
        "path"}) on which this Mac is `member`: its id, or "invite-<id>" while it joins. `token` is the member's relay
        token, None for a folder. A folder reads only the files of the Macs this one may hear from (`_senders`; §4.12).
        Tests answer with a MemoryCarrier here."""
        kind = settings.get("kind") if isinstance(settings, dict) else None
        if kind == "relay":
            return RelayCarrier(settings["url"], group, member, token)
        if kind == "folder":
            return FolderCarrier(Path(settings["path"]), group, member, senders=self._senders)
        raise DeckError(words.UNKNOWN_CARRIER, "invalid")

    def _senders(self):
        """The Macs whose notes a shared folder's fetch reads (§4.12): on the Main Mac its peers, a removed one until
        its relay member is gone, and the members of its open invites; on a Linked Mac, and on one that joins, the Main
        Mac. None, every sender, when pairing can't say: then strangers' files only cost time."""
        role = self.store.role()
        if role == "main":
            members = self._invite_members()
            return None if members is None else members | {
                peer["mac"] for peer in self.store.peers(removed=True) if "gone" not in peer["info"]}
        main = self.store.meta("main") if role == "linked" else self._joining_main()
        return None if main is None else {main}

    def _invite_members(self):
        """The relay members ("invite-<id>") of the Main Mac's open invites, and of those whose Mac is linked and not
        heard yet; None when pairing keeps them otherwise than this reads."""
        pairing = self.pairing
        try:
            with pairing._lock:
                return {one.member for one in (pairing._invited, *pairing._closing) if one is not None}
        except AttributeError:
            return None

    def _joining_main(self):
        """The Main Mac's id while this Mac joins it, else None."""
        joining = getattr(self.pairing, "_joining", None)
        return getattr(getattr(joining, "invite", None), "main_mac", None)

    def connect(self, carrier):
        """Makes `carrier` the one in use, or none with None: the link thread (started when it is not running) fetches
        from it, the one before is closed, and `role` and the keys are read again. It never waits for the link thread,
        which calls it too. Pairing calls it when the Main Mac is set up or its relay is set up again, when a join
        starts (as the invite's member, still standalone), when one ends and when it is done (as this Mac, linked)."""
        with self._lock:
            old, self.carrier = self.carrier, carrier
        if old is not None and old is not carrier:
            _close(old)
        if self.copied:                         # a copied Mac's database names the old link until a join is through
            try:
                self.copied = self.keyring.copied(self.store)
            except KeychainError:
                pass
        self.role = "standalone" if self.copied else self.store.role()
        self.unsent, self._renew, self.failures, self.failing, self.retry_at = True, False, 0, None, 0.0
        if carrier is not None:
            self._threads_up()
            self._wake.set()
            self._kick.set()

    def _open_link(self):
        """The carrier of this Mac's link, once its start is through: from the secrets item. Not on a copied Mac, nor
        with a newer item or missing keys; a joining Mac's carrier is pairing's."""
        if self.role == "standalone" or self.copied or self.newer or self._doc is None or not self._doc.carrier:
            return
        doc = self._doc
        try:
            self.connect(self.open_carrier(doc.carrier, group=doc.group, member=doc.mac, token=doc.relay_token))
        except (DeckError, OSError, ValueError, KeyError) as exc:
            diagnostics.log("link.carrier_open_failed", lvl="warning", error=type(exc).__name__)
            self._renew = True

    def _reopen(self):
        """A new carrier for this Mac's link: after a wake, and for every try after an `auth` or `gone` error, so that a
        stale read position can't starve it (§4.10)."""
        self._renew = False
        if self.role == "standalone" or self.copied:
            return
        doc = self.keyring.load()
        if doc is not None and doc.carrier:
            self.connect(self.open_carrier(doc.carrier, group=doc.group, member=doc.mac, token=doc.relay_token))

    def _threads_up(self):
        """`ad2-link` and `ad2-link-send`, once `start` was called and unless they run; never in read-only mode."""
        with self._lock:
            if not self._started or self._stopping.is_set() or getattr(self.engine, "read_only", False) or any(
                    thread.is_alive() for thread in self._threads):
                return
            self._threads = [threading.Thread(target=self._fetching, name="ad2-link", daemon=True),
                             threading.Thread(target=self._sending, name="ad2-link-send", daemon=True)]
            for thread in self._threads:
                thread.start()

    def raise_ledger(self):
        """The keychain's half of a durable step, after its commit and before any note tells of it (§3.4, §6.1). A step
        of Moves has raised `ledger` in its own transaction (LinkStore.bump_ledger); pairing's have not, so it is raised
        here first when `Keyring.settled(store)` says that the two agree. Then `Keyring.record(store)`, whose
        KeychainError goes to the caller. While `settled` is False no note leaves this Mac: the link thread calls this,
        never `record` alone (§0A A27 point 2). Then the disk keeps it all (`barrier`), and `link-sync` has the
        database's number (§0A A19)."""
        if self.keyring.settled(self.store):
            self.store.bump_ledger()
        self.keyring.record(self.store)
        self.barrier()

    def barrier(self):
        """The disk has everything before a note tells of it (§6.1), and `link-sync` the database's `ledger` whole, the
        stamp that keyring.stamp reads (core.full_sync; §0A A27 point 3)."""
        core.full_sync(self.engine.paths.data_dir, self.store.ledger())

    def send_soon(self):
        """This Mac's ctl changed (a move, an answer, a request, a Mac added): the link thread builds and sends every
        peer's now instead of at its next turn. Returns at once; safe under the account locks."""
        self.unsent = True
        self._kick.set()
        if self.role == "linked":
            self._wake.set()                    # a Linked Mac that polls now waits for the answer (§5.4)

    def fresh(self, mac):
        """True once a fresh note has come from `mac` since this start (§6.11): one that echoes this service's `hello`.
        Until then nothing that Mac sends is acted on, and no move with it starts. Standalone: False."""
        return mac in self.greeted

    def recent(self, mac):
        """True when the newest ctl from `mac` echoes one this Mac sent it within RECENT (over a shared folder
        RECENT_FOLDER; §5.4, §6.11, §0A A10, A11): what has to happen now or not at all goes by it."""
        peer = self.store.peer(mac) if self.fresh(mac) else None
        sent = self.ctls.get((mac, peer["seq_echo"])) if peer is not None else None
        limit = protocol.RECENT_FOLDER if getattr(self.carrier, "kind", None) == "folder" else protocol.RECENT
        return sent is not None and self._uptime() - sent <= limit

    def there(self, mac):
        """Whether `mac` is there (§5.4, §0A A10): True when a fresh note came from it within OFFLINE_AFTER; False when
        none came for that long while this Mac has been awake and reached its carrier all that time (since its start,
        its last wake, and its carrier's last failure of OFFLINE_HOT or longer); None when it can't tell yet."""
        since = self._uptime() - protocol.OFFLINE_AFTER
        if self.heard.get(mac, since) > since:
            return True
        return False if self.listening <= since and self.failing is None else None

    def deck_is_current(self):
        """A Linked Mac: whether its deck is the newest the Main Mac sent, as a recent ctl of it says (§6.11). One that
        asks this in vain counts as watching (§5.4), so the Main Mac answers its next ctl at once."""
        if self.role != "linked":
            return self.role == "main"
        current = self.deck is not None and self.deck_number == self.deck_seq and self.recent(self.store.meta("main"))
        if not current:
            self.watching_until = max(self.watching_until, self._uptime() + protocol.WATCH_HOLD)
            self.send_soon()
        return current

    def dead(self, ref):
        """The Main Mac: whether the Mac that has the account `ref` says itself that its sign-in no longer works (§5.1):
        its own usable row (Claude Code: health `needs_signin`; Codex: credential `reauth_required`), or the `health` in
        the newest fresh holdings of the Linked Mac that has it. What a removed Mac says doesn't count."""
        for row in self.engine.store.accounts():
            who = row["provider"], row["identity"]
            if row["provider"] not in protocol.LINK_PROVIDERS or protocol.account_ref(*who) != ref:
                continue
            if not is_frozen(row):
                return row["credential_state"] == "reauth_required" or row["flags"].get("health") == "needs_signin"
            holder = (self.store.account(*who) or {}).get("holder")
            return any(one["health"] == "needs_signin" for mac, said in self.said.items()
                       if holder in (None, mac) and (self.store.peer(mac) or {}).get("removed") is None
                       for one in said if (one["provider"], one["identity"]) == who)
        return False

    def sure(self, holder, mac):
        """`link.sure` in the deck for Linked Mac `mac` (§7.4): True when the Mac that has the account is the Main Mac,
        or has answered since `mac` was added (its `seq_echo` is above `mac`'s `info.since`); False when it is silent
        (`there`); None when nobody has it, or nothing is known yet."""
        if holder is None:
            return None
        if holder == self.store.meta("mac"):
            return True
        peer, other = self.store.peer(mac), self.store.peer(holder)
        if peer is None or other is None:
            return None
        if other["seq_echo"] > (peer["info"].get("since") or 0):
            return True
        return False if self.there(holder) is False else None

    def mac_in_use(self):
        """The id of the Mac in use (§7.3, §0 D3): of this Mac and the Macs heard within HEARD_FOR, the one whose
        keyboard or mouse was used last. This Mac when nobody says."""
        best, least, now = self.store.meta("mac"), idle.seconds_since_input(), self.engine.clock()
        for peer in self.store.peers():
            info, heard = peer["info"], peer["heard"]
            if heard is None or now - heard > protocol.HEARD_FOR or not isinstance(info.get("idle_s"), (int, float)):
                continue
            then = info["idle_s"] + max(0.0, now - (info.get("idle_at") or heard))
            if least is None or then < least:
                best, least = peer["mac"], then
        return best

    def alert_for(self, alert):
        """`for` of an alert in the deck: the id of the Mac that shows it as a notification, the Mac in use (§7.3)."""
        return self.mac_in_use()

    def reading(self, main_id):
        """The Main Mac: the newest reading of an account by the Linked Mac that has it, or None (§4.5 `readings`)."""
        holder = (self.store.account_by_main_id(main_id) or {}).get("holder")
        return self.readings.get((holder, main_id))

    def alert(self, window, *, account=None, **args):
        """Raises an alert of kind `link`. `window` says which one (§8.3's list, "moved_here" to "put_away"), `account`
        is this Mac's row id or None, and `args` fill in the words, which are alerts.LINK's. What another Mac did
        (`wrong_account`, `removed_afar`, `mac_quiet`) goes to AlertEngine.tell, which raises it after the quiet hours
        and whatever `alerts_enabled` says; `copied`, `claimed` and `added` the alert engine finds in the state itself
        (§0A A18 point 4). The rest is raised here while alerts are on."""
        from .. import alerts
        if window in ("copied", "claimed", "added"):
            return
        now, engine = self.engine.clock(), self.engine
        try:
            if window in alerts.TOLD:
                engine.alert_engine.tell(window, now, account=account, **args)
            elif engine.prefs.get("alerts_enabled"):
                engine.store.add_alert({**alerts.link_alert(window, now, account=account, **args), "at": now})
            else:
                return
        except (KeyError, ValueError, TypeError) as exc:
            diagnostics.log_exception("link.alert_failed", exc, window=window)
            return
        engine.bump()

    # ---- the link thread (§4.10, §5.4) ----
    def turn(self, wait=0.0):
        """One turn of `ad2-link`: what is due goes out, the carrier is asked (waiting up to `wait` seconds), what came
        is taken, a ctl before a deck (§4.3), and pairing does its part. True when something came or went, or still has
        to go; after a failure only while fewer than three failed in a row (the thread then waits longer and longer,
        BACKOFF). The rig calls it as the thread does."""
        if self._renew:
            try:
                self._reopen()
            except (KeychainError, DeckError, OSError, ValueError, KeyError) as exc:
                self._renew, self.retry_at = True, self._uptime() + protocol.BACKOFF_FIRST
                diagnostics.log("link.carrier_open_failed", lvl="warning", error=type(exc).__name__)
                return False
        carrier = self.carrier
        if carrier is None:
            return False
        self.fetched = 0
        try:
            try:
                sent = self._send()
                self.locked_sends = 0
            except KeychainError as exc:        # the notes wait; what comes is still taken
                sent, self.locked_sends = False, self.locked_sends + 1
                if self.locked_sends == 1:
                    diagnostics.log("link.send_waits", lvl="warning", reason=getattr(exc, "reason", None))
            items = self._fetch(carrier, wait)
        except CarrierError as error:
            self._failed(error)
            self._tick_pairing()
            return self.failures < 3
        self._reached()
        self.fetched = len(items)
        for item in sorted(items, key=lambda one: one.slot == "deck"):
            self._take_one(item)
        self._tick_pairing()
        return bool(items) or sent or (self.unsent and self.role != "standalone" and self.locked_sends < 3)

    def _fetching(self):
        """`ad2-link`: turns, waiting as §5.4 says, pausing as §4.10, §4.12 and §4.13 say."""
        while not self._stopping.is_set():
            try:
                if self.carrier is None and not self._renew:
                    self._pause(protocol.LINKED_IDLE_POLL)      # `connect` wakes it
                    continue
                left = self.retry_at - self._uptime()
                if left > 0:
                    self._pause(left, hard=True)
                    continue
                wait, pause = self._cadence()
                started = time.monotonic()
                self.turn(wait)
                if self.failures or self.retry_at > self._uptime():
                    continue
                if wait > 0 and not self.fetched and time.monotonic() - started < 1.0:
                    pause = max(pause, protocol.EMPTY_PAUSE)    # an early empty answer (§4.10)
                if pause:
                    self._pause(pause)
            except Exception as exc:
                diagnostics.log_exception("link.thread_failed", exc)
                self._pause(protocol.BACKOFF_FIRST)

    def _sending(self):
        """`ad2-link-send`: sends what `send_soon` asked for while a fetch waits, and what falls due by time (§5.1,
        §5.4); it looks every DECK_GAP_HOT."""
        while not self._stopping.is_set():
            self._kick.wait(protocol.DECK_GAP_HOT)
            self._kick.clear()
            if self._stopping.is_set() or self.carrier is None or self.retry_at > self._uptime():
                continue
            try:
                self._send()
            except (CarrierError, KeychainError):
                self.unsent = True              # the link thread tries again at its next turn
            except Exception as exc:
                diagnostics.log_exception("link.send_failed", exc)

    def _cadence(self):
        """(wait, pause): how long the next fetch may wait, and the pause after it (§4.12, §4.13, §5.4)."""
        if self._slowed():
            return 0.0, protocol.SLOW_POLL
        busy = self._busy()
        if getattr(self.carrier, "kind", None) == "folder":
            return 0.0, protocol.FOLDER_POLL_BUSY if busy else protocol.FOLDER_POLL_IDLE
        return (protocol.WAIT, 0.0) if busy else (0.0, protocol.LINKED_IDLE_POLL)

    def _busy(self):
        """Whether this Mac waits on its carrier (§5.4): the Main Mac while it has a Linked Mac or an open invite; a Linked
        Mac while it watches, has an open move or request, has heard nothing fresh since its start, or its user is
        active; a Mac that joins."""
        if self.role == "main":
            return bool(self.store.peers()) or bool(self._invite_members())
        if self.role == "standalone":
            return True
        idle_s = idle.seconds_since_input()
        return (self._watching() or bool(self.store.moves(open_only=True)) or self.store.meta("main") not in self.greeted
                or (idle_s is not None and idle_s <= protocol.ACTIVE_HOLD))

    def _pause(self, seconds, *, hard=False):
        """Waits `seconds`, less when something asks for the carrier at once (`_wake`). A `hard` pause, a backoff, ends
        early only for a new carrier."""
        end = time.monotonic() + seconds
        while not self._stopping.is_set():
            left = end - time.monotonic()
            if left <= 0:
                return
            if self._wake.wait(left):
                self._wake.clear()
                if not hard or not self.failures:
                    return

    def _fetch(self, carrier, wait):
        self._count()
        return carrier.fetch(wait)

    def _count(self):
        """One request to the relay, against the budget of the UTC day (§4.13): past BUDGET this Mac polls slowly until
        the day ends, and `slowed_until` says so."""
        if getattr(self.carrier, "kind", None) != "relay":
            return
        day = int(self.engine.real_time() // 86400)
        if day != self.budget_day:
            if self.slowed_until is not None:
                self.engine.bump()
            self.budget_day, self.budget_used, self.slowed_until = day, 0, None
        self.budget_used += 1
        if self.budget_used > protocol.BUDGET and self.slowed_until is None:
            self.slowed_until = (day + 1) * 86400.0
            diagnostics.log("link.budget", lvl="warning", used=self.budget_used)
            self.engine.bump()

    def _slowed(self):
        return self.slowed_until is not None and self.engine.real_time() < self.slowed_until

    def _failed(self, error):
        """A carrier error (§4.10): pairing hears of it, and the next try waits BACKOFF, doubling, or the Retry-After;
        after `auth` or `gone` it is made with a new carrier. No carrier error ends a link (§0A A4)."""
        self._tick_pairing_failed(error)
        now = self._uptime()
        first = not self.failures
        self.failures += 1
        self.failing = now if self.failing is None else self.failing
        self.last_error = error.kind
        delay = min(protocol.BACKOFF_FIRST * 2 ** min(self.failures - 1, 16), protocol.BACKOFF_MAX)
        if error.retry_after is not None:
            delay = min(max(float(error.retry_after), 0.0), protocol.RETRY_AFTER_MAX)
        self.retry_at = now + delay
        if error.kind in ("auth", "gone"):
            self._renew = True
        if first or error.kind != self._logged:
            diagnostics.log("link.carrier_failed", lvl="warning", kind=error.kind, status=error.status)
            self._logged = error.kind
        if first:
            self.engine.bump()

    def _tick_pairing_failed(self, error):
        try:
            self.pairing.carrier_failed(error)
        except Exception as exc:
            diagnostics.log_exception("link.pairing_failed", exc)

    def _reached(self):
        """The carrier answered: a failure of OFFLINE_HOT or longer counts as a gap in listening (§5.4)."""
        self.answered = True
        if self.failures or self.failing is not None:
            if self.failing is not None and self._uptime() - self.failing >= protocol.OFFLINE_HOT:
                self.listening = self._uptime()
            self.failures, self.failing, self.retry_at, self.last_error, self._logged = 0, None, 0.0, None, None
            self.engine.bump()

    def _tick_pairing(self):
        try:
            self.pairing.tick(self.engine.clock())
        except Exception as exc:
            diagnostics.log_exception("link.pairing_failed", exc)

    def _send(self):
        """What is due goes out (§4.3 Sending, §5.1, §5.4): a ctl to each peer when something asked for one, when that
        peer is owed an answer, by HEARTBEAT and, from a Linked Mac, by PRESENCE_EVERY and ACTIVE_EVERY; from the Main
        Mac a deck with a ctl, when it says something new. True when a note went. Nothing leaves while the ledger item
        lags the database: it is written again first, with its barrier (§3.4, §0A A27 point 2)."""
        with self._turn:
            carrier = self.carrier
            if carrier is None or self.role == "standalone" or not self.ready or self.newer:
                return False
            if not self.keyring.settled(self.store):
                self.raise_ledger()
                self.unsent = True
            now, everyone, sent = self._uptime(), self.unsent, False
            self.unsent = False                 # first: what is asked for on the way goes out next time
            try:
                for peer in self.store.peers(removed=True):
                    if "gone" in peer["info"]:
                        continue
                    mac = peer["mac"]
                    deck = self._deck_due(peer, now) if self.role == "main" and peer["removed"] is None else None
                    if not (everyone or deck is not None or self._ctl_due(peer, now)):
                        continue
                    number = self.next_seq()
                    deck_number = self.next_seq() if deck is not None else None
                    self.ctls[mac, number] = self.sent_to[mac] = now
                    self.owed.discard(mac)
                    self._put(carrier, peer, "ctl", number, self._ctl(peer, deck_number))
                    if deck is not None:
                        self._put(carrier, peer, "deck", deck_number, deck[0])
                        self.decks[mac] = deck[1], deck_number, now
                    sent = True
            except BaseException:
                self.unsent = True
                raise
            for key in [key for key, at in self.ctls.items() if now - at > protocol.RECENT_FOLDER]:
                del self.ctls[key]
            return sent

    def _ctl_due(self, peer, now):
        mac = peer["mac"]
        last = self.sent_to.get(mac)
        if last is None or now - last >= protocol.HEARTBEAT or mac in self.owed:
            return True
        if self.role != "linked":
            return False
        if self._watching(now) and now - last >= protocol.PRESENCE_EVERY:
            return True
        idle_s = idle.seconds_since_input()
        return idle_s is not None and idle_s <= protocol.ACTIVE_HOLD and now - last >= protocol.ACTIVE_EVERY

    def _deck_due(self, peer, now):
        """(the deck, what it says) for that Linked Mac when it is due (§5.1): with every heartbeat, after its new hello
        and a remote action's result, else when it says something new, looked at every DECK_GAP_HOT while that Mac
        watches and DECK_GAP otherwise, and only while it was heard within AWAKE_FOR. None when nothing is due."""
        mac, before = peer["mac"], self.decks.get(peer["mac"])
        heartbeat = before is None or now - before[2] >= protocol.HEARTBEAT
        if not heartbeat:
            heard = self.heard.get(mac)
            gap = protocol.DECK_GAP_HOT if self._watches(mac, now) else protocol.DECK_GAP
            if heard is None or now - heard > protocol.AWAKE_FOR or now - self.looked.get(mac, -gap) < gap or (
                    now - before[2] < gap):
                return None
        self.looked[mac] = now
        payload = self._new_deck(peer)
        if payload is None:
            return None
        what = deck_module.comparable(payload)
        return None if not heartbeat and before[0] == what else (payload, what)

    def _new_deck(self, peer):
        """The deck for that Linked Mac, from the Main Mac's newest raw state (Engine.raw, §5.1)."""
        self.engine.snapshot()
        raw = self.engine.raw
        return None if raw is None else deck_module.build_deck(self.engine, raw, peer["mac"])

    def _put(self, carrier, peer, slot, number, payload):
        identity, group = self.identity(), self.store.meta("group")
        key = crypto.direction_key(identity, peer["x25519"], group=group, sender=identity.mac, recipient=peer["mac"])
        pv = protocol.common_version((protocol.PV_MIN, protocol.PV_MAX), (peer["pv_min"], peer["pv_max"]))
        base = protocol.base(mac=identity.mac, name=self.name(), app=__version__, pv=pv or protocol.PV_MAX)
        note = crypto.seal_note(identity, key, group=group, recipient=peer["mac"], slot=protocol.SLOT_NUMBERS[slot],
                                seq=number, payload={**base, **payload})
        self._count()
        carrier.put(peer["mac"], slot, note)

    def _ctl(self, peer, deck_number=None):
        """A ctl to that peer, saying all that is still open (§4.5)."""
        store, moves, mac = self.store, self.moves, peer["mac"]
        payload = {
            "pv_range": [protocol.PV_MIN, protocol.PV_MAX], "hello": self.hello, "hello_echo": self.hellos.get(mac),
            "floor": store.epoch_floor(), "echo": {slot: peer["seq_in"].get(slot, 0) for slot in ("ctl", "deck")},
            "otk": moves.receive_key(), "presence": {"watching": self._watching(), "idle_s": _idle_s()},
            "kind": idle.mac_kind(), "moves": moves.offered(mac), "answers": moves.answers(mac), "holdings": []}
        if self.role == "main":
            before = self.decks.get(mac)
            payload.update(accounts=moves.accounts_for(mac), recall=moves.recalls(mac), removed=peer["removed"] is not None,
                           deck_seq=deck_number if deck_number is not None else before[1] if before else 0)
        else:
            payload.update(holdings=moves.holdings(), unlinked=self.unlinked, readings=self._readings(),
                           needs=max(0, int(self.needs or 0)), review=self._review())
        return payload

    def _readings(self):
        """The newest reading of each account this Linked Mac holds, for the Main Mac's deck (§4.5): usage, credential
        and error as `_raw_account` has them, with points in time."""
        found, now = [], self.engine.clock()
        for row in self.engine.store.accounts():
            if is_frozen(row) or row["provider"] not in protocol.LINK_PROVIDERS:
                continue
            known = self.store.account(row["provider"], row["identity"])
            if known is None or not known["main_id"]:
                continue
            flags = row["flags"] or {}
            error = row["error"] and {"code": row["error_code"] or "network", "message": row["error"][:protocol.MESSAGE_MAX],
                                      "since": flags.get("error_since", now)}
            found.append({"main_id": known["main_id"], "at": flags.get("checked", row["last_good_at"]) or now,
                          "usage": deck_module.bounded(row["last_good_usage"]), "error": error or None,
                          "credential": {"state": row["credential_state"], "expires_at": row["expires_at"],
                                         "last_outcome": row["last_outcome"]}})
        return found[:protocol.READINGS_MAX]

    def _review(self):
        """Whether this Linked Mac's merge plan still waits for the owner (§7.4)."""
        merge = self.store.meta("merge")
        return isinstance(merge, dict) and merge.get("state") in ("waiting", "ready")

    def _watching(self, now=None):
        return self.role == "linked" and (self._uptime() if now is None else now) < self.watching_until

    def _watches(self, mac, now):
        """The Main Mac: whether that Linked Mac's newest fresh ctl, at most WATCH_HOLD old, says it watches (§5.4)."""
        said = self.watchers.get(mac)
        return said is not None and now - said <= protocol.WATCH_HOLD

    def _take_one(self, item):
        try:
            with self._turn:
                self._take(item)
        except (crypto.LinkCryptoError, protocol.ProtocolError) as error:
            reason = getattr(error, "reason", None) or {"payload": "shape"}.get(error.code, error.code)
            self.dropped = [*self.dropped[-(DROPPED_KEPT - 1):], reason]
            if reason != "seq":                 # a repeated note is the carrier's way, not news
                diagnostics.log("link.note_dropped", reason=reason, slot=item.slot)

    def _take(self, item):
        """A fetched note, by the steps of §4.3 and in their order. A LinkCryptoError or ProtocolError drops it."""
        header = crypto.read_header(item.note)
        if item.slot in ("join", "welcome"):
            self.pairing.receive(header, item.note)
            return
        store, identity, sender = self.store, self.identity(), header.sender
        peer = store.peer(sender)
        if identity is None or (header.group, header.recipient) != (store.meta("group"), identity.mac) or (
                peer is None or "gone" in peer["info"]) or protocol.SLOT_NAMES.get(header.slot) != item.slot:
            raise protocol.ProtocolError("not from a Mac of this link", code="sender")
        key = crypto.direction_key(identity, peer["x25519"], group=header.group, sender=sender, recipient=identity.mac)
        header, note = crypto.open_note(item.note, key=key, verify_key=peer["ed25519"])
        slot = protocol.SLOT_NAMES[header.slot]
        try:
            protocol.check(slot, note)
        except protocol.ProtocolError as error:
            if error.code == "version":
                self._version_of(peer, note)
            raise
        if slot == "deck":
            self._take_deck(peer, header.seq, note)
            return
        echo = max(note["echo"].values())
        if not self.counter.believes(echo) or (self.role == "main" and not keyring_module.believable(store, sender, note)):
            raise protocol.ProtocolError("a number beyond reason", code="beyond")
        self.counter.jump(echo)
        if note.get("unlinked") and self.role == "main":     # the last word of that Mac, fresh or not (§6.8)
            self._goodbye(peer, header.seq, note)
            return
        fresh, removed, now = note["hello_echo"] == self.hello, peer["removed"] is not None, self._uptime()
        with store.transaction():
            if not store.accept_seq(sender, "ctl", header.seq):
                raise protocol.ProtocolError("an old note", code="seq")
            fields = {"seq_echo": max(peer["seq_echo"], note["echo"]["ctl"])}
            if not removed:                     # of a removed Mac only hello, echo, unlinked and moves (§4.3 step 2)
                name, own = self._named(peer, note["name"])
                info = {**({"own_name": own} if own is not None else {}), **(self._peer_info(note) if fresh else {})}
                fields.update(app=note["app"], pv_min=note["pv_range"][0], pv_max=note["pv_range"][1],
                              **({"name": name} if name is not None else {}),
                              **({"info": {**peer["info"], **info}} if info else {}))
                if fresh:
                    store.raise_epoch_floor(note["floor"])
                    fields.update(otk=note["otk"], heard=self.engine.clock())
            store.update_peer(sender, **fields)
        self.pairing.on_note(header, note)
        if self.hellos.get(sender) != note["hello"]:
            self.hellos[sender], self.unsent = note["hello"], True      # a peer that started anew is answered at once
            self.decks.pop(sender, None)                                # ... and gets a new deck
            self._kick.set()
        if not fresh:
            return
        self.first.setdefault(sender, header.seq)
        self.greeted.add(sender)
        self.heard[sender] = now
        if self.role == "main" and note["presence"]["watching"]:
            self.watchers[sender] = now
            if now - self.sent_to.get(sender, -protocol.PRESENCE_EVERY) >= protocol.PRESENCE_EVERY:
                self.owed.add(sender)           # its presence note is answered (§5.4)
                self._kick.set()
        if self.role == "linked":
            self.deck_seq = note.get("deck_seq")
        if removed:
            self.moves.on_moves(sender, note["moves"])                  # only to be answered (§0A A10, point 2)
            return
        if self.role == "linked" and note.get("removed"):
            self._moves_call("was_removed")     # at this point it only writes that this Mac leaves (§6.9, §0A A11)
        self.moves.on_answers(sender, note["answers"])
        self.moves.on_moves(sender, note["moves"])
        if self.role == "main":
            self.said[sender] = note["holdings"]
            self.readings.update({(sender, one["main_id"]): one for one in note.get("readings", [])})
            self.moves.on_holdings(sender, note["holdings"])
        else:
            self.moves.on_accounts(note.get("accounts", []))
            self.moves.on_recall(note.get("recall", []))
        self.engine.bump()

    def _version_of(self, peer, note):
        """A note whose `pv` this build doesn't speak: its versions, app and name are stored, and nothing else of it is
        read (§4.3 step 3, §4.8). That is how a Mac knows that the other one needs an update."""
        if peer["removed"] is not None or not isinstance(note.get("pv_range"), list) or len(note["pv_range"]) != 2:
            return
        low, high = note["pv_range"]
        if not all(isinstance(one, int) and not isinstance(one, bool) and 1 <= one <= protocol.SEQ_MAX
                   for one in (low, high)) or low > high:
            return
        app = note.get("app")
        fields = {"pv_min": low, "pv_max": high}
        if isinstance(app, str) and 0 < len(app) <= protocol.TEXT_MAX:
            fields["app"] = protocol.printable(app, *protocol.CLEANED["version"])
        self.store.update_peer(peer["mac"], **fields)
        self.engine.bump()

    def _named(self, peer, said):
        """(the name to keep for that peer, the name it gives itself to keep in `info.own_name`), each None when it stays.
        On the Main Mac a Linked Mac that renamed itself is set apart from the other Macs' names (pairing.numbered; P1
        13.2, S7); on a Linked Mac the Main Mac's name is taken as it says it."""
        if self.role != "main":
            return (said if said != peer["name"] else None), None
        if said == (peer["info"].get("own_name") or peer["name"]):
            return None, (said if "own_name" not in peer["info"] else None)
        taken = [self.name(), *(other["name"] for other in self.store.peers() if other["mac"] != peer["mac"])]
        name = numbered(said, taken)
        return (name if name != peer["name"] else None), said

    def _peer_info(self, note):
        """What a fresh ctl says of its Mac for the picker (`link_peers.info`, §3.1, §8.1)."""
        presence = note["presence"]
        info = {"idle_s": presence["idle_s"], "watching": presence["watching"], "kind": note.get("kind"),
                "idle_at": self.engine.clock()}
        if self.role == "main":
            info.update(needs=note.get("needs"), review=bool(note.get("review")))
        return info

    def _take_deck(self, peer, seq, note):
        """A deck from the Main Mac (§4.3 step 7): used when its number is above that of the first fresh ctl since this
        start; kept in link_meta at most every DECK_KEEP_EVERY, so a start shows it until a fresh one comes (§3.1)."""
        if self.role != "linked" or peer["mac"] != self.store.meta("main") or peer["removed"] is not None:
            raise protocol.ProtocolError("a deck from a Mac that isn't this Mac's Main Mac", code="sender")
        if not self.store.accept_seq(peer["mac"], "deck", seq):
            raise protocol.ProtocolError("an old note", code="seq")
        if seq <= self.first.get(peer["mac"], protocol.SEQ_MAX):
            return
        self.deck, self.deck_number, self.deck_heard = note, seq, self.engine.clock()
        now = self._uptime()
        if self._deck_kept is None or now - self._deck_kept >= DECK_KEEP_EVERY:
            self._deck_kept = now
            self.store.set_meta(deck={"heard": self.deck_heard, "payload": base64.b64encode(zlib.compress(
                json.dumps(note, separators=(",", ":")).encode("utf-8"), 6)).decode("ascii")})
        self._take_shared(note)
        self.engine.bump()

    def _take_shared(self, deck):
        """The Main Mac's shared settings become this Mac's (§5.2): Engine.take_shared, once the engine has it."""
        take = getattr(self.engine, "take_shared", None)
        if take is not None and isinstance(deck.get("settings"), dict):
            try:
                take({key: value for key, value in deck["settings"].items() if key not in LOCAL_SETTINGS})
            except (DeckError, ValueError, TypeError) as exc:
                diagnostics.log_exception("link.shared_failed", exc)

    def _goodbye(self, peer, seq, note):
        """The last ctl of a Mac that left (§6.8): `info.goodbye` in the transaction that accepts it, then Moves.left."""
        mac = peer["mac"]
        with self.store.transaction():
            self.store.accept_seq(mac, "ctl", seq)
            if peer["removed"] is None:
                self.store.update_peer(mac, info={**self.store.peer(mac)["info"], "goodbye": {
                    name: note[name] for name in ("answers", "holdings")}})
        self._moves_call("left", mac, note["holdings"], note["answers"])
        self.engine.bump()

    def moves_say(self, name, otherwise, *args):
        """What Moves says when asked `name` (codex_held, silent) for the deck; `otherwise` where the moves can't say,
        as with the rig's stand-ins for them, which make no rows."""
        try:
            return getattr(self.moves, name)(*args)
        except (AttributeError, NotImplementedError):
            return otherwise

    def _moves_call(self, name, *args):
        """A step of Moves that the moves engineer may not have built yet: logged and left out until then."""
        step = getattr(self.moves, name, None)
        try:
            if step is None:
                raise NotImplementedError(name)
            return step(*args)
        except NotImplementedError:
            diagnostics.log("link.moves_missing", lvl="error", step=name)
            return None

    def _uptime(self):
        return self.engine.real_uptime()

    # ---- what the rest of the app asks ----
    def deck_refs(self):
        """Every `link.ref` and `claude_ref` of the deck (protocol.account_ref): the accounts whose limit resets are the
        Main Mac's to use (resets.py, §7.1). Standalone, and before the first deck: none."""
        if self.role != "linked" or not isinstance(self.deck, dict):
            return set()
        refs = set()
        for account in self.deck.get("accounts") or ():
            refs.update(ref for ref in ((account.get("link") or {}).get("ref"), account.get("claude_ref")) if ref)
        return refs

    def deliver(self, provider, record, *, discard):
        """A sign-in just made on a Linked Mac (Add, Sign In Again): cli_accounts.py, accounts.py and switch_codex.py
        call this when `role` is "linked", and Moves.deliver decides (§6.5). It goes to the Main Mac, {"move": <id>}, or
        it replaces this Mac's own copy of an account held here, {"kept": True}. `discard` is the caller's clean-up of
        the sign-in folder; it is called once the sign-in is stored."""
        return self.moves.deliver(provider, record, discard=discard)

    def frozen_live(self, live):
        """The mirror found a login in Claude Code whose account is frozen here (§6.1 rule 3). An old login this Mac
        gave away or put away is replaced (Moves.ghost); any other was made by hand (§7.4). Standalone: nothing, and the
        login is left alone as in 2.3."""
        if self.role == "standalone":
            return
        if not self.moves.ghost(live):
            self.moves.adopt("claude_cli", live)

    def watched(self, visible):
        """The page polled /api/state (`visible`: with visible=1) or the menu opened (§5.4): a Linked Mac whose keyboard
        or mouse was used within WATCH_INPUT watches for WATCH_HOLD, and says so at once when it starts. Standalone and
        the Main Mac: nothing."""
        if self.role != "linked" or not visible:
            return
        idle_s = idle.seconds_since_input()
        if idle_s is not None and idle_s > protocol.WATCH_INPUT:
            return
        now = self._uptime()
        starting = now >= self.watching_until
        self.watching_until = now + protocol.WATCH_HOLD
        if starting:
            self.send_soon()

    def pending(self):
        """True while a move of this Mac is in `freezing` or `taking`: /_health's `pending`, which install.sh waits on
        before it counts accounts (§3.7). Standalone: False."""
        return any(move["state"] in ("freezing", "taking") for move in self.store.moves(open_only=True))

    def in_use(self):
        """True when this Mac is the Mac in use (§7.3). Which alerts it shows as notifications follows from that, and
        `notifier_alerts` says so; Notifier.poll itself knows nothing of other Macs. Standalone: True."""
        return True

    def notifier_alerts(self, alerts):
        """The alerts this Mac may show as notifications (§7.3), given to the notifier in place of the state's: each
        alert is shown on one Mac, the one in use when it was raised. One of the Main Mac's shown on a Linked Mac has
        the id lk_al_<n>, which stands in no state. Standalone: `alerts`, as they are."""
        return alerts

    def reachable(self, within=protocol.REACHABLE_WITHIN):
        """True when the Main Mac was heard within `within` seconds (a Linked Mac's automatic returns, §6.4; the
        99 % rule, §6.6). Standalone: False: there is no Main Mac to reach."""
        main = self.store.peer(self.store.meta("main") or "") if self.role == "linked" else None
        return main is not None and main["heard"] is not None and self.engine.clock() - main["heard"] <= within

    def swap_needed(self, provider, leave):
        """A Linked Mac's auto-switch says that its borrowed account of `provider` has to be left and nothing here can
        take over (§6.6, §7.1). `leave` says why: cli_policy's "login", "out" or "threshold". Sends link-borrow with
        swap_for, at most once a minute while the need lasts. Only a Linked Mac calls it."""
        raise NotImplementedError("LinkService.swap_needed: P4")


def _close(carrier):
    try:
        carrier.close()
    except Exception as exc:                    # a carrier that can't close is let go all the same
        diagnostics.log_exception("link.carrier_close_failed", exc)


def _idle_s():
    seconds = idle.seconds_since_input()
    return None if seconds is None else round(seconds, 1)


def _waits(mark):
    """Whether the mark of an account another Mac brought (`flags.brought`) says that it waits for the owner: nobody
    accepted it yet (§3.1, §0A A21 point 1)."""
    return isinstance(mark, dict) and not mark.get("accepted")
