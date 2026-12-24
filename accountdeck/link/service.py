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
import collections
import copy
import json
import os
import secrets
import socket
import subprocess
import threading
import time
import zlib
from pathlib import Path

from .. import __version__, cli_policy, core, diagnostics
from ..config import LOCAL_SETTINGS, SafetyViolation, safe_mode
from ..core import DeckError, is_frozen
from ..platform import idle, keychain
from ..platform.keychain import KeychainError
from . import crypto, deck as deck_module, keyring as keyring_module, merge as merge_module, protocol, words
from .carrier import CarrierError, FolderCarrier
from .keyring import Keyring, NewerItem, NoteCounter, came_along
from .moves import Moves
from .pairing import Pairing, clean_name, numbered, same_name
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
DELIVER_NOTICE = 10.0                   # a delivery open this long is shown (§8.1 `deliver`)
SWAP_NOTICE = 600.0                     # a swap that is done is said this long (§8.1 `swap`)
PART_RELOG = 60                         # a part of `tick` that fails at every tick is logged again this often
DROPPED_KEPT = 100
DECK_KEEP_EVERY = 60.0              # a Linked Mac stores the deck it shows at most this often (link_meta `deck`, §3.1)
# Requests from afar (§5.3). An entry of `link.requests` stays LATE_FOR after REQUEST_TTL, saying it wasn't confirmed.
# The Main Mac runs `refresh` and `verify` for one Mac and account at most every READ_GAP: no deck could bring an
# answer sooner (§0A A18, A23 point 4). A result goes into a ctl only while it stays well under a note's size, by
# itself (RESULT_BYTES) and with the others (RESULTS_BYTES; the rest go with the next ctl), counted compressed and
# not; `history` from afar sends at most HISTORY_FROM_AFAR readings.
LATE_FOR = 30.0
READ_GAP = protocol.DECK_GAP
RESULT_BYTES, RESULTS_BYTES = protocol.NOTE_MAX // 4, protocol.NOTE_MAX // 2
HISTORY_FROM_AFAR = 300
REMOVAL_WAIT = 600.0                # a removal from afar not done by then failed, and its job's report says so
# A request from afar that failed with one of these changed nothing, and leaves no line in the history (§4.9); and the
# ones that never leave one: the queries but `cli-undo`, `refresh` and `verify` (§5.3).
NOTHING_DONE = ("invalid", "not_found", "unsupported", "confirm_required", "needs_reconfirm", "stale_plan", "busy",
                "read_only", "safety")
UNTOLD = ("switch-plan", "reset-plan", "remove-plan", "history", "refresh", "verify")
# One Linked Mac's requests write at most AFAR_LINES lines in AFAR_HOUR; the next says it asked for more, and the rest
# of that hour isn't listed, so that one Mac can't push the other lines out of the history (§0A A34 point 2).
AFAR_LINES, AFAR_HOUR = 60, 3600.0
# At most ASKED_MAX requests of one Linked Mac wait to run; more are answered `busy` (§0A A34 point 4).
ASKED_MAX = 64
# `_given_to` keeps at most GIVES_KEPT answers, then starts again: `dead` asks at every deck (§0A A35 point 6).
GIVES_KEPT = 4096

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
            "requests": [], "setup": {"state": "off", "carrier": None, "carrier_text": None, "address": None,
                                      "put_away": None},
            "invite": None, "join": join, "merge": None, "lend": None, "notice": [], "return_minutes": return_minutes,
            "auto_borrow": auto_borrow, "accept_new": accept_new, "slowed_until": None}


def computer_name():
    """This Mac's display name (§4.1): its computer name, else its host name, else "Mac": the other Macs show it, and
    "This Mac" there is no Mac's name, which would get a number (§0A A38 point 6). "Test Mac" in safe mode, where no
    command runs."""
    if safe_mode():
        return words.TEST_MAC
    try:
        done = subprocess.run(["/usr/sbin/scutil", "--get", "ComputerName"], capture_output=True, text=True,
                              timeout=2, check=False)
        name = done.stdout.strip() if done.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        name = ""
    return name or socket.gethostname().split(".")[0] or "Mac"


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
        # are owed an answer to a presence note (`owed`), and when each one's deck was last looked at (`looked`). Since
        # this Mac listens anew (`listening`): the number of the first ctl to each (`listened`), whether the carrier's
        # first answer is still to come (`backlog`), and when a fresh ctl came from each that says it is there now
        # (`present`, for `there`).
        self.hellos, self.greeted, self.heard, self.ctls, self.first = {}, set(), {}, {}, {}
        self.sent_to, self.watchers, self.owed, self.looked = {}, {}, set(), {}
        self.listened, self.present, self.backlog, self._from_backlog = {}, {}, False, False
        self.started_at = self.listening = self._uptime()       # since when this Mac reached its carrier (§5.4)
        self.failures, self.failing, self.retry_at, self.last_error, self._logged = 0, None, 0.0, None, None
        self.answered, self.locked_sends, self.fetched = False, 0, 0
        # The Main Mac, of each Linked Mac: the deck it was sent last (what it said, its number, when), and its newest
        # fresh holdings and readings. A Linked Mac: the deck it shows, its number, the number of the newest one the Main
        # Mac says it sent, and when it came (this Mac's clock).
        self.decks, self.said, self.readings = {}, {}, {}
        self.answered_removed = {}          # how often each removed Mac was answered at once (`answer_removed`)
        self.deck = self.deck_number = self.deck_seq = self.deck_heard = None
        self._deck_kept = None
        self.unlinked = False               # from U5 on every ctl says so (§6.8)
        self.watching_until = self.watch_since = 0.0        # a Linked Mac watches until then, since then (§5.4)
        self.asked_at = None                    # ... and asked then whether its deck is the current one (§6.11)
        self.needs = 0                      # this Mac's own count of what needs the owner, as its last state had it
        self.dropped = []                   # why notes were dropped, the newest DROPPED_KEPT
        self.budget_day, self.budget_used, self.slowed_until = None, 0, None      # §4.13
        # Requests from afar (§5.3). A Linked Mac: its open ones by id, {"action", "body", "text", "at" (uptime), "since"
        # (clock), "result", "done" (an Event), "waits" (a caller waits for it)}. The Main Mac: the ids it took, by (Mac,
        # id), for REQUEST_MEMORY; what waits to run, in order, on `ad2-link-act`; each Linked Mac's results, {id:
        # (result, sizes)}, until its ctl no longer lists their ids; the lends handed to the moves, {(Mac, id): (move,
        # history line)}; when each Mac last had an account read (READ_GAP).
        self.requests = {}
        self.served, self.asked, self.results, self.lending, self.reads = {}, collections.deque(), {}, {}, {}
        self.removing = {}                  # the Main Mac: removals from afar until they are done, by account id
        self._afar_lines = {}               # the Main Mac: (start, count) of each Linked Mac's lines in its hour
        self._gives = {}                    # the Main Mac: (mac, provider, identity, epoch) -> a give to it on record
        self._act, self._act_wake = None, threading.Event()
        self._asked_shown = []              # `link.requests` as the last tick saw it: (ref, late) of each
        self._parts_failing = {}            # `tick`: each part that failed, and at how many ticks in a row
        self._connection_shown = None       # `tick`: the connection as the last tick saw it (`_show_connection`)
        # §7.3: which Mac shows each alert as a notification. §6.6, a Linked Mac's swaps: a cli_auto.SwapNeed for each
        # app, (when, what the Main Mac said or None for no answer) of the last swap that came to nothing, and the args
        # of the notice `keeping`.
        from .. import notify
        self.router = notify.Router(engine.clock())
        self.swapping, self.swap_refused, self.keeping = {}, {}, {}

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
            self.copied = True
            self._still_a_copy()                # a start that finds Use Them Here decided has finished it there
            return
        if standing.data == "restored":        # whatever its `status` says: a folder put back is put right first
            self.told = self._moves_step("restore", standing)
            self._keep_restored(self.told)
        elif standing.data == "ahead":         # the item, then the barrier: no note before both (§0A A27 point 2)
            self.raise_ledger()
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

    def _keep_restored(self, told):
        """§6.11 step 7: what a restore put away (`away`), and the accounts it left asking for a new sign-in (`signin`),
        are said by the notice `restored` until the owner puts it away, also after a restart (the engine's
        `link_restored`): every label of its answer, however many, and also when nothing was put away (§0A A31 point
        2). Moves.restore writes the history line and raises the alert itself; a restore that names no account leaves
        an earlier notice as it is."""
        told = told if isinstance(told, dict) else {}
        away, signin = ([label for label in told.get(name) or () if isinstance(label, str) and label]
                        for name in ("away", "signin"))
        if away or signin:
            other = told.get("other")
            self.engine.prefs.set_internal("link_restored", {
                "labels": away, "signin": signin, "other": other if isinstance(other, str) and other else None,
                "at": self.engine.clock()})

    def _restored(self, role, name, now):
        """The notice `restored` (§8.1) while the owner hasn't put it away, or None. `mac` is this Mac by its name now;
        `labels` what was put away, `signin` what asks for a new sign-in: one of them may be empty (§0A A31 point 2)."""
        kept = self.engine.prefs.get("link_restored")
        kept = kept if isinstance(kept, dict) else {}
        away, signin = (list(kept.get(key) or ()) for key in ("labels", "signin"))
        if not (away or signin):
            return None
        return words.notice("restored", role=role, me=name, now=now, mac=name, labels=away, signin=signin,
                            other=kept.get("other"))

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
            if self._act is not None:
                threads, self._act = [*threads, self._act], None
        if carrier is not None:
            _close(carrier)
        self._wake.set()
        self._kick.set()
        self._act_wake.set()
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(STOP_WAIT)
                if thread.is_alive():
                    diagnostics.log("link.stop_slow", lvl="warning", thread=thread.name)

    def tick(self, now, machine):
        """Once per engine tick: the moves' idle counting and automatic returns (Moves.tick), the merge's next step
        (merge.step), a changed deck. `machine` is the tick's ProcessSet (sessions decide "in use", §6.10). A Mac
        without a link has nothing to do, unless a copy is waiting for its owner or a login waits to go back into its
        app after a link's end (§6.11, F3, C5). Nothing before `recover` is through, nor while an item is newer. Each
        part runs whatever the one before it raised (`_part`)."""
        if not self.ready or self.newer:
            return
        loud = []
        if self.copied or self.role != "standalone" or self.store.all_meta().get("resume"):
            self._part(loud, "moves", self.moves.tick, now, machine)
            if self.role == "linked":
                self._part(loud, "merge", merge_module.step, self, now, machine)
        if self.role != "standalone":
            self._part(loud, "silence", self._tell_silence, now)
        if self.role == "linked":
            self._part(loud, "swaps", self._tell_swaps, now)
        self._part(loud, "requests", self._show_requests)
        self._part(loud, "connection", self._show_connection, now)
        if loud:                        # in safe mode and the demo an AssertionError stays loud, as in Engine._phase
            raise loud[0]

    def _part(self, loud, name, step, *args):
        """One part of `tick`. What it raises is logged with its type, when it first fails and every PART_RELOG ticks
        after, and the next part runs all the same, as Engine._phase does for the engine's own parts. An AssertionError
        goes in `loud` in safe mode and the demo, for the end of the tick."""
        try:
            step(*args)
        except Exception as exc:        # noqa: BLE001 - one part's fault must not stop the others
            count = self._parts_failing[name] = self._parts_failing.get(name, 0) + 1
            if count == 1 or count % PART_RELOG == 0:
                diagnostics.log_exception("link.tick_failed", exc, part=name, count=count)
            if isinstance(exc, AssertionError) and (safe_mode() or getattr(self.engine, "mode", None) == "demo"):
                loud.append(exc)
        else:
            if self._parts_failing.pop(name, None) is not None:
                diagnostics.log("link.tick_recovered", part=name)

    def _show_requests(self):
        """A request turned late or went: the state says so (`link.requests`)."""
        if self.requests or self._asked_shown:
            shown = [(one["ref"], one["late"]) for one in self._asked_of_main()]
            if shown != self._asked_shown:
                self._asked_shown = shown
                self.engine.bump()

    def _show_connection(self, now):
        """The connection turned `offline`, or back, by time alone (§5.4: nothing fresh for OFFLINE_HOT while watched,
        else OFFLINE_AFTER), or another Mac's `there()` did: the state says so at this tick, not only at the engine's
        next heartbeat (its snapshot is kept until something bumps it)."""
        role = self._shown()
        shown = None if role == "standalone" or self.store.meta("mac") is None else (
            self._connection(role, now)[0],
            tuple(self.there(peer["mac"]) for peer in self.store.peers()) if role == "main" else ())
        if shown != self._connection_shown:
            self._connection_shown = shown
            self.engine.bump()

    def woke(self):
        """The Mac woke from sleep. The old connection may be dead and could need 35 s to notice, so the carrier is
        closed and the link thread opens a new one and asks at once (§4.10). Since the wake this Mac counts as listening
        anew (`there`, §5.4). Standalone: nothing."""
        self._listen_anew()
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
        view on a Linked Mac (§5.2); only which Mac it is about and the ids of accounts held here differ then, and
        `main_view` sees to both. An id in the block is one of this Mac's own state."""
        prefs, role = self.engine.prefs, self._shown()
        mac, left, views = self.store.meta("mac"), self.store.meta("left"), self.pairing.view(now)
        # This Mac's ref, null until its own first link action: never the one a copy came with, nor one of a link
        # that has ended, but while a join runs and until the notice of a removal goes (§8.1).
        mine = role != "standalone" or views["join"] is not None or isinstance(left, dict) and left.get("why") == "removed"
        ref = protocol.short_ref("mac", mac) if mac and mine and not self.copied else None
        block = standalone_state(self.name(), kind=idle.mac_kind(), ref=ref, join=views["join"],
                                 return_minutes=prefs.get("link_return_minutes"),
                                 auto_borrow=prefs.get("link_auto_borrow"), accept_new=prefs.get("link_accept_new"))
        if role == "standalone" or ref is None:
            self._alone(block, now)
            return block
        carrier = self.store.meta("carrier") or {}
        kind = carrier.get("kind") if carrier.get("kind") in CARRIER_KINDS else "relay"
        state, heard_at = self._connection(role, now)
        block.update(role=role, poll_ms=protocol.POLL_MS_LINKED if role == "linked" else protocol.POLL_MS,
                     view={"ref": ref, "name": self.name(), "this": True, "role": role},
                     invite=views["invite"] if role == "main" else None,
                     slowed_until=self.slowed_until if self._slowed() else None,
                     setup={"state": "unlinking" if role == "linked" and self.store.meta("status") == "unlinking"
                            else role, "carrier": kind, "carrier_text": words.CARRIER[kind],
                            "address": str(carrier.get("url") or carrier.get("path") or words.CARRIER[kind]),
                            "put_away": self._put_away() if role == "linked" else None})
        if role == "main":
            self._main_block(block, now, kind, state, heard_at)
        else:
            self._linked_block(block, now, kind, state, heard_at)
        block["moves"] = self._move_rows(block, now)
        block["notice"] = _one_each(self._notices(block, role, now))
        return block

    def _put_away_for(self, mac, refs):
        """[(away, refs)] of Mac `mac`'s standing claims `refs`, each group only when it has one: first those for which
        this Mac put a sign-in of its own away, then those for which it put nothing away (§0A A38 points 1 and 4). The
        moves say which (`back_from`, the `link-retired` records put away on that Mac's word); where they can't, every
        claim put one away, as before A38."""
        back = self.moves_say("back_from", None, mac) if refs else None
        put = None if back is None else {protocol.account_ref(*who) for who, _move, _record in back}
        groups = ((True, [ref for ref in refs if put is None or ref in put]),
                  (False, [ref for ref in refs if put is not None and ref not in put]))
        return [(away, group) for away, group in groups if group]

    def _put_away(self):
        """How many sign-ins put away when this Mac was linked come back at Unlink (U4, §6.8; `link.setup.put_away`), as
        Moves.coming_back() counts them; None until it does."""
        count = self.moves_say("coming_back", None)
        return count if type(count) is int and count >= 0 else None

    def _shown(self):
        """The role the state shows: while the start waits for the keychain, the one the database names."""
        if self.ready or self.copied:
            return self.role
        role = self.store.role()
        return role if role in protocol.PEER_ROLES else "standalone"

    def _alone(self, block, now):
        """A Mac that isn't linked: one copied from another Mac until its owner decides, one its Main Mac removed until
        the notice goes, or one on its own (§8.1)."""
        meta, name = self.store.all_meta(), self.name()
        left = meta.get("left") if isinstance(meta.get("left"), dict) else {}
        if self.copied:
            copied = meta.get("copied") if isinstance(meta.get("copied"), dict) else {}
            live = copied.get("live") if isinstance(copied.get("live"), dict) else {}
            signed_in = [app for app in protocol.LINK_PROVIDERS if not isinstance(live.get(app), dict)
                         or live[app].get("state") == "stays"]
            other = copied.get("mac") if isinstance(copied.get("mac"), str) else None
            block["connection"] = _connection_block("copied", words.connection(
                "copied", role="standalone", copied_from=other), None, None)
            block["notice"] = [words.notice("copied", role="standalone", me=name, now=now, mac=other,
                                            signed_in=signed_in)]
        elif left.get("why") == "removed":
            main = left.get("main") if isinstance(left.get("main"), str) and left.get("main") else words.THE_MAIN
            block["connection"] = _connection_block("removed", words.connection("removed", role="standalone", main=main),
                                                    None, None)
            block["notice"] = [words.notice("removed", role="standalone", me=name, now=now, main=main)]
        if not self.copied and (restored := self._restored("standalone", name, now)) is not None:
            block["notice"] = [*block["notice"], restored]      # after the end of a link too (§8.1)

    def _connection(self, role, now):
        """(connection.state, heard_at) of a linked Mac, the first that fits (§8.1)."""
        up, peers = self._uptime(), self.store.peers()
        if role == "main":
            heard_at = max((peer["heard"] for peer in peers if peer["heard"] is not None), default=None)
        else:
            main = self.store.peer(self.store.meta("main") or "")
            heard_at = main["heard"] if main is not None else None
        if self.keys_missing or self.locked is not None or self.newer:
            return "keys_missing", heard_at
        if self.last_error in ("auth", "gone"):
            return "relay_lost", heard_at
        failed = self.failing is not None and up - self.failing >= protocol.OFFLINE_HOT
        if role == "main":
            if not self.answered:
                return ("connecting" if up - self.started_at <= protocol.OFFLINE_HOT else "offline"), heard_at
            if failed:
                return "offline", heard_at
        else:
            mac = self.store.meta("main")
            peer = self.store.peer(mac or "")
            if peer is not None and protocol.common_version((protocol.PV_MIN, protocol.PV_MAX),
                                                            (peer["pv_min"], peer["pv_max"])) is None:
                return "update_needed", heard_at
            if mac not in self.greeted:
                return ("connecting" if up - self.started_at <= protocol.OFFLINE_HOT and not failed
                        else "offline"), heard_at
            heard = self.heard.get(mac)
            hot = self._watching(up) and up - self.watch_since >= protocol.OFFLINE_HOT
            if failed or heard is None or up - heard > (protocol.OFFLINE_HOT if hot else protocol.OFFLINE_AFTER):
                return "offline", heard_at
        return ("slowed" if self._slowed() else "ok"), heard_at

    def _main_block(self, block, now, kind, state, heard_at):
        peers, me = self.store.peers(), self.store.meta("mac")
        block["connection"] = _connection_block(state, words.connection(
            state, role="main", carrier=kind, macs=[peer["name"] for peer in peers], waiting=self.locked is not None),
            heard_at, kind)
        in_use = self.mac_in_use()
        block["macs"] = [_mac_entry(me, self.name(), "main", this=True, kind=idle.mac_kind(), version=__version__,
                                    state="ok", heard_at=None, now=now, in_use=in_use == me)]
        for peer in peers:
            mac, info = peer["mac"], peer["info"]
            gap = protocol.common_version((protocol.PV_MIN, protocol.PV_MAX), (peer["pv_min"], peer["pv_max"])) is None
            unusable = sorted(app for app in (info.get("unusable") or {}) if app in protocol.LINK_PROVIDERS)
            holds = []
            for one in self.said.get(mac, ()):     # what it has from here, as this Mac's link rows have it
                known = self.store.account(one["provider"], one["identity"])
                row = self.engine.store.find(one["provider"], one["identity"]) if known is not None else None
                if row is not None and known["holder"] == mac:
                    holds.append({"account": row["id"], "provider": one["provider"],
                                  "in_use": (one.get("idle_s") or 0) < 1, "kept": bool(one.get("keep"))})
            block["macs"].append(_mac_entry(
                mac, peer["name"], "linked", this=False, kind=info.get("kind") if info.get("kind") in protocol.MAC_KINDS
                else None, version=peer["app"], state="update_needed" if gap else "offline" if self.there(mac) is False
                else "ok", heard_at=peer["heard"], now=now, in_use=in_use == mac,
                needs=info.get("needs") if isinstance(info.get("needs"), int) and info.get("needs") >= 0 else None,
                holds=holds, unusable=unusable, review=bool(info.get("review")),
                actions=["remove", *(["lend_again"] if unusable else [])]))

    def _linked_block(self, block, now, kind, state, heard_at):
        deck, main = self.deck if isinstance(self.deck, dict) else None, self.store.meta("main")
        peer = self.store.peer(main or "")
        name = peer["name"] if peer is not None else words.THE_MAIN
        block["connection"] = _connection_block(state, words.connection(
            state, role="linked", carrier=kind, main=name, heard=None if heard_at is None else max(0.0, now - heard_at),
            waiting=self.locked is not None, carrier_failed=self.failing is not None), heard_at, kind)
        said = (deck or {}).get("main") or {}
        main_kind = said.get("kind") if said.get("kind") in protocol.MAC_KINDS else (
            (peer or {}).get("info", {}).get("kind") if (peer or {}).get("info", {}).get("kind") in protocol.MAC_KINDS
            else None)
        labels = {one["id"]: one["label"] for one in (deck or {}).get("accounts") or ()}
        providers = (deck or {}).get("providers") or {}
        block["main"] = {"name": name, "ref": protocol.short_ref("mac", main), "kind": main_kind, "providers": {
            app: {"active_label": labels.get((providers.get(app) or {}).get("active")),
                  "switching": bool((providers.get(app) or {}).get("switching"))} for app in protocol.LINK_PROVIDERS}}
        block["deck"] = None if deck is None or self.deck_heard is None else {
            "at": self.deck_heard, "age_text": words.deck_age(max(0.0, now - self.deck_heard))}
        block["remote_actions"] = state in ("ok", "slowed") and self.fresh(main)
        block["requests"] = self._asked_of_main()
        if deck is not None:
            block["accept_new"] = bool(deck.get("accept_new"))
        block["macs"] = self._linked_macs(deck, main, name, main_kind, peer, state, now)
        block["merge"] = self._merge(deck, main)
        block["lend"] = None if deck is None else self._lend(deck, name, block["remote_actions"],
                                                             self._must_update(state))

    def _merge(self, deck, main):
        """`link.merge` (§7.4, §8.1): how far the merge plan is (link_meta `merge`), its rows as merge.rows works them out
        against the newest deck, and how many accounts that deck has. `waiting` until the first fresh deck, then
        `ready` (K1). None when no plan is open."""
        plan = self.store.meta("merge")
        if not isinstance(plan, dict) or plan.get("state") not in ("waiting", "ready", "running", "done"):
            return None
        state = "ready" if plan["state"] == "waiting" and deck is not None and self.fresh(main) else plan["state"]
        rows = []
        if deck is not None and state != "waiting":
            try:
                rows = merge_module.rows(self, deck)
            except NotImplementedError:             # P3's, still to come: the plan shows no row until then
                rows = []
        counts = None if deck is None else {app: sum(one.get("provider") == app for one in deck.get("accounts") or ())
                                            for app in protocol.LINK_PROVIDERS}
        return {"state": "waiting" if counts is None else state, "rows": rows, "deck": counts}

    def _linked_macs(self, deck, main, name, main_kind, peer, state, now):
        """The Macs as a Linked Mac lists them (§8.1): from the deck, this Mac's own entry from itself."""
        me, said = self.store.meta("mac"), {one["mac"]: one for one in (deck or {}).get("macs") or ()}
        in_use = (deck or {}).get("in_use")
        order = [mac for mac in said if mac != main] if deck is not None else []
        if me not in order:
            order.append(me)
        mine, ids = self._held_here(), deck_module.state_ids(self.engine, deck) if deck is not None else {}
        entries = [_mac_entry(main, name, "main", this=False, kind=main_kind, version=(peer or {}).get("app") or (
            said.get(main) or {}).get("app"), state="update_needed" if state == "update_needed" else "offline" if (
            state == "offline") else "ok", heard_at=(peer or {}).get("heard"), now=now, in_use=in_use == main)]
        for mac in order:
            if mac == me:
                entries.append(_mac_entry(me, self.name(), "linked", this=True, kind=idle.mac_kind(),
                                          version=__version__, state="ok", heard_at=None, now=now, in_use=in_use == me,
                                          holds=[{"account": key, "provider": row["provider"], "in_use": active,
                                                  "kept": kept} for key, (row, active, kept) in mine.items()],
                                          review=self._review()))
                continue
            one = said[mac]
            entries.append(_mac_entry(
                mac, one["name"], "linked", this=False, kind=one.get("kind"), version=one.get("app"),
                state="offline" if one.get("there") is False else "ok", heard_at=one.get("heard"), now=now,
                in_use=in_use == mac, holds=[dict(held) for held in one.get("holds") or ()
                                             if ids.get(held.get("account")) == held.get("account")]))
        return entries

    def _held_here(self):
        """{row id: (row, in use here, kept)} of the accounts this Linked Mac has from the Main Mac (§8.1 `holds`)."""
        me, found, active = self.store.meta("mac"), {}, self.engine.active_identity
        for link in self.store.accounts():
            if link["holder"] != me or link["status"] not in ("held", "kept"):
                continue
            row = self.engine.store.find(link["provider"], link["identity"])
            if row is not None and not is_frozen(row):
                found[row["id"]] = (row, active.get(row["provider"]) == row["identity"], bool(link["keep"]))
        return found

    def _lend(self, deck, main, reachable, update=None):
        """`link.lend` (§7.2): the deck's pick for this Mac, unless something on this side stands in the way."""
        lend, offers = {}, deck.get("lend") or {}
        known = {one["id"]: one["provider"] for one in deck.get("accounts") or ()}
        ids = deck_module.state_ids(self.engine, deck)      # an id in the block is one of this state (§5.2)
        for app in protocol.LINK_PROVIDERS:
            offer = offers.get(app) or {}
            stop = self._stop(app, reachable, update)
            pick = ids.get(offer.get("pick")) if known.get(offer.get("pick")) == app else None
            if stop is not None:
                lend[app] = {"pick": None, "why": words.lend_block(stop, app, main, mac=update)}
            elif pick is not None:
                lend[app] = {"pick": pick, "why": None}
            else:                               # its pick isn't here yet: a change is under way
                lend[app] = {"pick": None, "why": offer.get("why") or cli_policy.LEND_WHY["busy"].format(main=main)}
        return lend

    def _stop(self, app, reachable, update=None):
        """Why this Linked Mac gets nothing of `app` now, whatever the account (§7.2), or None: a key of
        words.lend_block. `update`: the Mac to update while the two can't talk (_must_update)."""
        main = self.store.peer(self.store.meta("main") or "")
        if self._review():
            return "review"
        if update is not None:
            return "update"
        if not reachable:
            return "unreachable"
        return "unusable" if main is not None and app in self._marked_here() else None

    def _must_update(self, state):
        """On a Linked Mac whose connection is `update_needed`: the name of the Mac with the older AccountDeck (§4.8),
        else None."""
        peer = self.store.peer(self.store.meta("main") or "") if state == "update_needed" else None
        if peer is None:
            return None
        return peer["name"] if _older(peer["app"], __version__) else self.name()

    def _move_rows(self, block, now):
        """`link.moves`: this Mac's open moves, each between two Macs of `link.macs` (§8.1)."""
        me, rows = self.store.meta("mac"), []
        refs = {mac["ref"]: mac for mac in block["macs"]}
        names = {protocol.short_ref("mac", mac): name for mac, name in self._names().items()}
        for move in self.store.moves(open_only=True):
            if not _between_macs(move):
                continue
            giver, receiver = protocol.short_ref("mac", move["giver"]), protocol.short_ref("mac", move["receiver"])
            if giver not in refs or receiver not in refs:
                continue
            since = move["updated"] or move["created"] or now
            unknown, to = now - since >= protocol.UNKNOWN_AFTER, names.get(receiver) or refs[receiver]["name"]
            key, label = self.account_of(move["provider"], move["identity"], move["main_id"])
            rows.append({"ref": protocol.short_ref("mv", move["id"]), "kind": move["kind"], "account": key,
                         "label": label, "provider": move["provider"], "from": giver, "to": receiver,
                         "state": "unknown" if unknown else "moving", "since": since,
                         "text": words.waiting_for(to) if unknown else words.moving(
                             to, back=refs[receiver]["role"] == "main"),
                         "actions": ["forget"] if unknown and move["giver"] == me and (
                             now - since >= protocol.FORGET_AFTER) else []})
        return rows

    def _unusable(self, role, now, app, giver, taker):
        """The notice `unusable` (§7.2): sign-ins of `app` from the Mac `giver` didn't work on the Mac `taker`, each a
        (ref, name). Its label is the account of the newest move between the two that ended so."""
        me, label = self.store.meta("mac"), words.AN_ACCOUNT
        for move in reversed(self.store.moves(peer=taker[0] if giver[0] == me else giver[0])):
            if (move["giver"], move["receiver"], move["provider"], move["reason"]) == (giver[0], taker[0], app,
                                                                                       "unusable"):
                label = self.account_of(app, move["identity"], move["main_id"])[1]
                break
        return words.notice("unusable", role=role, me=self.name(), now=now, provider=app,
                            **{"from": giver[1], "to": taker[1], "label": label})

    def _marked_here(self):
        """A Linked Mac: the apps whose sign-ins from its Main Mac didn't work here. The mark is the Main Mac's; its deck
        says it (`macs[].unusable`, §7.2)."""
        me, deck = self.store.meta("mac"), self.deck if isinstance(self.deck, dict) else {}
        entry = next((one for one in deck.get("macs") or () if isinstance(one, dict) and one.get("mac") == me), {})
        return {app for app in entry.get("unusable") or () if app in protocol.LINK_PROVIDERS}

    def _swap(self, now):
        """(when, the take of the new account, the return of the old one) of a Linked Mac's newest swap that auto-switch
        asked for (`info.swap`; one that the owner chose is told as `moved_here`), for SWAP_NOTICE from when the old
        account is back on the Main Mac (§6.6 S5). Else None."""
        peer = self.store.peer(self.store.meta("main") or "") or {"info": {}}
        take = self.store.move(peer["info"].get("swap") or "")
        back = None if take is None else next((one for one in reversed(self.store.moves()) if (
            one["kind"], one["side"], one["state"], one["main_id"]) == ("return", "giver", "took", take["swap_for"])
            and one["created"] >= take["created"]), None)
        if back is None or back["closed"] is None or not 0 <= now - back["closed"] <= SWAP_NOTICE:
            return None
        return back["closed"], take, back

    def _tell_swaps(self, now):
        """The alert `swapped` once for each swap whose old account is back (§8.3)."""
        there, swap = self.store.meta("main") or "", self._swap(now)
        if swap is None or swap[0] <= ((self.store.peer(there) or {"info": {}})["info"].get("swap_told") or 0):
            return
        when, take, back = swap
        self.store.note_peer(there, swap_told=when)
        key, new = self.account_of(take["provider"], take["identity"], take["main_id"])
        self.alert("swapped", account=key, provider=take["provider"], main=self.main_name() or words.THE_MAIN,
                   old=self.account_of(back["provider"], back["identity"], back["main_id"])[1], new=new)

    def account_of(self, provider, identity, main_id=None):
        """(the id of an account in this Mac's own state, or None; its label there)."""
        row = self.engine.store.find(provider, identity)
        deck = {one["id"]: one for one in (self.deck or {}).get("accounts") or ()} if self.role == "linked" else {}
        if self.role == "linked":
            ref = protocol.account_ref(provider, identity)
            theirs = next((one for one in deck.values() if (one.get("link") or {}).get("ref") == ref), None)
            if row is not None and not is_frozen(row):
                return row["id"], (theirs or row)["label"]
            if theirs is not None:
                return theirs["id"], theirs["label"]
            return None, row["label"] if row is not None else words.AN_ACCOUNT
        return (row["id"], row["label"]) if row is not None else (None, words.AN_ACCOUNT)

    def _names(self):
        """{mac id: name} of this Mac and its peers, removed ones too."""
        names = {peer["mac"]: peer["name"] for peer in self.store.peers(removed=True)}
        mac = self.store.meta("mac")
        if mac:
            names[mac] = self.name()
        return names

    def _notices(self, block, role, now):
        """`link.notice` (§8.1), most serious first."""
        name, found = self.name(), []
        main = (block.get("main") or {}).get("name") or name
        state = block["connection"]["state"]
        if state == "keys_missing":
            found.append(words.notice("keys_missing", role=role, me=name, now=now, mac=name,
                                      waiting=self.locked is not None))
        if state == "relay_lost":
            found.append(words.notice("relay_lost", role=role, me=name, now=now, main=main,
                                      deleted=self.last_error == "gone"))
        if role == "main":
            labels = {protocol.account_ref(row["provider"], row["identity"]): (row["label"], row["provider"])
                      for row in self.engine.store.accounts() if row["provider"] in protocol.LINK_PROVIDERS}
            # A removed Mac's claim that has no time yet was made in its goodbye, and stands (§0A A36 point 1). The
            # claims for which this Mac put nothing of its own away have a notice of their own (A38 point 4).
            for peer in self.store.peers(removed=True):
                left = peer["removed"] is not None
                standing = [ref for ref, gone in (peer["info"].get("claimed") or {}).items()
                            if gone is None and ref in labels]
                for away, refs in self._put_away_for(peer["mac"], standing):     # `ref`: what its Dismiss names
                    found.append(words.notice("claimed", role=role, me=name, now=now, mac=peer["name"],
                                              ref=protocol.short_ref("mac", peer["mac"]),
                                              labels=words.apart([labels[ref] for ref in refs]),
                                              **({"left": True} if left else {}), **({} if away else {"away": False})))
                if left:
                    continue                            # `unusable` is a member's only
                for app in protocol.LINK_PROVIDERS:     # sign-ins of an app from here didn't work there (§7.2)
                    if app in (peer["info"].get("unusable") or {}):
                        found.append(self._unusable(role, now, app, (self.store.meta("mac"), name),
                                                    (peer["mac"], peer["name"])))
        else:
            me, there = self.store.meta("mac"), self.store.meta("main") or ""
            theirs, mine = self._marked_here(), (self.store.peer(there) or {"info": {}})["info"].get("unusable") or {}
            for app in protocol.LINK_PROVIDERS:         # one for each app: the Main Mac's mark on this Mac first (§7.2)
                if app in theirs:
                    found.append(self._unusable(role, now, app, (there, main), (me, name)))
                elif app in mine:
                    found.append(self._unusable(role, now, app, (me, name), (there, main)))
            seen, swap = (self.store.peer(there) or {"info": {}})["info"].get("swap_seen") or 0, self._swap(now)
            if swap is not None and swap[0] > seen:     # a swap that is done (§6.6 S5)
                _when, take, back = swap
                key, new = self.account_of(take["provider"], take["identity"], take["main_id"])
                found.append(words.notice("swap", role=role, me=name, now=now, provider=take["provider"], account=key,
                                          main=main, new=new, old=self.account_of(
                                              back["provider"], back["identity"], back["main_id"])[1]))
            for link in self.store.accounts():
                if link["holder"] == me and link["recall"] is not None and link["status"] in ("held", "kept"):
                    key, label = self.account_of(link["provider"], link["identity"])
                    if key is not None:
                        found.append(words.notice("recall", role=role, me=name, now=now, provider=link["provider"],
                                                  account=key, main=main, label=label))
            for provider, need in list(self.swapping.items()):     # a swap can't be made (§6.6)
                said = self.keeping.get(provider)
                if said is not None and need.keeping(now):
                    found.append(words.notice("keeping", role=role, me=name, now=now, provider=provider,
                                              account=said["account"], main=main, label=said["label"],
                                              why=said["why"], reachable=said["reachable"], leave=said["leave"],
                                              pays=said["pays"]))
            for move in self.store.moves(open_only=True):   # a new sign-in that waits for the Main Mac (§6.5)
                since = move["created"] or now
                if move["kind"] == "deliver" and move["giver"] == me and now - since > DELIVER_NOTICE:
                    key, label = self.account_of(move["provider"], move["identity"], move["main_id"])
                    found.append(words.notice("deliver", role=role, me=name, now=now, provider=move["provider"],
                                              account=key, main=main, label=label))
            for one in merge_module.by_hand(self, self.deck):     # a sign-in of this Mac's own waits (§7.4)
                found.append(words.notice("by_hand", role=role, me=name, now=now, **one))
        if (restored := self._restored(role, name, now)) is not None:
            found.append(restored)
        if block["slowed_until"] is not None:
            found.append(words.notice("budget", role=role, me=name, now=now, main=main, until=block["slowed_until"]))
        levels = ("bad", "warn", "wait", "info", "good")
        return sorted(found, key=lambda notice: levels.index(notice["level"]) if notice["level"] in levels else 9)

    def banners(self, now, *, main=False):
        """The link's banners (§8.3: link_offline, link_update, link_unknown), each as engine.py's `banner` makes them;
        `main` as in `state`. The contract requires link_offline on a Linked Mac whose connection is offline.
        Standalone: none."""
        role = self._shown()
        if role == "standalone" or self.store.meta("mac") is None:
            return []
        state, heard_at = self._connection(role, now)
        found, names = [], self._names()
        if role == "linked":
            peer = self.store.peer(self.store.meta("main") or "")
            main = peer["name"] if peer is not None else words.THE_MAIN
            if state == "offline":
                found.append(_banner("link_offline", *words.offline(
                    main, self.name(), None if heard_at is None else max(0.0, now - heard_at)), actions=["link-retry"]))
            elif state == "update_needed" and peer is not None:
                found.append(_banner("link_update", *_gap(main, peer["app"], self.name())))
        else:
            for peer in self.store.peers():
                if protocol.common_version((protocol.PV_MIN, protocol.PV_MAX), (peer["pv_min"], peer["pv_max"])) is None:
                    found.append(_banner("link_update", *_gap(peer["name"], peer["app"], self.name())))
        me = self.store.meta("mac")
        for move in self.store.moves(open_only=True):
            since = move["updated"] or move["created"] or now
            if move["giver"] == me and _between_macs(move) and now - since >= protocol.UNKNOWN_AFTER:
                label = self.account_of(move["provider"], move["identity"], move["main_id"])[1]
                found.append(_banner("link_unknown", *words.unconfirmed(label, names.get(move["receiver"],
                                                                                         words.THE_MAIN))))
        return found

    def with_deck(self, raw, now):
        """This Mac's raw state, before enrich_state, with the accounts of the Main Mac's deck beside its own
        (deck.merge_deck). On the Main Mac, with what the Linked Macs read of the accounts they have: it shows them, and
        its alerts speak for them (alerts.link_parts). On one that isn't linked: `raw`."""
        role = self._shown()
        if role == "main":
            for account in raw["accounts"]:
                shown = self.shown_reading(account["id"]) if account["provider"] in protocol.LINK_PROVIDERS else None
                if shown is not None:
                    deck_module.read_there(account, shown, now)
            return raw
        if role != "linked" or not isinstance(self.deck, dict):
            return raw
        return deck_module.merge_deck(raw, self.deck, self, now=now)

    def decorate(self, accounts, now, *, main=False):
        """Sets the per-account fields of §8.2 on each account of the enriched state, in place: place, in_use_on,
        place_text, remote, returns_at, returns_text, kept, recalled, link_actions, lend_block, brought; `main` as in
        `state`. Standalone: the defaults, but for the mark of an account another Mac brought (`brought`)."""
        marks, role = self.brought(), self._shown()
        if role == "standalone" or self.store.meta("mac") is None:
            for account in accounts:
                account.update(account_defaults(), brought=marks.get(account["id"]))
            return
        minutes, names = self.engine.prefs.get("link_return_minutes"), self._names()
        theirs = {one["id"]: one for one in (self.deck or {}).get("accounts") or ()} if role == "linked" else {}
        links = {protocol.account_ref(one["provider"], one["identity"]): one for one in self.store.accounts()} if (
            role == "linked") else {}
        state = self._connection(role, now)[0] if role == "linked" else None
        reach = (self.fresh(self.store.meta("main")) and state in ("ok", "slowed"), self._must_update(state))
        for account in accounts:
            fields = account_defaults()
            if account["provider"] not in protocol.LINK_PROVIDERS or not account.get("saved", True):
                fields.update(remote=bool(main), brought=marks.get(account["id"]))
            elif main:
                fields.update(self._view_fields(account, theirs.get(account["id"]), names, now, minutes, links))
            elif role == "main":
                fields.update(self._main_fields(account, names, now, minutes), brought=marks.get(account["id"]))
            else:
                fields.update(self._linked_fields(account, theirs.get(account["id"]), names, now, minutes, marks,
                                                  links, reach))
            account.update(fields)

    def _main_fields(self, account, names, now, minutes):
        """§8.2 on the Main Mac: where each of its accounts is."""
        row, me = self.engine.store.account(account["id"]), self.store.meta("mac")
        name = self.name()
        if row is None:
            return {}
        who = row["provider"], row["identity"]
        move = self.store.open_move(*who)
        if _between_macs(move):
            since = move["updated"] or move["created"] or now
            seat = {"holder": names.get(move["giver"]), "move": {
                "to": names.get(move["receiver"], words.THE_MAIN), "unknown": now - since >= protocol.UNKNOWN_AFTER,
                "forget": move["giver"] == me and now - since >= protocol.FORGET_AFTER}}
        else:
            known = self.store.account(*who)
            holder = (None if is_frozen(row) else me) if known is None else known["holder"]
            peer = self.store.peer(holder) if holder not in (None, me) else None
            if holder == me:
                seat = {"holder": name, "in_use": bool(account.get("active"))}
            elif peer is None or peer["removed"] is not None:
                seat = {"holder": None}
            else:
                said = next((one for one in self.said.get(holder, ()) if (one["provider"], one["identity"]) == who),
                            None)
                kept = deck_module.keeps(self, holder, *who)
                seat = {"holder": peer["name"], "in_use": said is not None and (said.get("idle_s") or 0) < 1,
                        "kept": kept, "recalled": known["recall"] is not None,
                        "returns_at": deck_module.returns_at(self, *who, holder, me, kept, known["recall"])}
        fields = deck_module.account_fields(seat, view=name, me=name, main=name, now=now, minutes=minutes)
        if fields["place"] == "nowhere":            # one a removed Mac had says so, and what to do (§6.9, §0A A20)
            ref = protocol.account_ref(*who)
            had = [peer for peer in self.store.peers(removed=True)
                   if peer["removed"] is not None and ref in (peer["info"].get("had") or ())]
            if had:
                fields["place_text"] = words.removed_had(max(had, key=lambda peer: peer["removed"])["name"], who[0])
        return fields

    def _linked_fields(self, account, theirs, names, now, minutes, marks, links, reach):
        """§8.2 in a Linked Mac's own state: its own rows, and the deck's beside them (remote). `reach`: (whether the
        Main Mac can be asked, the Mac to update or None)."""
        row, me, name = self.engine.store.account(account["id"]), self.store.meta("mac"), self.name()
        main = names.get(self.store.meta("main"), words.THE_MAIN)
        reachable, update = reach
        # A frozen row with an id of the deck's is a copied Main Mac's own (§6.11): the list shows the deck's account.
        if row is not None and (theirs is None or not is_frozen(row)):
            who = row["provider"], row["identity"]
            known, move = self.store.account(*who), self.store.open_move(*who)
            if _between_macs(move) and is_frozen(row):    # a usable row here is here, whatever is under way
                since = move["updated"] or move["created"] or now
                seat = {"holder": name, "move": {
                    "to": names.get(move["receiver"], main), "unknown": now - since >= protocol.UNKNOWN_AFTER,
                    "forget": move["giver"] == me and now - since >= protocol.FORGET_AFTER}}
            elif known is None or known["status"] not in ("held", "kept") or known["holder"] != me:
                seat = {"holder": name, "own": True, "in_use": bool(account.get("active"))}
            else:
                idle = self.moves_say("unused_for", known["idle_s"] or 0.0, known)
                seat = {"holder": name, "in_use": bool(account.get("active")), "kept": bool(known["keep"]),
                        "recalled": known["recall"] is not None, "returns_at": (
                            None if known["keep"] or idle < 1 else round(now + max(0.0, minutes * 60 - idle)))}
            fields = deck_module.account_fields(seat, view=name, me=name, main=main, now=now, minutes=minutes,
                                                reachable=reachable)
            return {**fields, "brought": marks.get(account["id"])}
        link = (theirs or {}).get("link") or {}
        seat, block = self._deck_seat(theirs, names, now, links), None
        if seat["holder"] == main and seat.get("move") is None:
            key = self._stop(account["provider"], reachable, update) or link.get("lend_block")
            block = words.lend_block(key, account["provider"], main, label=account["label"], mac=update)
        fields = deck_module.account_fields(seat, view=name, me=name, main=main, now=now, minutes=minutes,
                                            reachable=reachable, block=block)
        return {**fields, "remote": True, "brought": link.get("brought")}

    def _deck_seat(self, theirs, names, now, links):
        """Where the deck says an account of the Main Mac's list is (account_fields' `seat`). Where it names this Mac,
        and while a move is under way, this Mac's own rows say more (§5.2, §0A A52): a deck may be from before a lend
        came or a return began, and without a usable row here the sign-in is on its way, to here or back. `links`: this
        Mac's link rows by their account's ref."""
        link = (theirs or {}).get("link") or {}
        holder, me, under_way = link.get("holder"), self.store.meta("mac"), link.get("status") in ("moving", "unknown")
        mine = links.get(link.get("ref"))
        row = self.engine.store.find(mine["provider"], mine["identity"]) if mine is not None else None
        has = row is not None and not is_frozen(row)
        if has and mine["holder"] == me and mine["epoch"] + under_way > link.get("epoch", 0):
            holder, under_way = me, False
        deck_names = {one["mac"]: one["name"] for one in (self.deck or {}).get("macs") or ()}
        main = names.get(self.store.meta("main"), words.THE_MAIN)
        name, to = (deck_names.get(mac) or names.get(mac) if mac else None for mac in (holder, link.get("to")))
        if under_way or holder == me and not has:
            move, unknown = self.store.open_move(mine["provider"], mine["identity"]) if mine is not None else None, False
            if move is not None:
                to = names.get(move["receiver"])
                unknown = now - (move["updated"] or move["created"] or now) >= protocol.UNKNOWN_AFTER
            elif under_way:
                unknown = link["status"] == "unknown"
            elif mine is None or mine["holder"] == me:
                to = self.name()
            return {"holder": name, "move": {"to": to or main, "unknown": unknown, "forget": False}}
        if name is None:
            return {"holder": None}
        if holder == me:
            in_use = self.engine.active_identity.get(row["provider"]) == row["identity"]
        else:
            using = {held["account"] for one in (self.deck or {}).get("macs") or () for held in one.get("holds") or ()
                     if held.get("in_use")}
            in_use = theirs["id"] in using if holder != self.store.meta("main") else bool(theirs.get("active"))
        return {"holder": name, "in_use": in_use, "kept": bool(link.get("keep")),
                "recalled": link.get("recall") is not None, "returns_at": link.get("returns_at")}

    def _view_fields(self, account, theirs, names, now, minutes, links):
        """§8.2 in the Main Mac's view on a Linked Mac (§5.2): every row is the deck's, and the link has no buttons."""
        main = names.get(self.store.meta("main"), words.THE_MAIN)
        seat = self._deck_seat(theirs, names, now, links) if theirs is not None else {"holder": None}
        fields = deck_module.account_fields(seat, view=main, me=self.name(), main=main, now=now, minutes=minutes)
        return {**fields, "remote": True, "link_actions": [], "lend_block": None,
                "brought": ((theirs or {}).get("link") or {}).get("brought")}

    def count_needs(self, state, now):
        """Fills in `link.macs[].needs` where the finished state knows it: this Mac's own count, and on a Linked Mac the
        count of the Main Mac's view (needs.join over the deck's list), so that the picker and the view agree. A Linked
        Mac's changed count goes to the Main Mac in its next ctl, which is sent soon (§5.4)."""
        from .. import needs
        count, link = state["needs"]["count"], state["link"]
        for mac in link["macs"]:
            if mac["this"]:
                mac["needs"] = count
        if link["role"] == "linked" and link["view"]["this"] and isinstance(self.deck, dict):
            view = {**link, "view": {"ref": link["main"]["ref"], "name": link["main"]["name"], "this": False,
                                     "role": "main"}}
            joined = needs.join(self.deck.get("needs"), view, now=now, mine=state["needs"])
            for mac in link["macs"]:
                if mac["role"] == "main":
                    mac["needs"] = joined["count"]
        if link["view"]["this"] and count != self.needs:
            self.needs = count
            if self.role == "linked":
                self.send_soon()

    def main_view(self, own):
        """The finished state of the Main Mac's view on a Linked Mac (§5.2; deck.main_raw). `own` is this Mac's own state
        of the same moment: the view has its link block, settings, banners and an open sign-in from there."""
        from .. import contract, intel, needs
        if self.role != "linked":
            raise DeckError(words.GONE, "not_found")
        if not isinstance(self.deck, dict):
            raise DeckError(words.no_deck_yet(self.main_name() or words.THE_MAIN), "busy")
        now = own["now"]
        raw = deck_module.main_raw(self.engine, self.deck, now, own=own)
        state, _picks = intel.enrich_state(raw, now=now, settings=own["settings"],
                                           recommender_state=self.deck.get("recommender") or {})
        link = copy.deepcopy(own["link"])
        link["view"] = {"ref": link["main"]["ref"], "name": link["main"]["name"], "this": False, "role": "main"}
        ids = self._main_ids()
        named = [*link["moves"], *link["notice"], *((link["merge"] or {}).get("rows") or ()),
                 *(held for mac in link["macs"] for held in mac["holds"])]
        for row in named:
            row["account"] = ids.get(row["account"], row["account"])
        if isinstance(link["lend"], dict):
            for offer in link["lend"].values():
                offer["pick"] = ids.get(offer["pick"], offer["pick"])
        known = {account["id"] for account in state["accounts"]}
        for row in named:
            if row["account"] not in known:
                row["account"] = None
        state["link"] = link
        self.decorate(state["accounts"], now, main=True)
        # What the Main Mac says nobody has, as its sign-in ended, no Mac holds in its view, also while one here is on it.
        nowhere = {account["id"] for account in state["accounts"] if account["place"] == "nowhere"}
        for mac in link["macs"]:
            mac["holds"] = [held for held in mac["holds"] if held["account"] not in nowhere]
        using = {held["account"]: mac["name"] for mac in link["macs"] for held in mac["holds"] if held["in_use"]}
        for account in state["accounts"]:
            if account["id"] in using and account["place"] in ("here", "other"):
                account["in_use_on"] = using[account["id"]]
        state["providers"]["claude_cli"]["pool"] = contract.terminal_pool(state["accounts"], now)
        state["needs"] = needs.join(self.deck.get("needs"), link, now=now, mine=own["needs"])
        for mac in link["macs"]:
            if mac["role"] == "main":
                mac["needs"] = state["needs"]["count"]
        return state

    def _main_ids(self):
        """{an id in this Linked Mac's own state: the Main Mac's} of the accounts of its deck (deck.state_ids), also of one
        this Mac still has a sign-in of its own for (§7.4)."""
        return {mine: key for key, mine in deck_module.state_ids(self.engine, self.deck).items()}

    def login_ends(self, row):
        """When the sign-in of an account that is frozen here ends, as the Mac that has it says; None when no Mac says so."""
        who = row["provider"], row["identity"]
        if self.role == "main":
            holder = (self.store.account(*who) or {}).get("holder")
            said = next((one for one in self.said.get(holder, ()) if (one["provider"], one["identity"]) == who), None)
            return said.get("login_ends_at") if said is not None else None
        if self.role == "linked" and isinstance(self.deck, dict):
            ref = protocol.account_ref(*who)
            for one in self.deck.get("accounts") or ():
                if (one.get("link") or {}).get("ref") == ref:
                    return one.get("login_ends_at")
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
        shown = {one["id"]: one["label"] for one in (self.deck or {}).get("accounts") or ()
                 if one["provider"] in protocol.LINK_PROVIDERS}
        for key in (one for one in ids if isinstance(one, str)):
            row = self.engine.store.account(key)
            if key in shown and (row is None or is_frozen(row)):
                return shown[key]
            if held and row is not None and self._the_main_macs(row):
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
        """A remote action on a Linked Mac (§5.3): the request {"id": <16 hex>, "action", "body"} goes in the next ctl,
        sent at once, and this waits ACTION_WAIT for its result (QUERY_WAIT with `query`). Returns the result's body;
        raises DeckError(error, code) for a refused one, with the fresh plan or `retry_after` it carries. On timeout an
        action answers {"queued": True, "request": <rq ref>} and stays in `link.requests` until its result comes or
        REQUEST_TTL is over; a query raises "Mac Studio didn't answer in time. Try again." (`network`). While
        `link.remote_actions` is false nothing is sent: "Can't reach Mac Studio." (`network`)."""
        main = self.main_name() or words.THE_MAIN
        if self.role != "linked" or not self._remote_ok():
            raise DeckError(words.setting_waits(main) if name == "settings" else words.unreachable(main), "network")
        key, entry = self._ask(name, body)
        entry["done"].wait(protocol.QUERY_WAIT if query else protocol.ACTION_WAIT)
        with self._lock:
            entry["waits"] = False
            result = entry["result"]
            if result is not None or query:
                self.requests.pop(key, None)
        if result is None:
            if query:
                raise DeckError(words.no_answer(main), "network")
            return {"queued": True, "request": protocol.short_ref("rq", key)}
        return _outcome(result)

    def _ask(self, name, body, *, swap=None):
        """Puts the request in the next ctl and sends it at once: (its key, its entry in `requests`). `swap`: the app of
        a swap that auto-switch asked for (`swap_needed`): nobody waits for its answer, which says whether it came to
        nothing."""
        main = self.main_name() or words.THE_MAIN
        body = deck_module.bounded(body)
        key, now = os.urandom(8).hex(), self._uptime()
        label, provider = self._account_named(body.get("id") if name != "link-borrow" else body.get("account"))
        entry = {"action": name, "body": body, "at": now, "since": self.engine.clock(), "result": None,
                 "done": threading.Event(), "waits": swap is None, "swap": swap,
                 "text": words.asking(name, label=label, provider=provider or body.get("provider"),
                                      everything=body.get("id") is None)}
        with self._lock:
            self._expire(now)
            if sum(one["result"] is None for one in self.requests.values()) >= protocol.LIST_MAX:
                raise DeckError(words.wait_for_answers(main), "busy")
            self.requests[key] = entry
        self.send_soon()
        self.engine.bump()                      # `link.requests` lists it
        return key, entry

    def serve(self, name, body, via):
        """On the Main Mac: runs what the Linked Mac `via` asked for (`remote` there), as a click here would. What isn't in
        protocol.REMOTE_ACTIONS is refused, and so is a setting every Mac keeps for itself, and the dismissal or snooze
        of an alert about what another Mac did (§5.3, §0A A18), and a `cancel` that doesn't name its job (`op`, §0A A38
        point 6). `refresh` and `verify` of one account run at most every READ_GAP for each Mac; one that comes sooner
        runs nothing and answers as if it had."""
        if name not in protocol.REMOTE_ACTIONS or name == "link-borrow":     # a borrow goes to the moves (`_serve_one`)
            raise DeckError(words.do_this_on(self.name()), "unsupported")
        if name == "history":
            limit = body.get("limit") if isinstance(body.get("limit"), int) and body["limit"] > 0 else HISTORY_FROM_AFAR
            return self.engine.history(body.get("id"), body.get("since"), min(limit, HISTORY_FROM_AFAR))
        if name == "settings":
            patch = body.get("patch")
            if not isinstance(patch, dict) or LOCAL_SETTINGS & set(patch):
                raise DeckError("These settings belong to each Mac.", "invalid")
            return self.engine.update_settings(patch)
        if name in ("dismiss-alert", "snooze-alert") and self._about_a_mac(body.get("alert")):
            raise DeckError(words.do_this_on(self.name()), "unsupported")
        if name == "cancel" and not isinstance(body.get("op"), str):     # here it would stop whatever job runs (C1)
            raise DeckError("Choose the job to stop.", "invalid")
        if name in ("refresh", "verify"):
            target = body.get("id") if isinstance(body.get("id"), str) else None
            key, now = (via, name, target), self._uptime()
            named = target is None or self._account_named(target)[0] is not None     # None: every account
            with self._lock:                    # kept for READ_GAP, and only for an id that names an account (A34)
                for old in [old for old, at in self.reads.items() if now - at >= READ_GAP]:
                    del self.reads[old]
                if key in self.reads:
                    return {}
                if named:
                    self.reads[key] = now
        return self.engine.action(name, {**body, "via": via})

    def _about_a_mac(self, alert_id):
        """Whether the alert with this id tells what another Mac did (notify.about_another_mac), looked up among all
        that are kept, not among the newest 50 that another Mac could push it out of (§5.3). The id is read as
        Store.update_alert reads it, and its number is compared, so no other spelling of an alert gets past (§0A A34
        point 1)."""
        from ..notify import about_another_mac
        number = _alert_number(alert_id)
        return number is not None and any(_alert_number(alert["id"]) == number and about_another_mac(alert)
                                          for alert in self.engine.store.alerts(include_dismissed=True, limit=1_000_000))

    def _account_named(self, key):
        """(label, app) of the account with the id `key` in this Mac's state: a row of its own, an Antigravity account,
        or on a Linked Mac one of the deck's; (None, None) for any other."""
        if not isinstance(key, str):
            return None, None
        row = self.engine.store.account(key)
        if row is not None:
            return row["label"], row["provider"]
        agy = getattr(self.engine, "agy", None)
        if agy is not None and agy.owns(key):
            row = self.engine.store.agy_account(key)
            return (row["label"], "antigravity") if row is not None else (None, "antigravity")
        for one in (self.deck or {}).get("accounts") or () if self.role == "linked" else ():
            if isinstance(one, dict) and one.get("id") == key:
                return one.get("label"), one.get("provider")
        return None, None

    def _remote_ok(self):
        """`link.remote_actions`: the Main Mac can be asked now (§5.3 point 1)."""
        state, _heard = self._connection("linked", self.engine.clock())
        return state in ("ok", "slowed") and self.fresh(self.store.meta("main"))

    def _ttl(self):
        """REQUEST_TTL, over a shared folder REQUEST_TTL_FOLDER (§5.4)."""
        folder = getattr(self.carrier, "kind", None) == "folder"
        return protocol.REQUEST_TTL_FOLDER if folder else protocol.REQUEST_TTL

    def _expire(self, now):
        """A Linked Mac forgets an open request LATE_FOR after REQUEST_TTL; one that has its result and that nobody waits
        for goes. Under `_lock`."""
        limit = self._ttl() + LATE_FOR
        for key in [key for key, one in self.requests.items()
                    if now - one["at"] > limit or one["result"] is not None and not one["waits"]]:
            one = self.requests.pop(key)
            if one.get("swap") and one["result"] is None:       # no answer came: a swap that came to nothing
                self.swap_refused[one["swap"]] = (self.engine.clock(), None)

    def _open_requests(self, now=None):
        """A Linked Mac's requests that its ctl lists: no result yet, at most REQUEST_TTL old (§5.3 point 2)."""
        now, ttl = self._uptime() if now is None else now, self._ttl()
        with self._lock:
            return [{"id": key, "action": one["action"], "body": one["body"]} for key, one in self.requests.items()
                    if one["result"] is None and now - one["at"] <= ttl]

    def _asked_of_main(self):
        """`link.requests` (§8.1): what this Linked Mac asked and has no answer for, `late` after REQUEST_TTL."""
        now, ttl = self._uptime(), self._ttl()
        with self._lock:
            self._expire(now)
            return [{"ref": protocol.short_ref("rq", key), "text": one["text"], "since": one["since"],
                     "late": now - one["at"] > ttl} for key, one in self.requests.items() if one["result"] is None]

    def _results(self, sender, results):
        """A Linked Mac takes the results in a fresh ctl of the Main Mac (§5.3 point 4): each wakes the request that
        waits for it. One that nobody waits for any more goes, and a failure is said in a notice. While a request is
        still open, every ctl of the Main Mac is answered at once, so the request comes again with a fresh echo."""
        late = []
        with self._lock:
            for result in results:
                entry = self.requests.get(result["id"])
                if entry is None or entry["result"] is not None:
                    continue
                entry["result"] = result
                entry["done"].set()
                if not entry["waits"]:
                    del self.requests[result["id"]]
                    late.append((entry, result))
            still = any(one["result"] is None for one in self.requests.values())
        for entry, result in late:
            if entry.get("swap"):           # the owner hears of it as `keeping` and `swap_blocked` (§6.6)
                if result["ok"]:
                    self.swap_refused.pop(entry["swap"], None)
                else:
                    self.swap_refused[entry["swap"]] = (self.engine.clock(), result.get("error") or None)
            elif not result["ok"]:
                self.engine.notice(words.not_finished(self.main_name() or words.THE_MAIN, entry["text"],
                                                      result.get("error") or words.failed_there(words.THE_MAIN)),
                                   "warning")
        if still:
            self.owed.add(sender)
            self._kick.set()

    def _requests(self, mac, listed):
        """The Main Mac takes the requests in a fresh ctl of Linked Mac `mac` (§5.3 point 3): the results that ctl no
        longer lists go; a request it hasn't taken in REQUEST_MEMORY waits to run once, in order, when the ctl is
        recent, while fewer than ASKED_MAX of that Mac's wait; one past them never runs and is answered `busy` (§0A A34
        point 4). One in a ctl with an older echo is neither run nor refused: that Mac is sent a ctl at once, which it
        answers with the request again. One whose result is kept here is answered with a ctl at once too: the last one
        that carried it may be lost."""
        ids, now = {one["id"] for one in listed}, self._uptime()
        recent = bool(listed) and self.recent(mac)
        with self._lock:
            if mac in self.results:
                self.results[mac] = {key: kept for key, kept in self.results[mac].items() if key in ids}
                if self.results[mac]:
                    self.owed.add(mac)
                    self._kick.set()
            for key in [key for key, at in self.served.items() if now - at > protocol.REQUEST_MEMORY]:
                del self.served[key]
            if not listed:
                return
            if not recent:
                self.owed.add(mac)
                self._kick.set()
                return
            waiting = sum(1 for asker, _one in self.asked if asker == mac)
            for one in listed:
                if (mac, one["id"]) in self.served:
                    continue
                self.served[mac, one["id"]] = now
                if waiting < ASKED_MAX:
                    self.asked.append((mac, one))
                    waiting += 1
                else:                           # it never runs (§0A A34 point 4)
                    self._answer(mac, {"id": one["id"], "ok": False, "error": words.wait_for_answers(self.name()),
                                       "code": "busy"})

    def _run_asked(self):
        """What a fresh ctl asked runs on `ad2-link-act`, started at the first request; inline where the engine is."""
        if not self.asked:
            return
        if getattr(self.engine, "inline", False):
            self._serve_all()
            return
        with self._lock:
            if self._stopping.is_set():
                return
            if self._act is None or not self._act.is_alive():
                self._act = threading.Thread(target=self._acting, name="ad2-link-act", daemon=True)
                self._act.start()
        self._act_wake.set()

    def _acting(self):
        """`ad2-link-act`: runs each request once, in order, as a click on this Mac would (§5.3 point 3)."""
        while not self._stopping.is_set():
            self._act_wake.wait(protocol.DECK_GAP)
            self._act_wake.clear()
            if not self._stopping.is_set():
                try:
                    self._serve_all()
                except Exception as exc:
                    diagnostics.log_exception("link.act_failed", exc)

    def _serve_all(self):
        while True:
            with self._lock:
                if not self.asked:
                    return
                mac, request = self.asked.popleft()
            self._serve_one(mac, request)

    def _serve_one(self, mac, request):
        """One request of Linked Mac `mac`: its result goes into that Mac's next ctl, sent at once, and a line in the
        history says what it changed, with that Mac's name. A borrow is handed to the moves (Moves.lend): its result
        follows when the sign-in is sent or the lend refused (`_lent`); one that meets an unread answer or another
        move (`later`) runs again with that Mac's next fresh ctl."""
        key, name, body = request["id"], request["action"], request["body"]
        peer = self.store.peer(mac)
        if peer is None or peer["removed"] is not None:
            return
        who = peer["name"]
        label, provider = self._account_named(body.get("account") if name == "link-borrow" else body.get("id"))
        text = words.asking(name, label=label, provider=provider or body.get("provider"),
                            everything=body.get("id") is None)
        try:
            idle = self._nothing_to_do(name, body)
        except Exception as exc:                # it decides only whether a line is written
            if safe_mode():
                raise
            diagnostics.log_exception("link.idle_check_failed", exc, action=name)
            idle = False
        try:
            if name == "link-borrow":
                if body.get("provider") not in protocol.LINK_PROVIDERS:
                    raise DeckError("Choose Claude Code or Codex.", "invalid")
                said = self.moves.lend(mac, body)
                if said.get("later"):
                    with self._lock:
                        self.served.pop((mac, key), None)
                    return
                if "refused" in said:
                    raise DeckError(said["refused"], "busy")
                with self._lock:
                    self.lending[mac, key] = said["move"]
                self._kick.set()
                return
            result = {"id": key, "ok": True, "body": self.serve(name, body, mac) or {}}
        except DeckError as exc:
            extra = {"plan": exc.plan} if isinstance(exc.plan, dict) else {}
            if isinstance(exc.retry_after, (int, float)) and not isinstance(exc.retry_after, bool):
                extra["retry_after"] = exc.retry_after
            result = {"id": key, "ok": False, "error": str(exc), "code": exc.code, "body": extra}
        except Exception as exc:
            diagnostics.log_exception("link.request_failed", exc, action=name)
            result = {"id": key, "ok": False, "error": words.failed_there(self.name()), "code": "internal"}
        if name not in UNTOLD and (result["ok"] or result.get("code") not in NOTHING_DONE):
            if not result["ok"]:
                self._line(mac, words.not_finished(who, text, result["error"]))
            elif name == "remove":              # told once it is done (`_removed`)
                with self._lock:
                    self.removing[body.get("id")] = mac, who, label, provider, self._uptime()
                self._kick.set()
            elif not idle:                      # one that found nothing to do leaves no line (§0A A34 point 2)
                self._line(mac, words.did(name, who, label=label, provider=provider, new=body.get("label"),
                                          excluded=body.get("excluded")))
                if name == "switch" and body.get("remember_idle") is True:
                    self._line(mac, words.idle_off(who))
        self._answer(mac, result)

    def _nothing_to_do(self, name, body):
        """Whether request `name` from afar finds nothing to do here, as this Mac stands before it runs. It runs all the
        same and is answered as before, but leaves no line (§0A A34 point 2). Any other request that is done changes
        something."""
        store = self.engine.store
        if name in ("dismiss-alert", "snooze-alert"):
            number = _alert_number(body.get("alert"))
            return not any(_alert_number(alert["id"]) == number and not alert["dismissed"]
                           for alert in store.alerts(include_dismissed=True, limit=1_000_000))
        if name == "settings":
            patch = body.get("patch")
            try:
                return isinstance(patch, dict) and all(self.engine.prefs.get(key) == value for key, value in patch.items())
            except KeyError:                    # a name no setting has: the patch is refused as `invalid`
                return False
        if name == "rename":
            return self._account_named(body.get("id"))[0] == body.get("label")
        if name == "cli-exclude":
            row = store.account(body["id"]) if isinstance(body.get("id"), str) else None
            return row is not None and bool(row["flags"].get("excluded")) == (body.get("excluded") is True)
        if name == "reorder":
            ids = body.get("ids")
            shown = [row["id"] for row in sorted(store.accounts(), key=lambda row: (row["sort_order"], row["created"]))]
            return isinstance(ids, list) and bool(ids) and shown[:len(ids)] == ids
        if name == "dismiss":                  # as Engine._do_dismiss reads them: None is every notice
            wanted = body.get("notice")
            with self.engine.lock:
                return not any(wanted is None or one["id"] == wanted for one in self.engine.notices)
        if name not in ("dismiss-report", "hide-stopped", "cancel"):
            return False
        state = self.engine.snapshot()
        if name == "dismiss-report":
            return state.get("report") is None
        if name == "cancel":
            pending = state.get("pending")
            return not (isinstance(pending, dict) and pending.get("id") == body.get("op") and pending.get("cancellable"))
        sessions = body.get("sessions") if isinstance(body.get("sessions"), list) else []
        watch = ((state.get("providers") or {}).get("claude_cli") or {}).get("watch") or {}
        return not any(row.get("session") in sessions and not row.get("hidden") for row in watch.get("stopped") or ())

    def _line(self, mac, text):
        """A line in this Mac's history for what Linked Mac `mac` asked. At most AFAR_LINES of its lines are written in
        AFAR_HOUR; the next one says it asked for more, and the rest of that hour isn't listed (§0A A34 point 2).
        Alerts and notices don't count here, and always come."""
        now = self._uptime()
        with self._lock:
            start, count = self._afar_lines.get(mac, (now, 0))
            if now - start >= AFAR_HOUR:
                start, count = now, 0
            self._afar_lines[mac] = start, count + 1
        if count < AFAR_LINES:
            self.engine.store.event("link", text)
        elif count == AFAR_LINES:
            peer = self.store.peer(mac)
            self.engine.store.event("link", words.asked_for_more(peer["name"] if peer else words.ANOTHER_MAC))

    def _removed(self):
        """The Main Mac: a removal from afar that is done is told here (§5.3, §0A A18, A25 point 4): its history line,
        and the alert `removed_afar` with the app, the name of the Mac that asked and the label, and no account, as the
        row is gone. One that isn't done after REMOVAL_WAIT failed, and its job's report says so."""
        now = self._uptime()
        with self._lock:
            watched = list(self.removing.items())
        for key, (mac, who, label, provider, at) in watched:
            gone = self._account_named(key)[0] is None
            if not gone and now - at < REMOVAL_WAIT:
                continue
            with self._lock:
                self.removing.pop(key, None)
            if gone:
                self._line(mac, words.did("remove", who, label=label))
                self.alert("removed_afar", provider=provider or "claude_cli", mac=who, label=label or words.AN_ACCOUNT)

    def _lent(self):
        """The Main Mac: the borrows handed to the moves whose outcome is known now get their results (§5.3 point 3)."""
        with self._lock:
            lending = list(self.lending.items())
        for (mac, key), move in lending:
            said = self.moves.lend_result(move)
            if said is None:
                continue
            with self._lock:
                self.lending.pop((mac, key), None)
            if "move" in said:
                known = self.store.move(move) or {}
                label, _app = self._account_named(known.get("main_id") or "")
                peer = self.store.peer(mac)
                self._line(mac, words.did("link-borrow", peer["name"] if peer else words.ANOTHER_MAC, label=label))
                self._answer(mac, {"id": key, "ok": True, "body": {"move": protocol.short_ref("mv", move)}})
            else:
                self._answer(mac, {"id": key, "ok": False, "error": said.get("refused") or words.failed_there(
                    self.name()), "code": "busy"})

    def _answer(self, mac, result):
        """A result for Linked Mac `mac`, kept until its ctl no longer lists the request (§5.3 point 4). It is cut to what
        a note may hold; one too large for a note is a failure. A deck follows it at once (§5.1)."""
        ok = bool(result["ok"])                 # every key of protocol.RESULT, null where it has nothing to say
        result = {"id": result["id"], "ok": ok, "body": deck_module.bounded(result.get("body") or {}),
                  "error": None if ok else protocol.printable(result.get("error") or "", protocol.MESSAGE_MAX,
                                                              words.failed_there(self.name())),
                  "code": None if ok else protocol.printable(result.get("code") or "invalid", protocol.TEXT_MAX,
                                                             "invalid")}
        try:
            sizes = _sizes(result)
        except ValueError:                      # a number JSON can't carry: the result can't go as it is
            sizes = RESULT_BYTES + 1, RESULT_BYTES + 1
        if sizes[0] > RESULT_BYTES or sizes[1] > RESULT_BYTES * 8:
            result = {"id": result["id"], "ok": False, "body": {}, "error": words.TOO_LARGE, "code": "invalid"}
            sizes = _sizes(result)
        with self._lock:
            kept = self.results.setdefault(mac, {})
            kept[result["id"]] = result, sizes
            while len(kept) > protocol.LIST_MAX:
                kept.pop(next(iter(kept)))
        self.decks.pop(mac, None)
        self.owed.add(mac)
        self._kick.set()

    def _results_for(self, mac):
        """The results that go in this ctl to `mac`, oldest first, while they fit RESULTS_BYTES; the rest go next time."""
        found, room = [], [RESULTS_BYTES, RESULTS_BYTES * 8]
        with self._lock:
            kept = list((self.results.get(mac) or {}).values())
        for result, (packed, plain) in kept:
            if packed > room[0] or plain > room[1]:
                break
            found.append(result)
            room = [room[0] - packed, room[1] - plain]
        return found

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

    def _link_borrow(self, body):
        """Switch on an account of the Main Mac in this Linked Mac's own view, or Try Again (`again`) (§6.3, §7.2): a
        request to the Main Mac, which lends (Moves.lend). Answers {"move": <mv ref>} once the sign-in is on its way,
        or {"queued", "request"} while the Main Mac is still at it. `account` and `swap_for` are ids of this Mac's
        state; the Main Mac is asked by its own. Without `account` it picks one (§7.2)."""
        provider = body.get("provider")
        if provider not in protocol.LINK_PROVIDERS:
            raise DeckError("Choose Claude Code or Codex.", "invalid")
        theirs = self._main_ids()
        request = {"provider": provider, **({"again": True} if body.get("again") is True else {})}
        if request.get("again"):            # Try Again: this Mac's own mark about the Main Mac goes first (§7.2)
            self.moves.try_again(self.store.meta("main"), provider)
        for name in ("account", "swap_for"):
            if body.get(name) is not None:
                if body[name] not in theirs:
                    raise DeckError("That account no longer exists.", "not_found")
                request[name] = theirs[body[name]]
        self.moves_say("asked", None, provider, by_itself=False)
        return self.remote("link-borrow", request)

    # ---- making a link: pairing's (§4.6, §4.7), which says itself what is in its way ----
    def _link_setup(self, body):
        self.pairing.setup(body.get("carrier"), body.get("setup_token"))
        return {}

    def _link_relay_again(self, body):
        return self.pairing.relay_again(body.get("setup_token"))

    def _link_invite(self, body):
        return self.pairing.invite()

    def _link_invite_cancel(self, body):
        self.pairing.cancel_invite()
        return {}

    def _link_join(self, body):
        folder = body.get("folder")
        return self.pairing.join(str(body.get("invite") or ""), folder=folder if isinstance(folder, str) else None)

    def _link_confirm(self, body):
        return self.pairing.confirm(str(body.get("code") or ""))

    # ---- a Linked Mac's own sign-ins at linking (§7.4): the plan and its confirm here, the steps in merge.py ----
    def _link_merge_plan(self, body):
        """K2: the plan against the newest fresh deck, as `link.merge.rows` shows it; `link-merge` gives merge.confirm
        these rows, so a plan that changed meanwhile is `stale_plan` there. A plan without rows is confirmed too: it
        only says what linking means (§7.4 D1), and the Main Mac lends nothing before (reports/P3-merge.md, ask 9)."""
        merge = self._merge(self.deck if isinstance(self.deck, dict) else None, self.store.meta("main"))
        if merge is not None and merge["state"] == "waiting":
            raise DeckError(words.no_deck_yet(self.main_name() or words.THE_MAIN), "busy")
        if merge is None or merge["state"] != "ready":
            raise DeckError("There is nothing to review on this Mac.", "not_found")
        return self._plan("link-merge-plan", None, rows=merge["rows"], keep=merge["rows"])

    def _link_merge(self, body):
        """K3: the owner confirmed the plan as it was shown; one whose outcomes changed since is `stale_plan` (K2)."""
        from ..switching import STALE_PLAN_MESSAGE
        entry = self._confirmed("link-merge-plan", body)
        now = merge_module.rows(self, self.deck) if isinstance(self.deck, dict) else []
        if _outcomes(now) != _outcomes(entry["keep"]):
            raise DeckError(STALE_PLAN_MESSAGE, "stale_plan")
        merge_module.confirm(self, entry["keep"])
        return {}

    # ---- a sign-in this Linked Mac has from the Main Mac (§6.4, §6.7) ----
    def _link_give_back(self, body):
        """Give It Back. While the Main Mac can't be reached only with `anyway` (`confirm_required` without)."""
        row = self._usable_here(body.get("account"))
        if not self.reachable() and body.get("anyway") is not True:
            raise DeckError(words.unreachable(self.main_name() or words.THE_MAIN), "confirm_required")
        said = self.moves.give_back(row["provider"], row["identity"], reason="manual")
        if "refused" in said:
            raise DeckError(said["refused"], "invalid")
        if "move" in said:
            return {"move": protocol.short_ref("mv", said["move"])}
        return {"waiting": said["waiting"]}

    def _link_keep(self, body):
        """Keep It Here and Stop Keeping: the link row's `keep`, which the next holdings tell the Main Mac (§6.4)."""
        row = self._usable_here(body.get("account"))
        known = self.store.account(row["provider"], row["identity"])
        if known is None or known["holder"] != self.store.meta("mac") or known["status"] not in ("held", "kept"):
            raise DeckError(f"This Mac has no sign-in of {row['label']} from {self.main_name() or words.THE_MAIN} to "
                            "keep.", "invalid")
        self.store.set_account(row["provider"], row["identity"], keep=body.get("keep") is True)
        self.send_soon()
        return {}

    # ---- what the Main Mac decides about an account, a move or a Linked Mac (§6.7, §6.9, §7.2) ----
    def _link_recall(self, body):
        """Ask for It Back (`on`) and Never Mind: the link row's `recall`, which the next ctl tells that Mac (§6.7)."""
        key = body.get("account")
        row = self.engine.store.account(key) if isinstance(key, str) else None
        known = None if row is None or row["provider"] not in protocol.LINK_PROVIDERS else self.store.account(
            row["provider"], row["identity"])
        if known is None or known["holder"] in (None, self.store.meta("mac")):
            raise DeckError("No other Mac has this account.", "invalid")
        self.store.set_account(row["provider"], row["identity"],
                               recall=self.engine.clock() if body.get("on") is True else None)
        self.send_soon()
        return {}

    def _link_lend_again(self, body):
        """Try Again for one app's sign-ins on that Linked Mac (§7.2)."""
        if body.get("provider") not in protocol.LINK_PROVIDERS:
            raise DeckError("Choose Claude Code or Codex.", "invalid")
        self.moves.try_again(self._linked_mac(body.get("mac")), body["provider"])
        self.send_soon()
        return {}

    def _link_remove_plan(self, body):
        mac = self._linked_mac(body.get("mac"))
        return self._plan("link-remove-plan", mac, **self.moves.remove_plan(mac))

    def _link_remove(self, body):
        """Remove This Mac (§6.9). What it asked and what it was to be told go with it, and what it said it holds, its
        readings and its reads at once (§0A A34 point 7)."""
        mac = self._linked_mac(body.get("mac"))
        self._confirmed("link-remove-plan", body, mac)
        self.moves.remove(mac)
        with self._lock:
            self.results.pop(mac, None)
            self.asked = collections.deque(one for one in self.asked if one[0] != mac)
            for key in [key for key in self.lending if key[0] == mac]:
                del self.lending[key]
            for key in [key for key in self.reads if key[0] == mac]:
                del self.reads[key]
            self.said.pop(mac, None)
            self.readings = {key: one for key, one in self.readings.items() if key[0] != mac}
        return {}

    def _link_forget_plan(self, body):
        move = self._move_id(body.get("move"))
        return self._plan("link-forget-plan", move, **self.moves.forget_plan(move))

    def _link_forget(self, body):
        move = self._move_id(body.get("move"))
        self._confirmed("link-forget-plan", body, move)
        self.moves.forget(move)
        return {}

    # ---- the end of a link (§6.8) ----
    def _link_unlink(self, body):
        self.moves.unlink(anyway=body.get("anyway") is True)
        return {}

    def _link_stop_plan(self, body):
        return self._plan("link-stop-plan", None, **self.moves.stop_plan())

    def _link_stop(self, body):
        """Without a Linked Mac left and nothing that waits for the owner it needs no plan (§6.8, §0A A21)."""
        if self.store.peers() or self.waiting():
            self._confirmed("link-stop-plan", body)
        self.moves.stop()
        return {}

    # ---- a copied Mac (§6.11, §0A A12): Use Them Here, while no join runs ----
    def _link_copy_use_plan(self, body):
        with self.pairing.no_join():
            return self._plan("link-copy-use-plan", None, **self.moves.copy_plan())

    def _link_copy_use(self, body):
        """Use Them Here. Moves.copy_use runs it on the move thread and raises `busy` when that thread can't take it
        now (§0A A32 point 4): the page is told so, as of any busy answer. Then the state says what this Mac is
        (reports/P3-copied.md ask 9)."""
        with self.pairing.no_join():
            self._confirmed("link-copy-use-plan", body)
            try:
                self.moves.copy_use()
            finally:
                self._still_a_copy()
                self.engine.bump()
        return {}

    def _still_a_copy(self):
        """Whether this Mac is a copy, read again after a step that may have decided it (reports/P3-copied.md, ask 9):
        `freeze_copy` finishes a Use Them Here that a start finds decided, and `copy_use` finishes it at once. A
        keychain that can't be read leaves it a copy, as `connect` does."""
        try:
            self.copied = self.keyring.copied(self.store)
        except KeychainError:
            pass
        self.role = "standalone" if self.copied else self.store.role()

    # ---- any Mac ----
    def _link_rename_mac(self, body):
        """This Mac's name, 1 to NAME_MAX characters on one line. The Main Mac keeps the names apart: one that a Linked
        Mac has gets a number (§4.7, §0A A18). Every note says it from now on. A name that draws nothing is refused as
        an empty one is: the other Macs would show it as "Another Mac" (pairing.clean_name, §0A A37 point 3)."""
        name = body.get("name")
        name = " ".join("".join(char if char.isprintable() else " " for char in name).split()) if isinstance(
            name, str) else ""
        if not 1 <= len(name) <= protocol.NAME_MAX or not clean_name(name, otherwise=""):
            raise DeckError(f"Give this Mac a name of up to {protocol.NAME_MAX} characters.", "invalid")
        if self.role == "main":
            name = numbered(name, [peer["name"] for peer in self.store.peers()])
        with self._name_lock:
            self.store.set_meta(name=name)
            self._name = name
        self.send_soon()
        return {}

    def _link_retry(self, body):
        """Try Again: the carrier is opened anew and asked at once, as after a wake, without waiting out the pause
        after failures (§4.10). A Mac without a link has none."""
        if self.role != "standalone":
            carrier, self.failures, self.retry_at = self.carrier, 0, 0.0
            self._renew = self.unsent = True
            if carrier is not None:
                _close(carrier)
            self._wake.set()
            self._kick.set()
        return {}

    def _link_dismiss(self, body):
        """Puts a notice of the link away (§8.3): `claimed` on the Main Mac (each claim then counts as gone, §0A A10;
        a goodbye's claim too, on the removed Mac's row, A36 point 1), `removed` on a Mac its Main Mac removed
        (`link_meta.left` goes), `swap` and `restored`. A `claimed` names its notice (§0A A41 point 5): `mac`, the ref of
        the Mac that claimed (also one that has left), and `away`, its kind (`_put_away_for`); only those claims get
        their time. Without `mac` every claim does, as before; for a Mac the link doesn't have, none."""
        kind, now = body.get("kind"), self.engine.clock()
        if kind not in ("swap", "restored", "removed", "claimed") or kind == "claimed" and self.role != "main":
            raise DeckError("That line stays until what it says is settled.", "invalid")
        if kind == "claimed":
            named, away = body.get("mac"), body.get("away")
            if named is not None and not (isinstance(named, str) and isinstance(away, bool)):
                raise DeckError("That line stays until what it says is settled.", "invalid")
            for peer in self.store.peers(removed=True):
                claimed = peer["info"].get("claimed") or {}
                standing = [ref for ref, gone in claimed.items() if gone is None]
                if named is not None:
                    standing = [] if protocol.short_ref("mac", peer["mac"]) != named else next(
                        (refs for put, refs in self._put_away_for(peer["mac"], standing) if put == away), [])
                if standing:
                    self.store.note_peer(peer["mac"], claimed={**claimed, **dict.fromkeys(standing, now)})
        elif kind == "swap" and self.role == "linked":
            self.store.note_peer(self.store.meta("main"), swap_seen=now)
        elif kind == "restored":
            self.engine.prefs.set_internal("link_restored", {})
        elif kind == "removed":
            left = self.store.meta("left")
            if self.role == "standalone" and isinstance(left, dict) and left.get("why") == "removed":
                self.store.set_meta(left=None)
        return {}

    # ---- plans and names of the link-* actions ----
    def _plan(self, action, about, *, keep=None, **fields):
        """A plan of §8.3 with its id (contract.PLAN_IDS and 32 hex), good for PLAN_TTL and one use: kept in
        engine.plans with what it is `about` (a Mac, a move) and what its confirm needs (`keep`). An id or end the moves
        put in `fields` is replaced: the plan is the service's."""
        from ..contract import PLAN_IDS
        fields = {key: value for key, value in fields.items() if key not in ("plan_id", "expires")}
        plan = {"plan_id": f"{PLAN_IDS[action]}_{secrets.token_hex(16)}",
                "expires": self.engine.clock() + protocol.PLAN_TTL, **fields}
        with self.engine.lock:
            self.engine.plans[plan["plan_id"]] = {"purpose": action, "about": about, "expires": plan["expires"],
                                                  "keep": keep}
        return {"plan": plan}

    def _confirmed(self, action, body, about=None):
        """The plan the owner saw, taken: `confirm_required` without one; `stale_plan` for one that ran out, was used, or
        is about something else. Returns what was kept with it."""
        from ..switching import CONFIRM_MESSAGE, STALE_PLAN_MESSAGE
        plan_id = body.get("plan_id")
        if plan_id is None:
            raise DeckError(CONFIRM_MESSAGE, "confirm_required")
        with self.engine.lock:
            entry = self.engine.plans.pop(plan_id, None) if isinstance(plan_id, str) else None
        if not isinstance(entry, dict) or self.engine.clock() >= entry["expires"] or (
                entry.get("purpose"), entry.get("about")) != (action, about):
            raise DeckError(STALE_PLAN_MESSAGE, "stale_plan")
        return entry

    def _usable_here(self, key):
        """This Mac's usable row of a Claude Code or Codex account."""
        row = self.engine.store.account(key) if isinstance(key, str) else None
        if row is None or row["provider"] not in protocol.LINK_PROVIDERS or is_frozen(row):
            raise DeckError("That account no longer exists.", "not_found")
        return row

    def _linked_mac(self, ref):
        """The id of the Linked Mac that `ref` (mac_<6 hex>) names."""
        for peer in self.store.peers():
            if protocol.short_ref("mac", peer["mac"]) == ref:
                return peer["mac"]
        raise DeckError(words.GONE, "not_found")

    def _move_id(self, ref):
        """The id of the open move that `ref` (mv_<6 hex>) names."""
        for move in self.store.moves(open_only=True):
            if protocol.short_ref("mv", move["id"]) == ref:
                return move["id"]
        raise DeckError("That move is over.", "not_found")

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
        if self.role == "standalone" and not self.copied:
            self._told_the_end()
        if carrier is not None:
            self._threads_up()
            self._wake.set()
            self._kick.set()

    def _told_the_end(self):
        """The line in this Mac's own history that its link has ended (§6.8, §6.9), once: from `link_meta.left`, which
        the moves write at Unlink and when the Main Mac removed this Mac. `told` in it says the line is written."""
        left = self.store.meta("left")
        if not isinstance(left, dict) or left.get("told") or left.get("why") not in ("removed", "unlinked"):
            return
        main = left.get("main") if isinstance(left.get("main"), str) and left.get("main") else words.THE_MAIN
        self.engine.store.event("link", words.ended(left["why"], main))
        self.store.set_meta(left={**left, "told": True})

    def _open_link(self):
        """The carrier of this Mac's link, once its start is through: from the secrets item. Not on a copied Mac, nor
        with a newer item or missing keys; a joining Mac's carrier is pairing's."""
        if self.role == "standalone" or self.copied or self.newer or self._doc is None or not self._doc.carrier:
            return
        if self.role == "linked":
            self._stored_deck()
        doc = self._doc
        try:
            self.connect(self.open_carrier(doc.carrier, group=doc.group, member=doc.mac, token=doc.relay_token))
        except (DeckError, OSError, ValueError, KeyError) as exc:
            diagnostics.log("link.carrier_open_failed", lvl="warning", error=type(exc).__name__)
            self._renew = True

    def _stored_deck(self):
        """The deck a Linked Mac kept (link_meta `deck`, §3.1): shown after a start until a fresh one comes; it is not
        the current one before a ctl says so."""
        kept = self.store.meta("deck")
        if not isinstance(kept, dict) or self.deck is not None:
            return
        try:
            deck = json.loads(zlib.decompress(base64.b64decode(kept["payload"])).decode("utf-8"))
        except (KeyError, TypeError, ValueError, zlib.error) as exc:
            diagnostics.log("link.deck_unreadable", lvl="warning", error=type(exc).__name__)
            return
        if isinstance(deck, dict):
            self.deck, self.deck_heard = deck, kept.get("heard")

    def _reopen(self):
        """A new carrier for this Mac's link: after a wake, and for every try after an `auth` or `gone` error, so that a
        stale read position can't starve it (§4.10). It is the same link: the failures so far still count, so the pause
        goes on doubling and the state goes on saying what failed until a carrier answers (`_reached`)."""
        self._renew = False
        if self.role == "standalone" or self.copied:
            return
        doc = self.keyring.load()
        if doc is not None and doc.carrier:
            failed = self.failures, self.failing, self.last_error
            self.connect(self.open_carrier(doc.carrier, group=doc.group, member=doc.mac, token=doc.relay_token))
            self.failures, self.failing, self.last_error = failed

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
        its last wake, and its carrier's last failure of OFFLINE_HOT or longer); None when it can't tell yet.

        After such a gap the carrier's first answer holds what lay there meanwhile, which may be hours old, its Mac asleep
        since: a note in it counts only when it echoes a ctl this Mac sent after the gap. A note in a later answer was
        written since (the carrier keeps each Mac's newest note of a kind) and counts."""
        since = self._uptime() - protocol.OFFLINE_AFTER
        if self.present.get(mac, since) > since:
            return True
        return False if self.listening <= since and self.failing is None else None

    def _listen_anew(self):
        """A wake, or a carrier that answers again after OFFLINE_HOT or longer: silence counts from now (§0A A10 point
        11), and what the carrier's next answer holds may have lain there meanwhile (`there`)."""
        self.listening, self.listened, self.backlog = self._uptime(), {}, True

    def deck_is_current(self):
        """A Linked Mac: whether its deck is the newest the Main Mac sent, as a recent ctl of it says (§6.11). One that
        asks this in vain asks the Main Mac: its next ctl goes at once and says that it watches (§5.4), which is
        answered, and it waits on its carrier until it knows (`_asking`), no longer. Something here asks at every pass:
        so at rest it is one round trip a minute, each time the last answer is no longer recent. While none comes it
        asks again every PRESENCE_EVERY."""
        if self.role != "linked":
            return self.role == "main"
        if self._deck_current():
            return True
        now = self._uptime()
        if self.asked_at is None or now - self.asked_at >= protocol.PRESENCE_EVERY:
            self.asked_at = now
            self.send_soon()
        return False

    def _deck_current(self):
        return self.deck is not None and self.deck_number == self.deck_seq and self.recent(self.store.meta("main"))

    def _asking(self):
        """A Linked Mac that asked whether its deck is the current one, and doesn't know yet."""
        return self.role == "linked" and self.asked_at is not None and (
            self._uptime() - self.asked_at < protocol.WATCH_HOLD) and not self._deck_current()

    def refused(self, ref):
        """The Main Mac: whether the Mac that has the account `ref` says the provider refused a look at its sign-in in
        that Mac's own auth.json while its access token had more than an hour left (§0A A29 point 1): its own usable
        Codex row (`flags.refused`, accounts.py), or the `health` `refused` in the newest fresh holdings of the Linked
        Mac that has it. Never `dead`: nothing is retired, deleted, sent or brought back on its strength. What a
        removed Mac says doesn't count, nor anybody's but the one `speaker` names (§0A A35 point 6, A38 point 3)."""
        for row in self.engine.store.accounts():
            who = row["provider"], row["identity"]
            if row["provider"] not in protocol.LINK_PROVIDERS or protocol.account_ref(*who) != ref:
                continue
            if not is_frozen(row):
                return row["provider"] == "codex" and row["flags"].get("refused") is not None
            return any(one.get("health") == "refused" for one in self._holdings_of(self.speaker(who), who))
        return False

    def dead(self, ref):
        """The Main Mac: whether the Mac that has the account `ref` says itself that its sign-in no longer works (§5.1):
        its own usable row (Claude Code: health `needs_signin`; Codex: credential `reauth_required`; either without its
        vault record, `recordless`), or the `health` in
        the newest fresh holdings of the Linked Mac that has it. What a removed Mac says doesn't count, nor anybody's but
        the one `speaker` names (§0A A35 point 6, A38 point 3)."""
        for row in self.engine.store.accounts():
            who = row["provider"], row["identity"]
            if row["provider"] not in protocol.LINK_PROVIDERS or protocol.account_ref(*who) != ref:
                continue
            if not is_frozen(row):
                return row["credential_state"] == "reauth_required" or row["flags"].get("health") == "needs_signin" or (
                    self.recordless(row))
            return any(one["health"] == "needs_signin" for one in self._holdings_of(self.speaker(who), who))
        return False

    def recordless(self, row):
        """A usable row of this Mac (`v2`) whose vault record is missing: no sign-in is behind it, whatever its stored state
        says, so it is dead here, in the deck and in this Mac's holdings (P8-14; REVIEW-END-CODE F1: Stop Linking leaves
        such rows). A row of another kind keeps what it says: `v2-pending` is still being saved, `v1` and a frozen one
        have no record of their own. So does a row the moves name as `repairing`: the app here is signed in to that
        account, so the record is being put back from it (`Engine._repair_codex`, `mirror()`; §0A A40 point 1's
        exception, REVIEW-CODE-2 R2-6). Asked only of a row whose record is missing."""
        return row["owner"] == "v2" and not self.engine.vault.path(row["id"]).exists() and not self.moves_say(
            "repairing", False, row)

    def speaker(self, who):
        """The Linked Mac whose word says whether account `who` (provider, identity), frozen here, is refused or dead, and
        how its sign-in is in the deck (§0A A35 point 6, A38 point 3): the holder in its link row, only when the give at
        the row's epoch went to it (`_given_to`), as a lend or a delivery that this Mac's own moves have on record. A
        holder that only a claim named, or this Mac named at an epoch of no give (`info.named`), says nothing. Where the
        row names nobody, the Mac that the give at the row's epoch went to, the one that held the account when it became
        nobody's (`_holders` leaves the epoch as it is). None when nobody's word counts: a frozen row here says nothing."""
        link = self.store.account(*who)
        if link is None:
            return None
        if link["holder"] is not None:
            return link["holder"] if self._given_to(link["holder"], who, link["epoch"]) else None
        return next((mac for mac, said in list(self.said.items())
                     if any((one["provider"], one["identity"]) == who for one in said)
                     and self._given_to(mac, who, link["epoch"])), None)

    def _given_to(self, mac, who, epoch):
        """A give of account `who` (provider, identity) to Mac `mac` at exactly `epoch` is on record in this Mac's moves,
        a lend or a delivery that Mac may have taken, as the moves read one (`Moves._lent_to`, §0A A34 point 3). The
        answer is kept once no such move is open: no later move gets that epoch, and `dead` asks at every deck."""
        key = (mac, *who, epoch)
        given = self._gives.get(key)
        if given is None:
            states = {move["state"] for move in self.store.moves(peer=mac) if epoch >= 1 and (
                move["kind"], move["provider"], move["identity"], move["receiver"], move["epoch"]) in (
                    ("lend", *who, mac, epoch), ("deliver", *who, mac, epoch))}
            given = bool(states & {"sent", "took", "forgotten"})
            if not states & protocol.OPEN_STATES:      # a move still open may yet be declined: asked again then
                if len(self._gives) >= GIVES_KEPT:
                    self._gives.clear()
                self._gives[key] = given
        return given

    def _holdings_of(self, mac, who):
        """What the newest fresh holdings of Linked Mac `mac` say of account `who` (provider, identity), while it is a
        member: nothing of a removed Mac, nor of the Main Mac itself, nor of nobody (None)."""
        peer = self.store.peer(mac) if mac is not None else None
        if peer is None or peer["removed"] is not None:
            return []
        return [one for one in self.said.get(mac, []) if (one["provider"], one["identity"]) == who]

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

    def alerts_for(self, alerts):
        """{alert id: the id of the Mac that shows it as a notification}: the deck's `for` (§7.3). The Mac in use when the
        alert was new, kept for notify.EXPIRE; the Main Mac itself for an alert about what the Mac in use did; and the
        Main Mac's own again once that Mac went silent before it can have shown it (notify.Router.aim)."""
        me, now, names = self.store.meta("mac"), self.engine.clock(), self._names()
        heard = {peer["mac"]: peer["heard"] for peer in self.store.peers() if peer["heard"] is not None}
        in_use = self.mac_in_use()
        with self._lock:
            return self.router.aim(alerts, me, in_use, heard, now, names=names)

    def _main_silent(self, now):
        """A Linked Mac's own alerts are its own to show while the Main Mac is offline, and also once it was unheard for
        HEARD_FOR while this Mac was used within ACTIVE_HOLD: its word on who is in use is too old then (P5's report,
        section 5 point 1)."""
        if self._connection("linked", now)[0] == "offline":
            return True
        main = self.store.peer(self.store.meta("main") or "")
        heard, idle_s = (main or {}).get("heard"), idle.seconds_since_input()
        return heard is None or now - heard > protocol.HEARD_FOR and idle_s is not None and (
            idle_s <= protocol.ACTIVE_HOLD)

    def _tell_silence(self, now):
        """The alerts about a Mac that went quiet or can't speak with this one (§8.3), each once until it changes: on a
        Linked Mac that holds an account of the deck `link_down` after ALERT_MAIN_UNHEARD, or after ALERT_DESKTOP_UNHEARD
        when the Main Mac is a desktop and this Mac was awake and on its carrier for the last of it (`there`: after a
        night with the lid closed the Main Mac first gets its chance to answer); on the Main Mac `mac_quiet`
        for a Linked Mac that holds an account after ALERT_HOLDER_UNHEARD (AlertEngine.tell, as it is about another
        Mac); on both `version_gap` once per pair of versions when no protocol version is common (§4.8)."""
        name, main, holds = self.name(), self.store.meta("main"), {}
        if self.role == "main":
            for link in self.store.accounts():
                if link["holder"] is not None:
                    holds.setdefault(link["holder"], []).append(self.account_of(link["provider"], link["identity"])[1])
        for peer in self.store.peers():
            if self.role == "linked" and peer["mac"] != main:
                continue
            info, heard = peer["info"], peer["heard"]
            if protocol.common_version((protocol.PV_MIN, protocol.PV_MAX), (peer["pv_min"], peer["pv_max"])) is None:
                pair = [peer["app"] or "?", __version__]
                if info.get("gap_told") != pair:
                    self.store.note_peer(peer["mac"], gap_told=pair)
                    older = peer["pv_max"] < protocol.PV_MAX
                    self.alert("version_gap", mac=peer["name"] if older else name, old=pair[0] if older else pair[1],
                               other=name if older else peer["name"], new=pair[1] if older else pair[0])
            if heard is None or info.get("quiet_told") == heard:
                continue
            if self.role == "linked":
                held = [row["label"] for row, _active, _kept in self._held_here().values()]
                gone = now - heard >= protocol.ALERT_MAIN_UNHEARD or (
                    info.get("kind") == "desktop" and now - heard >= protocol.ALERT_DESKTOP_UNHEARD
                    and self.there(main) is False)
                if held and gone:
                    self.store.note_peer(peer["mac"], quiet_told=heard)
                    self.alert("link_down", main=peer["name"], me=name, names=held, age=now - heard)
                continue
            held = holds.get(peer["mac"])
            if held and now - heard >= protocol.ALERT_HOLDER_UNHEARD:
                self.store.note_peer(peer["mac"], quiet_told=heard)
                self.alert("mac_quiet", mac=peer["name"], days=int((now - heard) // 86400), names=held)

    def reading(self, main_id):
        """The Main Mac: the newest reading of an account by the Linked Mac that has it, or None (§4.5 `readings`). Only
        a holder that the give at the row's epoch went to has one here (§0A A38 point 3), also between two ctls in which
        a claim named another holder or epoch: what another holder reads is only shown (`shown_reading`)."""
        link = self.store.account_by_main_id(main_id)
        if link is None or link["holder"] is None or not self._given_to(
                link["holder"], (link["provider"], link["identity"]), link["epoch"]):
            return None
        return self.readings.get((link["holder"], main_id))

    def shown_reading(self, main_id):
        """The Main Mac: the newest reading of an account by the Linked Mac its link row names, or None, for this Mac's
        page, its alerts and the deck to have its usage, error and time, also where that Mac's word doesn't count
        (`speaker`; §0A A42 point 3). Nothing decides by it: no credential or health is taken from it, and T5 and T7 go
        by `reading`."""
        link = self.store.account_by_main_id(main_id)
        return None if link is None or link["holder"] is None else self.readings.get((link["holder"], main_id))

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
        self.fetched, self._from_backlog = len(items), self.backlog
        for item in sorted(items, key=lambda one: one.slot == "deck"):
            self._take_one(item)
        if not self._renew:                     # a wake meanwhile: the new carrier's first answer is the backlog
            self.backlog = False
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
        return (self._watching() or self._asking() or bool(self.store.moves(open_only=True))
                or self.store.meta("main") not in self.greeted
                or bool(self._open_requests()) or (idle_s is not None and idle_s <= protocol.ACTIVE_HOLD))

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
        if self.failures or self.failing is not None or self.last_error is not None:
            if self.failing is not None and self._uptime() - self.failing >= protocol.OFFLINE_HOT:
                self._listen_anew()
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
            if self.role == "main" and self.lending:
                self._lent()
            if self.role == "main" and self.removing:
                self._removed()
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
                    self.listened.setdefault(mac, number)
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

    def answer_removed(self, mac):
        """The moves decided a new move of a Mac that was removed here: it is told so (§6.9 M3). At once while that is
        news, REMOVED_ANSWERS times at most: its Unlink may wait for just this answer, and after UNLINK_WAIT it offers
        Unlink Anyway, which gives the sign-in on its way up (§0A A51). Else by the heartbeat, as a Mac that ignores
        its removal could make the Main Mac send for nothing (§0A A41 point 3)."""
        peer, times = self.store.peer(mac), self.answered_removed.get(mac, 0)
        if times < protocol.REMOVED_ANSWERS and self.engine.clock() - peer["removed"] <= protocol.REMOVED_SOON:
            self.answered_removed[mac] = times + 1
            self.owed.add(mac)
            self._kick.set()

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
        if safe_mode():                         # an honest sender never sends what the receiver drops (§4.3)
            protocol.check(slot, copy.deepcopy({**base, **payload}))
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
            "otk": moves.receive_key(), "presence": {"watching": self._watching() or self._asking(), "idle_s": _idle_s()},
            "kind": idle.mac_kind(), "moves": moves.offered(mac), "answers": moves.answers(mac), "holdings": []}
        if self.role == "main":
            before = self.decks.get(mac)
            payload.update(accounts=moves.accounts_for(mac), recall=moves.recalls(mac), removed=peer["removed"] is not None,
                           deck_seq=deck_number if deck_number is not None else before[1] if before else 0,
                           results=self._results_for(mac) if peer["removed"] is None else [])
        else:
            payload.update(holdings=self._holdings(), unlinked=self.unlinked, readings=self._readings(),
                           needs=max(0, int(self.needs or 0)), review=self._review(), requests=self._open_requests())
        return payload

    def _holdings(self):
        """`Moves.holdings`, where a usable row of this Mac whose vault record is missing says it needs a sign-in,
        whatever the row's stored state says (`recordless`, P8-14), unless the app here is signed in to that account
        (`Moves.repairing`, §0A A40 point 1): then `Moves.holdings` says it."""
        holdings = self.moves.holdings()
        gone = {(row["provider"], row["identity"]) for row in self.engine.store.accounts() if self.recordless(row)}
        return [{**one, "health": "needs_signin"} if (one["provider"], one["identity"]) in gone else one
                for one in holdings]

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
        self._run_asked()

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
        renamed = None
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
                if name is not None and self.role == "main" and not same_name(peer["name"], name):
                    renamed = peer["name"], name        # a new spelling of the same name is no news (§0A A34 point 6)
                if fresh:
                    store.raise_epoch_floor(note["floor"])
                    fields.update(otk=note["otk"], heard=self.engine.clock())
            store.update_peer(sender, **fields)
        if renamed is not None:                 # one of that Mac's lines (§0A A18 point 6, A34 points 2 and 6)
            self._line(sender, words.calls_itself(*renamed))
        self.pairing.on_note(header, note)
        if self.hellos.get(sender) != note["hello"]:
            self.hellos[sender] = note["hello"]         # the next ctl echoes it: a removed Mac hears of it so (§6.9 M3)
            if not removed:                             # a peer that started anew is answered at once, and gets a new
                self.unsent = True                      # deck; a removed one at the next heartbeat, so its new hellos
                self.decks.pop(sender, None)            # make no notes (§0A A34 point 7, A41 point 3)
                self._kick.set()
        if not fresh:
            return
        self.first.setdefault(sender, header.seq)
        self.greeted.add(sender)
        self.heard[sender] = now
        if not self._from_backlog or note["echo"]["ctl"] >= self.listened.get(sender, protocol.SEQ_MAX + 1):
            self.present[sender] = now
        if self.role == "main" and note["presence"]["watching"] and not removed:     # a removed Mac's isn't read: it
            self.watchers[sender] = now         # gets its ctl by the heartbeat only (§4.3 step 2, §0A A41 point 3)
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
            self._keep_readings(sender, note.get("readings", []))
            self.moves.on_holdings(sender, note["holdings"])
            self._requests(sender, note.get("requests", []))
        else:
            self.moves.on_accounts(note.get("accounts", []))
            self._results(sender, note.get("results", []))
            self.moves.on_recall(note.get("recall", []))
        self.engine.bump()

    def _keep_readings(self, sender, readings):
        """The Main Mac keeps the readings of a Linked Mac only for the accounts that the link rows say it holds, one
        for each row, and they go with the holding (§0A A34 point 4): with each ctl, of every Mac, what the rows don't
        give it goes. What a holder whose word doesn't count reads is kept to be shown (`shown_reading`); T5 and T7 go
        by `reading`, which never answers with it (§0A A38 point 3, A42 point 3)."""
        held = {(row["holder"], row["main_id"]) for row in self.store.accounts() if row["holder"] and row["main_id"]}
        kept = {key: one for key, one in self.readings.items() if key in held}
        kept.update({(sender, one["main_id"]): one for one in readings if (sender, one["main_id"]) in held})
        self.readings = kept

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
        """The last ctl of a Mac that left (§6.8): `info.goodbye` in the transaction that accepts it, then Moves.left.
        One whose number was taken already, as when the carrier brings it again, is dropped as any old note: nothing of
        it is done again (§0A A34 point 6)."""
        mac = peer["mac"]
        with self.store.transaction():
            if not self.store.accept_seq(mac, "ctl", seq):
                raise protocol.ProtocolError("an old note", code="seq")
            if peer["removed"] is None:
                self.store.update_peer(mac, info={**self.store.peer(mac)["info"], "goodbye": {
                    name: note[name] for name in ("answers", "holdings")}})
        self._moves_call("left", mac, note["holdings"], note["answers"])
        self.engine.bump()

    def moves_say(self, name, otherwise, *args, **keys):
        """What Moves says when asked `name` (codex_held, silent) for the deck; `otherwise` where the moves can't say,
        as with the rig's stand-ins for them, which make no rows."""
        try:
            return getattr(self.moves, name)(*args, **keys)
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
        """A sign-in just made here (Add, Sign In Again): cli_accounts.py, accounts.py and switch_codex.py call this
        through core.placing_link, on a Linked Mac and on the Main Mac too (its own Add of a lent account, §0A A11 point
        7), and Moves.deliver decides (§6.5). It is saved here, {"kept": <id>} (None: it wasn't new), or it waits sealed
        or was put away, {"move": <id>, "message": <text>}. `discard` is the caller's clean-up of the sign-in folder; it
        is called once the sign-in is stored."""
        return self.moves.deliver(provider, record, discard=discard)

    def giving(self):
        """The accounts, (provider, identity), whose open move has this Mac as its giver; a delivery or a retire that
        only waits beside an open move doesn't count (LinkStore.open_move). Engine.targets reads none of them."""
        found = set()
        for move in self.store.moves(open_only=True):
            key = move["provider"], move["identity"]
            if move["side"] == "giver" and key not in found and (self.store.open_move(*key) or {}).get("side") == "giver":
                found.add(key)
        return found

    def frozen_live(self, live):
        """The mirror found a login in Claude Code whose account is frozen here (§6.1 rule 3). An old login this Mac
        gave away or put away is replaced (Moves.ghost), also on a Mac without a link, where one can come after the end
        of a link (reports/P3.md, "For P4 and P8: names"). Any other was made by hand (§7.4): adopted while linked, left
        alone as in 2.3 on a Mac on its own. On a copy it is judged by its fingerprint (Moves.turned_up, §0A A12 point
        1; reports/P3-copied.md ask 8): one that came along goes out again, one made here is this Mac's own."""
        if self.copied:
            self.moves.turned_up("claude_cli", live)
            return
        if self.moves.ghost(live) or self.role == "standalone":
            return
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
            self.watch_since = now
            self.send_soon()

    def pending(self):
        """True while a move of this Mac is in `freezing` or `taking`: /_health's `pending`, which install.sh waits on
        before it counts accounts (§3.7). Standalone: False."""
        return any(move["state"] in ("freezing", "taking") for move in self.store.moves(open_only=True))

    def in_use(self):
        """True when this Mac is the Mac in use (§7.3): on the Main Mac by `mac_in_use`, on a Linked Mac by the deck's
        `in_use`, or while its Main Mac is silent (`_main_silent`). Standalone: True."""
        me = self.store.meta("mac")
        if self.role == "main":
            return self.mac_in_use() == me
        if self.role == "linked":
            return self._main_silent(self.engine.clock()) or (self.deck or {}).get("in_use") == me
        return True

    def notifier_alerts(self, alerts):
        """The alerts this Mac may show as notifications (§7.3), given to the notifier in place of the state's: each
        alert is shown on one Mac, the one in use when it was raised, and what another Mac did always at the Main Mac
        (§0A A18 point 4). A Linked Mac shows its own critical ones always, its others while it is in use or its Main
        Mac is silent, and the deck's alerts meant for it, as lk_al_<n>, which stands in no state. Each says which Mac
        it is about where that isn't plain (alerts.of_mac). Standalone: `alerts`, as they are."""
        if self.role == "standalone":
            return alerts
        from .. import alerts as alerts_module, notify
        now, me, names = self.engine.clock(), self.store.meta("mac"), self._names()
        everyone = sorted(set(names.values()))
        if self.role == "main":
            heard = {peer["mac"]: peer["heard"] for peer in self.store.peers() if peer["heard"] is not None}
            in_use = self.mac_in_use()
            with self._lock:
                shown = self.router.main(alerts, me, in_use, heard, now, names=names)
            return [alerts_module.of_mac(alert, names[me], everyone) for alert in shown]
        silent, deck = self._main_silent(now), self.deck if isinstance(self.deck, dict) else None
        with self._lock:
            shown = self.router.linked(alerts, deck, self.deck_heard if self.deck_heard is not None else now, me, now,
                                       offline=silent)
        main = names.get(self.store.meta("main"), words.THE_MAIN)
        return [alerts_module.of_mac(alert, main if alert["id"].startswith(notify.THEIRS) else names[me], everyone)
                for alert in shown]

    def reachable(self, within=protocol.REACHABLE_WITHIN):
        """True when the Main Mac was heard within `within` seconds (a Linked Mac's automatic returns, §6.4; the
        99 % rule, §6.6). Standalone: False: there is no Main Mac to reach."""
        main = self.store.peer(self.store.meta("main") or "") if self.role == "linked" else None
        return main is not None and main["heard"] is not None and self.engine.clock() - main["heard"] <= within

    def swap_needed(self, provider, leave):
        """A Linked Mac's auto-switch says that its borrowed account of `provider` has to be left and nothing here can
        take over (§6.6, §7.1). `leave` says why: cli_policy's "login", "out" or "threshold". Sends link-borrow with
        swap_for, at most once a minute while the need lasts. Only a Linked Mac calls it.

        While none can come (the Main Mac can't be reached, has none to give, or the last swap came to nothing within
        SWAP_EVERY) the owner is told after SWAP_GRACE: the alert `swap_blocked` and the notice `keeping`, once more
        when the account starts to cost money (cli_auto.SwapNeed, cli_auto.pays)."""
        if self.role != "linked":
            return
        from .. import cli_auto
        engine, now = self.engine, self.engine.clock()
        row = engine.store.find(provider, engine.active_identity.get(provider))
        if row is None or is_frozen(row):
            return
        main = self.main_name() or words.THE_MAIN
        offline = self._connection("linked", now)[0] not in ("ok", "slowed")
        lend = ((self.deck or {}).get("lend") or {}).get(provider) or {}
        swap_for = (self.store.account(provider, row["identity"]) or {}).get("main_id")     # its id there
        with self._lock:
            refused, said = self.swap_refused.get(provider, (None, None))
            ttl, up = self._ttl(), self._uptime()
            trying = any(one.get("swap") == provider and one["result"] is None and up - one["at"] <= ttl
                         for one in self.requests.values())
        me = self.store.meta("mac")
        trying = trying or any(move["provider"] == provider and move["receiver"] == me
                               for move in self.store.moves(open_only=True))
        recent = refused is not None and 0 <= now - refused < cli_auto.SWAP_EVERY
        can = (not offline and not recent and self._remote_ok() and lend.get("pick") is not None
               and swap_for is not None)
        pays = cli_auto.pays(engine, provider, leave)
        need = self.swapping.setdefault(provider, cli_auto.SwapNeed())
        was = need.keeping(now)
        ask, tell = need.look(now, row["id"], can=can, trying=trying, pays=pays)
        reachable = not offline and not (recent and said is None)
        why = said if recent and said else lend.get("why")
        self.keeping[provider] = {"account": row["id"], "label": row["label"], "why": why, "reachable": reachable,
                                  "leave": leave, "pays": pays}
        if ask:
            self.moves_say("asked", None, provider, by_itself=True)
            try:
                self._ask("link-borrow", {"provider": provider, "swap_for": swap_for}, swap=provider)
            except DeckError:               # too many open requests: the next tick asks again
                pass
        if tell:
            self.alert("swap_blocked", account=row["id"], provider=provider, label=row["label"], main=main, leave=leave,
                       reachable=reachable, why=why, pays=pays)
        if tell or was != need.keeping(now):
            engine.bump()


CARRIER_KINDS = ("relay", "folder")


def _one_each(notices):
    """`link.notice` with at most one of a kind for each app and account, and of `unusable` one for each Mac they are
    about and of `claimed` one for each Mac and kind, put away or not (§8.1, §0A A38): the first of each stays, in the
    order given."""
    kept, seen = [], set()
    for notice in notices:
        args = notice["args"]
        about = (args.get("from"), args.get("to")) if notice["kind"] == "unusable" else (
            args.get("mac"), args.get("away") is not False) if notice["kind"] == "claimed" else None
        key = (notice["kind"], notice["provider"], notice["account"], about)
        if key not in seen:
            seen.add(key)
            kept.append(notice)
    return kept


def _outcomes(rows):
    """What a merge plan decides, row by row: (account, app, outcome). Its texts change with each session."""
    return [(row.get("account"), row.get("provider"), row.get("outcome")) for row in rows or () if isinstance(row, dict)]


def _outcome(result):
    """What a request's result says, as the local answer would (§5.3 point 4): its body, or its DeckError with the fresh
    plan (`confirm_required`, `needs_reconfirm`) and `retry_after` it carries."""
    body = result.get("body") if isinstance(result.get("body"), dict) else {}
    if result["ok"]:
        return body
    wait = body.get("retry_after")
    raise DeckError(result.get("error") or words.failed_there(words.THE_MAIN), result.get("code") or "invalid",
                    wait if isinstance(wait, (int, float)) and not isinstance(wait, bool) else None,
                    plan=body.get("plan") if isinstance(body.get("plan"), dict) else None)


def _alert_number(alert_id):
    """The number of the alert that `alert_id` names, read as Store.update_alert reads it (core._ALERT_ID: `al_` and
    ASCII digits without a leading zero, §0A A34 point 1); None when it names none."""
    match = core._ALERT_ID.fullmatch(alert_id) if isinstance(alert_id, str) else None
    return int(match.group(1)) if match else None


def _sizes(result):
    """(compressed, plain) bytes of a result as JSON: what it adds to a note."""
    plain = json.dumps(result, separators=(",", ":"), allow_nan=False, default=str).encode("utf-8")
    return len(zlib.compress(plain, 6)), len(plain)


def _between_macs(move):
    """Whether an open move takes a sign-in from one Mac to another, as `link.moves` and the places show it. The Main
    Mac's own Add of an account another Mac has is a delivery to itself, decided where the account is (§0A A24 point
    3): that Mac still has it meanwhile."""
    return move is not None and move["kind"] in protocol.MOVE_KINDS and move["giver"] != move["receiver"]


def _connection_block(state, text, heard_at, carrier):
    return {"state": state, "text": text, "level": words.CONNECTION_LEVELS[state], "heard_at": heard_at,
            "carrier": carrier}


def _mac_entry(mac, name, role, *, this, kind, version, state, heard_at, now, in_use, needs=None, holds=(),
               unusable=(), review=False, actions=()):
    """One entry of `link.macs` (§8.1)."""
    heard = None if heard_at is None else max(0.0, now - heard_at)
    return {"ref": protocol.short_ref("mac", mac), "name": name, "role": role, "this": this,
            "kind": kind if kind in protocol.MAC_KINDS else None, "version": version, "state": state,
            "heard_at": None if this else heard_at, "in_use": bool(in_use), "needs": needs, "holds": list(holds),
            "unusable": list(unusable), "review": bool(review), "actions": list(actions),
            "text": words.mac(name, this=this, state=state, heard=heard, older=_older(version, __version__))}


def _older(version, other):
    """Whether AccountDeck `version` is older than `other` (both "2.4.0"-like); False when either can't be read."""
    def parts(text):
        try:
            return tuple(int(part) for part in str(text).split("."))
        except ValueError:
            return None
    mine, theirs = parts(version), parts(other)
    return mine is not None and theirs is not None and mine < theirs


def _gap(mac, version, me):
    """The words of link_update between `mac` (running `version`) and this Mac: the older of the two is named."""
    if _older(version, __version__):
        return words.update_gap(mac, version or "?", me, __version__)
    return words.update_gap(me, __version__, mac, version or "?")


def _banner(kind, title, message, actions=(), provider=None, link=None):
    """A banner as engine.banner makes it (§8.3)."""
    return {"kind": kind, "title": title, "message": message, "actions": list(actions), "provider": provider,
            "link": link}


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
