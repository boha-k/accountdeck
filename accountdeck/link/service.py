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

import os
import socket
import subprocess
import threading

from .. import core, diagnostics
from ..config import LOCAL_SETTINGS, SafetyViolation, safe_mode
from ..core import DeckError, is_frozen
from ..platform import idle, keychain
from ..platform.keychain import KeychainError
from . import keyring as keyring_module, protocol, words
from .keyring import Keyring, NewerItem, NoteCounter, came_along
from .moves import Moves
from .pairing import Pairing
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
        """Starts the link's threads (`ad2-link` for the carrier, `ad2-link-act` for remote actions) when this Mac is
        linked and owns the sign-ins; never in read-only mode (§7.1). Standalone: nothing to start."""

    def stop(self):
        """Stops the link's threads; returns once they have ended. Standalone: nothing to stop."""
        carrier, self.carrier = self.carrier, None
        if carrier is not None:
            carrier.close()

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
        closed and a new one opened (§4.10). Standalone: nothing."""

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
        count of the Main Mac's view (needs.join over the deck's list), so that the picker and the view agree."""
        for mac in state["link"]["macs"]:
            if mac["this"]:
                mac["needs"] = state["needs"]["count"]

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
        token, None for a folder. Tests answer with a MemoryCarrier here."""
        raise NotImplementedError("LinkService.open_carrier: P4")

    def connect(self, carrier):
        """Makes `carrier` the one in use, or none with None: the link thread (started when it is not running) fetches
        from it, the one before is closed, and `role` and the keys are read again. It never waits for the link thread,
        which calls it too. Pairing calls it when the Main Mac is set up or its relay is set up again, when a join
        starts (as the invite's member, still standalone), when one ends and when it is done (as this Mac, linked)."""
        raise NotImplementedError("LinkService.connect: P4")

    def raise_ledger(self):
        """The keychain's half of a durable step, after its commit and before any note tells of it (§3.4, §6.1). A step
        of Moves has raised `ledger` in its own transaction (LinkStore.bump_ledger); pairing's have not, so it is raised
        here first when `Keyring.settled(store)` says that the two agree. Then `Keyring.record(store)`, whose
        KeychainError goes to the caller. While `settled` is False no note leaves this Mac. Then the disk keeps it all
        (`barrier`), and `link-sync` has the database's number (§0A A19)."""
        if self.keyring.settled(self.store):
            self.store.bump_ledger()
        self.keyring.record(self.store)
        self.barrier()

    def barrier(self):
        """The disk has everything before a note tells of it (§6.1): core.full_sync on the data folder."""
        core.full_sync(self.engine.paths.data_dir)

    def send_soon(self):
        """This Mac's ctl changed (a move, an answer, a request, a Mac added): the link thread builds and sends every
        peer's now instead of at its next turn. Returns at once; safe under the account locks."""
        raise NotImplementedError("LinkService.send_soon: P4")

    def fresh(self, mac):
        """True once a fresh note has come from `mac` since this start (§6.11): one that echoes this service's `hello`.
        Until then nothing that Mac sends is acted on, and no move with it starts. Standalone: False."""
        return False

    def alert(self, window, *, account=None, **args):
        """Raises an alert of kind `link`. `window` says which one (§8.3's list, "moved_here" to "put_away"), `account`
        is this Mac's row id or None, and `args` fill in the words, which are words.py's."""
        raise NotImplementedError("LinkService.alert: P4")

    # ---- what the rest of the app asks ----
    def deck_refs(self):
        """Every `link.ref` and `claude_ref` of the deck (protocol.account_ref): the accounts whose limit resets are the
        Main Mac's to use (resets.py, §7.1). Standalone, and before the first deck: none."""
        return set()

    def deliver(self, provider, record, *, discard):
        """A sign-in just made on a Linked Mac (Add, Sign In Again): cli_accounts.py, accounts.py and switch_codex.py
        call this when `role` is "linked", and Moves.deliver decides (§6.5). It goes to the Main Mac, {"move": <id>}, or
        it replaces this Mac's own copy of an account held here, {"kept": True}. `discard` is the caller's clean-up of
        the sign-in folder; it is called once the sign-in is stored."""
        raise NotImplementedError("LinkService.deliver: P4")

    def frozen_live(self, live):
        """The mirror found a login in Claude Code whose account is frozen here (§6.1 rule 3). An old login this Mac
        gave away or put away is replaced (Moves.ghost); any other was made by hand (§7.4). Standalone: nothing, and the
        login is left alone as in 2.3."""

    def watched(self, visible):
        """The page polled /api/state (`visible`: with visible=1) or the menu opened (§5.4). Standalone: nothing."""

    def pending(self):
        """True while a move of this Mac is in `freezing` or `taking`: /_health's `pending`, which install.sh waits on
        before it counts accounts (§3.7). Standalone: False."""
        return False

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
        return False

    def swap_needed(self, provider, leave):
        """A Linked Mac's auto-switch says that its borrowed account of `provider` has to be left and nothing here can
        take over (§6.6, §7.1). `leave` says why: cli_policy's "login", "out" or "threshold". Sends link-borrow with
        swap_for, at most once a minute while the need lasts. Only a Linked Mac calls it."""
        raise NotImplementedError("LinkService.swap_needed: P4")


def _waits(mark):
    """Whether the mark of an account another Mac brought (`flags.brought`) says that it waits for the owner: nobody
    accepted it yet (§3.1, §0A A21 point 1)."""
    return isinstance(mark, dict) and not mark.get("accepted")
