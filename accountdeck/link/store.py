"""The link's own tables (SPEC §3.1) and LinkStore, their accessors over the engine's Store.

The tables live inside schema 2 beside the others: `Store._migrate` creates them as it creates Antigravity's table,
after a backup of a database that holds data, in one transaction that changes no other table. Older builds read only
their own tables, so none of these rows can reach them, and nothing here is a sign-in. Their names and columns are
frozen once 2.4 is released.

What each column holds:
- link_meta: one row per key of protocol.META_KEYS; `v` is JSON. group (32 hex), role ("main" | "linked"), mac (this
  Mac), name, main (the Main Mac's id), carrier ({"kind": "relay", "url": "https://<host>"} or {"kind": "folder",
  "path": <abs path>}; never a secret), status (protocol.STATUSES), created. Three ints that only go up: ledger (the
  steps taken, which tell a data folder put back from a copy, §6.11), epoch_floor (the highest epoch known, §6.1) and
  seq_block (the highest note number that may be used, §4.3). The first two stay when a link ends. On a Linked Mac deck
  {"heard", "payload"}, the last one, and merge {"state", "outcomes"} (§7.4). left {"why", "main", "at"}: what a Mac
  that is not linked any more still says about it. copied {"mac", "at", "hw", "cleaned", "live", "decided"}: this data
  folder came from another Mac, and the owner has not decided yet (§6.11); resume {<app>: <account id>}: the sign-ins
  that go back into Claude Code and Codex after they decided. It outlives the link too. codex_seen [[pid, start]]: on
  the Main Mac the Codex processes of its last look (§6.10).
- link_peers: each Mac this one exchanges notes with (on the Main Mac every Linked Mac, on a Linked Mac the Main
  Mac). x25519 and ed25519 are 32-byte public keys; removed marks Remove This Mac or Unlink (the row stays as a
  tombstone, so its id is never used again); seq_in {"ctl", "deck", "welcome", "join": highest seq accepted}; seq_echo
  the highest of our seqs it says it accepted; heard our clock when a fresh note from it last came (display and
  timing); otk {"id", "pub"} its current one-time receive key; info: §3.1 lists its keys. A step that changes info
  merges its keys into it.
- link_accounts: every claude_cli or codex account with link history. main_id is its row id on the Main Mac; holder
  the Mac holding the usable sign-in (NULL: nobody); epoch orders its moves (§6.1); status protocol.ACCOUNT_STATUSES;
  keep is Keep It Here and idle_s the awake seconds without a session (holder side); recall when the Main Mac asked
  for it back; back why it is to leave this Mac once no session uses it, and resume that it goes back into Claude Code
  (§6.4). Holder and epoch change only when a move closes or in a step without one, never while a move is open: the
  ledger item is worked out from them (keyring.py).
- link_moves: every move this Mac took part in; side is this Mac's. reason is a protocol.MOVE_REASONS code;
  fingerprint the carried sign-in's provider fingerprint, and spent a JSON list of those that were used up before it:
  the one which sealing fresh renewed and the record's older generations (§6.1 rule 3; never a token); otk the receiver
  key id used; swap_for, on a lend, the account it replaces. A closed move is kept DECIDED_DAYS: a move id is decided
  once.
"""
from __future__ import annotations

from contextlib import contextmanager
import json

from ..core import _JSON_COLUMNS, _UPDATABLE, OWNERS, _encode
from . import protocol

LINK_TABLES = ("link_meta", "link_peers", "link_accounts", "link_moves")
_DDL = {
    "link_meta": "CREATE TABLE IF NOT EXISTS link_meta(k TEXT PRIMARY KEY, v TEXT NOT NULL)",
    "link_peers": """CREATE TABLE IF NOT EXISTS link_peers(mac TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL,
  x25519 BLOB NOT NULL, ed25519 BLOB NOT NULL, pv_min INTEGER NOT NULL, pv_max INTEGER NOT NULL, app TEXT,
  added REAL NOT NULL, removed REAL, seq_in TEXT NOT NULL DEFAULT '{}', seq_echo INTEGER NOT NULL DEFAULT 0,
  heard REAL, otk TEXT, info TEXT NOT NULL DEFAULT '{}')""",
    "link_accounts": """CREATE TABLE IF NOT EXISTS link_accounts(provider TEXT NOT NULL, identity TEXT NOT NULL,
  main_id TEXT, holder TEXT, epoch INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, keep INTEGER NOT NULL DEFAULT 0,
  recall REAL, idle_s REAL NOT NULL DEFAULT 0, back TEXT, resume INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL,
  PRIMARY KEY(provider, identity))""",
    "link_moves": """CREATE TABLE IF NOT EXISTS link_moves(id TEXT PRIMARY KEY, kind TEXT NOT NULL,
  provider TEXT NOT NULL, identity TEXT NOT NULL, main_id TEXT, giver TEXT NOT NULL, receiver TEXT NOT NULL,
  epoch INTEGER NOT NULL, side TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, fingerprint TEXT, spent TEXT,
  otk TEXT, swap_for TEXT, created REAL NOT NULL, updated REAL NOT NULL, closed REAL)""",
}
LINK_SCHEMA = tuple((name, _DDL[name]) for name in LINK_TABLES)      # what Store._migrate creates, in order

_PEER_COLUMNS = ("mac", "name", "role", "x25519", "ed25519", "pv_min", "pv_max", "app", "added", "removed", "seq_in",
                 "seq_echo", "heard", "otk", "info")
_PEER_JSON = ("seq_in", "otk", "info")
_PEER_UPDATABLE = frozenset({"name", "pv_min", "pv_max", "app", "removed", "seq_echo", "heard", "otk", "info"})
_ACCOUNT_COLUMNS = ("provider", "identity", "main_id", "holder", "epoch", "status", "keep", "recall", "idle_s", "back",
                    "resume", "updated")
_ACCOUNT_SETTABLE = frozenset(_ACCOUNT_COLUMNS) - {"provider", "identity", "updated"}
_ACCOUNT_FLAGS = ("keep", "resume")             # stored as 0 or 1
_MOVE_COLUMNS = ("id", "kind", "provider", "identity", "main_id", "giver", "receiver", "epoch", "side", "state",
                 "reason", "fingerprint", "spent", "otk", "swap_for", "created", "updated", "closed")
_HISTORY = ("snapshots", "readings", "refills", "generations", "alerts")    # what Store.remove deletes with an account
_DAY = 86400.0
# Two kinds of move may stay in `freezing` beside the account's open one, because neither touches the account's record
# here (§6.1): a delivery that waits for it, and the retire of a login typed by hand for an account that is elsewhere.
TYPED = "held_elsewhere"                        # the reason such a retire has from the start, and no other one
_WAITS = f"(state='freezing' AND (kind='deliver' OR kind='retire' AND reason IS '{TYPED}'))"


def _spent(value):
    """`spent` as a list of fingerprints: one, several or none were given."""
    return [value] if isinstance(value, str) else list(value or ())


def _move(row):
    return {**dict(row), "spent": json.loads(row["spent"]) if row["spent"] else []}


def _peer(row):
    peer = dict(row)
    for name in _PEER_JSON:
        peer[name] = json.loads(peer[name]) if peer[name] else None
    peer["seq_in"], peer["info"] = peer["seq_in"] or {}, peer["info"] or {}
    peer["x25519"], peer["ed25519"] = bytes(peer["x25519"]), bytes(peer["ed25519"])
    return peer


def _link_account(row):
    account = dict(row)
    for name in _ACCOUNT_FLAGS:
        account[name] = bool(account[name])
    return account


class LinkStore:
    """The link's rows over the engine's Store: its connection and its lock, so a link write never interleaves with an
    account write and `transaction` can put both in one commit (a note's effects with its seq, §4.3; a take's owner,
    holder and state, §6.3 R5). Each writer commits by itself, or joins the transaction around it."""

    def __init__(self, store):
        self.store, self.lock, self.clock = store, store.lock, store.clock

    @property
    def db(self):
        return self.store.db

    @contextmanager
    def transaction(self):
        """One commit around several writes; LinkStore's writers inside it join it, and an inner `transaction` joins
        the outer one. Store's own writers commit on their own and would end it early: change an account row inside
        it with `update_account` (doing otherwise raises at the end, as the writes are no longer one commit)."""
        with self.lock:
            if self.db.in_transaction:
                yield self
                return
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self
                if not self.db.in_transaction:
                    raise RuntimeError("A Store writer committed inside LinkStore.transaction(): the writes after it "
                                       "were not one commit.")
                self.db.commit()
            except BaseException:
                if self.db.in_transaction:
                    self.db.rollback()
                raise

    def _write(self, sql, params=()):
        with self.lock:
            inside = self.db.in_transaction
            try:
                cursor = self.db.execute(sql, params)
                if not inside:
                    self.db.commit()
            except BaseException:
                if not inside and self.db.in_transaction:
                    self.db.rollback()
                raise
            return cursor

    def _rows(self, sql, params=()):
        with self.lock:
            return self.db.execute(sql, params).fetchall()

    # ---- link_meta ----
    def meta(self, key, default=None):
        if key not in protocol.META_KEYS:
            raise ValueError(f"Unknown link_meta key {key!r}")
        rows = self._rows("SELECT v FROM link_meta WHERE k=?", (key,))
        return json.loads(rows[0]["v"]) if rows else default

    def all_meta(self):
        return {row["k"]: json.loads(row["v"]) for row in self._rows("SELECT k, v FROM link_meta")}

    def set_meta(self, **values):
        """Writes the given keys (protocol.META_KEYS) in one commit. A value of None deletes its key."""
        unknown = set(values) - set(protocol.META_KEYS)
        if unknown:
            raise ValueError(f"Unknown link_meta keys {sorted(unknown)}")
        if "role" in values and values["role"] not in (None, *protocol.PEER_ROLES):
            raise ValueError(f"Invalid link role {values['role']!r}")
        if "status" in values and values["status"] not in (None, *protocol.STATUSES):
            raise ValueError(f"Invalid link status {values['status']!r}")
        with self.transaction():
            for key, value in values.items():
                if value is None:
                    self._write("DELETE FROM link_meta WHERE k=?", (key,))
                else:
                    self._write("INSERT OR REPLACE INTO link_meta VALUES(?, ?)", (key, json.dumps(value)))

    def role(self):
        """"main" or "linked" while linked; "standalone" otherwise (`forget_link` takes the role away)."""
        return self.meta("role") or "standalone"

    def ledger(self):
        return int(self.meta("ledger", 0))

    def bump_ledger(self):
        """Raises the ledger by one, after a durable step of a move (§6.1); returns the new value. The caller writes
        it to the keychain item only after this commits (§3.4)."""
        with self.transaction():
            value = self.ledger() + 1
            self.set_meta(ledger=value)
        return value

    def behind(self, mark):
        """True when the keychain's ledger `mark` is above this database's: the database is older than the keychain
        item, as after a restore (§6.11), and this Mac puts its accounts right before it uses any of them."""
        return isinstance(mark, int) and not isinstance(mark, bool) and mark > self.ledger()

    def epoch_floor(self):
        """The highest epoch this Mac has used or heard (§6.1)."""
        return int(self.meta("epoch_floor", 0))

    def raise_epoch_floor(self, value):
        """Raises the floor to `value`, as heard from a peer; it only ever goes up. Returns what is stored."""
        with self.transaction():
            floor = self.epoch_floor()
            if value > floor:
                floor = int(value)
                self.set_meta(epoch_floor=floor)
        return floor

    def next_epoch(self):
        """The epoch of a new move or adoption: above every one this Mac knows, and the new floor. Call it inside the
        transaction that uses it, so that both are stored or neither."""
        with self.transaction():
            return self.raise_epoch_floor(self.epoch_floor() + 1)

    def seq_block(self):
        return int(self.meta("seq_block", 0))

    def raise_seq_block(self, value):
        """Stores the highest seq the note counter may reach, which the keychain item already holds (it is written
        first, §4.3); it only ever goes up. Returns what is stored."""
        with self.transaction():
            value = max(int(value), self.seq_block())
            self.set_meta(seq_block=value)
        return value

    # ---- link_peers ----
    def peers(self, *, removed=False):
        """Every peer in the order they were added; with `removed`, the tombstones too."""
        where = "" if removed else " WHERE removed IS NULL"
        return [_peer(row) for row in self._rows(
            "SELECT " + ", ".join(_PEER_COLUMNS) + " FROM link_peers" + where + " ORDER BY added, rowid")]

    def peer(self, mac):
        """The peer `mac`, a tombstone included (check `removed`), or None."""
        rows = self._rows("SELECT " + ", ".join(_PEER_COLUMNS) + " FROM link_peers WHERE mac=?", (mac,))
        return _peer(rows[0]) if rows else None

    def add_peer(self, mac, *, name, role, x25519, ed25519, pv_min, pv_max, app=None, added=None):
        """A new peer, or the same one again (a repeated pairing note): then only its name, versions and app change.
        A different key under a known id, or a removed id, is refused: ids are never reused, and a removed Mac stays
        removed."""
        if protocol.HEX32.fullmatch(mac or "") is None or role not in protocol.PEER_ROLES:
            raise ValueError("A peer needs a 32-hex Mac id and the role 'main' or 'linked'.")
        x25519, ed25519 = bytes(x25519), bytes(ed25519)
        if len(x25519) != 32 or len(ed25519) != 32:
            raise ValueError("A peer's public keys are 32 bytes each.")
        with self.transaction():
            known = self.peer(mac)
            if known is None:
                self._write("INSERT INTO link_peers(mac, name, role, x25519, ed25519, pv_min, pv_max, app, added) "
                            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (mac, name, role, x25519, ed25519, pv_min, pv_max, app,
                             self.clock() if added is None else added))
                return
            if known["removed"] is not None or (known["x25519"], known["ed25519"], known["role"]) != (x25519, ed25519,
                                                                                                       role):
                raise ValueError("That Mac id is already used by another or a removed Mac.")
            self.update_peer(mac, name=name, pv_min=pv_min, pv_max=pv_max, app=app)

    def update_peer(self, mac, **fields):
        """Changes a peer's columns other than its id, role and keys; seq_in through `accept_seq` only."""
        if not fields or not set(fields) <= _PEER_UPDATABLE:
            raise ValueError("Invalid peer update")
        values = [_encode(value) if name in _PEER_JSON else value for name, value in fields.items()]
        self._write("UPDATE link_peers SET " + ", ".join(name + "=?" for name in fields) + " WHERE mac=?",
                    (*values, mac))

    def note_peer(self, mac, **keys):
        """Changes these keys of a peer's `info` and leaves the others; None takes a key out."""
        with self.transaction():
            peer = self.peer(mac)
            if peer is not None:
                info = {**peer["info"], **keys}
                self.update_peer(mac, info={key: value for key, value in info.items() if value is not None})

    def accept_seq(self, mac, slot, seq):
        """True, storing it, when `seq` is above the highest seq accepted from peer `mac` in `slot`: the replay check
        of §4.3. False for a repeated or older note, for a number no Mac reaches, and for an unknown peer. A removed
        peer is heard until its relay member is gone (`info.gone`): it still has to say that it knows. Of its notes the
        caller uses only `hello`, `echo` and `unlinked` (§6.9 M3). Call it inside the transaction that applies the note,
        so the seq and the note's effects commit together; moves and answers come after it (Moves.on_moves)."""
        if slot not in protocol.SLOTS or not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise ValueError("Invalid slot or seq")
        with self.transaction():
            peer = self.peer(mac)
            if peer is None or "gone" in peer["info"] or not (
                    peer["seq_in"].get(slot, 0) < seq <= protocol.SEQ_MAX):
                return False
            self._write("UPDATE link_peers SET seq_in=? WHERE mac=?", (_encode({**peer["seq_in"], slot: seq}), mac))
            return True

    def remove_peer(self, mac, at=None):
        """Marks a peer removed (Remove This Mac, Unlink); the row stays, so its id stays refused."""
        self._write("UPDATE link_peers SET removed=? WHERE mac=? AND removed IS NULL",
                    (self.clock() if at is None else at, mac))

    # ---- link_accounts ----
    def accounts(self):
        return [_link_account(row) for row in self._rows(
            "SELECT " + ", ".join(_ACCOUNT_COLUMNS) + " FROM link_accounts ORDER BY provider, identity")]

    def account(self, provider, identity):
        rows = self._rows("SELECT " + ", ".join(_ACCOUNT_COLUMNS) + " FROM link_accounts WHERE provider=? AND "
                          "identity=?", (provider, identity))
        return _link_account(rows[0]) if rows else None

    def account_by_main_id(self, main_id):
        rows = self._rows("SELECT " + ", ".join(_ACCOUNT_COLUMNS) + " FROM link_accounts WHERE main_id=?", (main_id,))
        return _link_account(rows[0]) if rows else None

    def set_account(self, provider, identity, **fields):
        """Writes an account's link row, made on first write (which needs `status`); returns the row. A write with an
        epoch below the row's changes nothing at all, neither the holder nor the status: something newer has been
        decided about the account since (§3.1)."""
        if provider not in protocol.LINK_PROVIDERS or not isinstance(identity, str) or not identity:
            raise ValueError("Only Claude Code and Codex accounts have link rows.")
        if not set(fields) <= _ACCOUNT_SETTABLE:
            raise ValueError("Invalid link account update")
        if "status" in fields and fields["status"] not in protocol.ACCOUNT_STATUSES:
            raise ValueError(f"Invalid link account status {fields['status']!r}")
        if "epoch" in fields and not (isinstance(fields["epoch"], int) and not isinstance(fields["epoch"], bool)
                                      and fields["epoch"] >= 0):
            raise ValueError("An epoch is an integer of 0 or more.")
        fields.update({name: int(bool(fields[name])) for name in _ACCOUNT_FLAGS if name in fields})
        with self.transaction():
            known = self.account(provider, identity)
            if known is None:
                if "status" not in fields:
                    raise ValueError("A new link account needs a status.")
                fields = {"epoch": 0, **fields}
                names = ("provider", "identity", *fields, "updated")
                self._write("INSERT INTO link_accounts(" + ", ".join(names) + ") VALUES(" + ", ".join("?" * len(names))
                            + ")", (provider, identity, *fields.values(), self.clock()))
            elif fields.get("epoch", known["epoch"]) >= known["epoch"]:
                self._write("UPDATE link_accounts SET " + "".join(name + "=?, " for name in fields) + "updated=? "
                            "WHERE provider=? AND identity=?", (*fields.values(), self.clock(), provider, identity))
            return self.account(provider, identity)

    def drop_account(self, provider, identity):
        self._write("DELETE FROM link_accounts WHERE provider=? AND identity=?", (provider, identity))

    def update_account(self, key, **fields):
        """Store.update for an account row (owner, flags...) that joins the open transaction instead of committing:
        a take's owner, its link row and its move state commit together (§6.3 R5). The same rules as Store.update."""
        if not fields or not set(fields) <= _UPDATABLE:
            raise ValueError("Invalid account update")
        if "owner" in fields and fields["owner"] not in OWNERS:
            raise ValueError(f"Invalid account owner {fields['owner']!r}")
        values = [_encode(value) if name in _JSON_COLUMNS else value for name, value in fields.items()]
        self._write("UPDATE accounts SET " + ", ".join(name + "=?" for name in fields) + " WHERE id=?", (*values, key))

    def remove_account(self, key):
        """Store.remove for an account row that joins the open transaction instead of committing (§6.8 U6)."""
        with self.transaction():
            self._write("DELETE FROM accounts WHERE id=?", (key,))
            for table in _HISTORY:
                self._write(f"DELETE FROM {table} WHERE account=?", (key,))

    # ---- link_moves ----
    def moves(self, *, open_only=False, peer=None):
        """Moves, oldest first: only open ones with `open_only`; only those with Mac `peer` as giver or receiver."""
        clauses, params = [], []
        if open_only:
            clauses.append("closed IS NULL")
        if peer is not None:
            clauses.append("(giver=? OR receiver=?)")
            params += [peer, peer]
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return [_move(row) for row in self._rows(
            "SELECT " + ", ".join(_MOVE_COLUMNS) + " FROM link_moves" + where + " ORDER BY created, rowid", params)]

    def move(self, move_id):
        rows = self._rows("SELECT " + ", ".join(_MOVE_COLUMNS) + " FROM link_moves WHERE id=?", (move_id,))
        return _move(rows[0]) if rows else None

    def _open_moves(self, provider, identity, waits):
        return [_move(row) for row in self._rows(
            "SELECT " + ", ".join(_MOVE_COLUMNS) + " FROM link_moves WHERE provider=? AND identity=? AND closed IS NULL "
            f"AND {'' if waits else 'NOT '}{_WAITS} ORDER BY created, rowid", (provider, identity))]

    def open_move(self, provider, identity):
        """The account's open move, or None: there is never more than one (§6.1). One that only waits beside it
        (`waiting`) doesn't count."""
        return next(iter(self._open_moves(provider, identity, False)), None)

    def waiting(self, provider, identity):
        """The account's moves in `freezing` that may stand beside its open one: a delivery (§6.5), and the retire of a
        login typed by hand (§6.14). At most one of each."""
        return self._open_moves(provider, identity, True)

    def ghost_of(self, provider, fingerprint):
        """The identity of the account whose sign-in this Mac gave away, used up or put away with this fingerprint, or
        None: such a login found in Claude Code is an old one that a session wrote back, and not a new sign-in (§6.1
        rule 3). What a give used up counts however it ended. The login that a usable account's own record has is never
        a ghost, as when the same sign-in came back; that is for the caller to see, who can read the vault."""
        rows = self._rows("SELECT identity FROM link_moves WHERE side='giver' AND provider=? AND (fingerprint=? AND "
                          "state IN ('sent', 'took', 'forgotten', 'retired') OR instr(spent, ?)) "
                          "ORDER BY created DESC, rowid DESC LIMIT 1", (provider, fingerprint, json.dumps(fingerprint)))
        return rows[0]["identity"] if rows else None

    def given(self, provider, identity):
        """The fingerprints that `ghost_of` knows of this account."""
        moves = [move for move in self.moves() if move["side"] == "giver"
                 and (move["provider"], move["identity"]) == (provider, identity)]
        gone = {move["fingerprint"] for move in moves if move["state"] in ("sent", "took", "forgotten", "retired")}
        return gone.union(*(move["spent"] for move in moves)) - {None}

    def declined_since(self, giver, since):
        """How many moves of Mac `giver` ended here without a take (`declined`) since `since` (§0A A34 point 4)."""
        return self._rows("SELECT COUNT(*) FROM link_moves WHERE giver=? AND side='receiver' AND state='declined' "
                          "AND closed >= ?", (giver, since))[0][0]

    def taken(self, fingerprint):
        """True when a move this Mac took carried the sign-in with this fingerprint (§6.5 R1)."""
        return bool(self._rows("SELECT 1 FROM link_moves WHERE side='receiver' AND state='took' AND fingerprint=?",
                               (fingerprint,)))

    def add_move(self, move_id, *, kind, provider, identity, giver, receiver, epoch, side, state, main_id=None,
                 reason=None, fingerprint=None, spent=None, otk=None, swap_for=None, next_to=None):
        """Writes a new move in its first state; False, changing nothing, when the id is known: a move is decided once
        (§6.1). Refuses a second open move of one account, but for one that may wait beside it (`waiting`): a delivery,
        and a retire whose reason is TYPED; and but for the retire of this Mac's own sign-in beside `next_to`, the take
        of a return that is declined next (§0A A35 point 1). A `kind` of protocol.LOCAL_KINDS is this Mac's alone.
        `spent`: one fingerprint or a list."""
        if protocol.HEX32.fullmatch(move_id or "") is None:
            raise ValueError("A move id is 32 hex digits.")
        if kind not in protocol.MOVE_KINDS + protocol.LOCAL_KINDS or provider not in protocol.LINK_PROVIDERS or (
                side not in protocol.SIDES or kind in protocol.LOCAL_KINDS and side != "giver"):
            raise ValueError("Invalid move kind, app or side")
        if state not in protocol.FIRST_STATES[side] or (reason is not None and reason not in protocol.MOVE_REASONS):
            raise ValueError(f"A {side}'s move cannot start as {state!r} (or the reason is unknown)")
        now = self.clock()
        with self.transaction():
            if self.move(move_id) is not None:
                return False
            if state == "freezing" and (kind == "deliver" or kind == "retire" and reason == TYPED):
                beside = [move for move in self.waiting(provider, identity) if move["kind"] == kind]
            else:
                beside = state in protocol.OPEN_STATES and self.open_move(provider, identity)
                if beside and kind == "retire" and (beside["id"], beside["kind"], beside["side"], beside["state"]) == (
                        next_to, "return", "receiver", "taking"):
                    beside = None
            if beside:
                raise ValueError("That account already has an open move.")
            spent = _spent(spent)
            self._write("INSERT INTO link_moves(" + ", ".join(_MOVE_COLUMNS) + ") VALUES("
                        + ", ".join("?" * len(_MOVE_COLUMNS)) + ")",
                        (move_id, kind, provider, identity, main_id, giver, receiver, epoch, side, state, reason,
                         fingerprint, json.dumps(spent) if spent else None, otk, swap_for, now, now,
                         None if state in protocol.OPEN_STATES else now))
            return True

    def note_move(self, move_id, *, fingerprint=None, spent=None, otk=None, epoch=None):
        """Writes what becomes known of an open move on its way: the sign-in that sealing fresh made (§6.3), the key it
        is sealed to, in `spent` (one or a list) what was used up, beside what is there already, and the epoch that the
        Main Mac gives a delivery it takes, which its answer tells (§6.5), or its own Add once decided, which the ledger
        item then names (§0A A24 point 3). Nothing else changes, not even `updated`, which says how long the move has
        been in its state. Returns the move."""
        with self.transaction():
            move = self.move(move_id)
            if move is None or move["closed"] is not None:
                raise ValueError("No such open move")
            fields = {"fingerprint": fingerprint, "otk": otk, "epoch": epoch,
                      "spent": list(dict.fromkeys([*move["spent"], *_spent(spent)])) if spent else None}
            fields = {name: value for name, value in fields.items() if value is not None}
            if fields:
                self._write("UPDATE link_moves SET " + ", ".join(name + "=?" for name in fields) + " WHERE id=?",
                            (*(json.dumps(value) if name == "spent" else value for name, value in fields.items()),
                             move_id))
            return {**move, **fields}

    def set_move(self, move_id, state, *, reason=None):
        """Moves a move on to `state`, which must follow its current one (protocol.NEXT_STATES); a closing state stamps
        `closed`. Returns the move."""
        if reason is not None and reason not in protocol.MOVE_REASONS:
            raise ValueError(f"Unknown move reason {reason!r}")
        with self.transaction():
            move = self.move(move_id)
            if move is None:
                raise ValueError("No such move")
            # A retire is never sent, nor is the Main Mac's delivery to itself, and only a retire ends "retired".
            local = move["kind"] in protocol.LOCAL_KINDS
            if state == "sent" and (local or move["giver"] == move["receiver"]) or state == "retired" and not local or (
                    state not in protocol.NEXT_STATES.get((move["side"], move["state"]), ())):
                raise ValueError(f"A {move['side']}'s {move['kind']} cannot go from {move['state']!r} to {state!r}.")
            if state == "sent" and self.open_move(move["provider"], move["identity"]) not in (None, move):
                raise ValueError("That account already has an open move.")      # a delivery that waited beside it
            now = self.clock()
            self._write("UPDATE link_moves SET state=?, reason=COALESCE(?, reason), updated=?, closed=? WHERE id=?",
                        (state, reason, now, now if state in protocol.CLOSED_STATES else None, move_id))
            return self.move(move_id)

    def old_moves(self, now):
        """The ids of the closed moves older than DECIDED_DAYS. What the vault still has of one goes first."""
        return [row["id"] for row in self._rows("SELECT id FROM link_moves WHERE closed < ?",
                                                (now - protocol.DECIDED_DAYS * _DAY,))]

    def prune_moves(self, now=None):
        """Deletes the moves that `old_moves` names; returns how many."""
        now = self.clock() if now is None else now
        return self._write("DELETE FROM link_moves WHERE closed < ?", (now - protocol.DECIDED_DAYS * _DAY,)).rowcount

    # ---- leaving ----
    def forget_link(self):
        """The link's tables go, in one commit (§6.8 U6 and X4): Keyring.forget calls this at the right moment. What
        stays: link_meta's `ledger` and `epoch_floor`, which go on in the next link (§3.4), `resume`, which is carried
        out after it, and the moves, for DECIDED_DAYS. A move still open is closed, so that it can't block its account
        in a later link: one that was sent is forgotten, a take that stored nothing is declined, a give that sent
        nothing is undone."""
        with self.transaction():
            for move in self.moves(open_only=True):
                state = {"sent": "forgotten", "taking": "declined", "freezing": "aborted"}[move["state"]]
                self.set_move(move["id"], state, reason="forgotten" if state == "declined" else None)
            self._write("DELETE FROM link_meta WHERE k NOT IN ('ledger', 'epoch_floor', 'resume')")
            for table in ("link_peers", "link_accounts"):
                self._write(f"DELETE FROM {table}")
