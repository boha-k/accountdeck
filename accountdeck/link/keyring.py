"""This Mac's link keys, and what a data folder put back from a copy must not wind back: two items in the login keychain
(SPEC §3.4, §0A A2). Account of both: `keychain.vault_account(data_dir)`.

"AccountDeck2 link" holds the secrets and what never changes while linked, as JSON (b64: base64url without padding):

    {"v": 1, "mac": "<32 hex>", "x25519": "<b64: 32-byte private key>", "ed25519": "<b64: 32-byte private seed>",
     "relay_token": "<b64: 32 bytes>" | null, "group": "<32 hex>" | null, "role": "main" | "linked" | null,
     "carrier": {"kind": "relay", "url"} | {"kind": "folder", "path"} | null}

It is written when linking changes, and only through stdin: a value too long for one `security -i` line would go into
the arguments of `security`, where the process list shows it, so `save` refuses it. Group, role and carrier are null
until this Mac is linked (a joining Mac has keys before a group).

"AccountDeck2 link ledger" holds nothing secret and is written after every step of a move: zlib (level 9) over JSON, so
that 50 accounts and 8 Linked Macs stay small. A peer is named by its place in `peers`:

    {"v": 1, "mac": "<b64 16>", "main": "<b64 16>" | null, "ledger": n, "seq": n, "floor": n,
     "peers": [["<b64 mac>", "name", "<b64 x25519>", "<b64 ed25519>", "<b64 sha256 of its relay token>" | null], ...],
     "out":  [["<16 hex ref>", peer | null, epoch, "<b64 move>" | null], ...],
     "held": [["<16 hex ref>", peer | null, epoch, "<b64 move>" | null, "status"], ...]}

It is the database's rows, said again (`record`): one function of those rows, not a second bookkeeping, so catching up
after a crash is the same call as the step itself. `out`: the sign-ins this Mac gave away and has not got back; with no
peer, nobody is known to hold it (it ends at Sign In Again). `held`: those it holds that belong to the link; on a Linked
Mac, every usable Claude Code and Codex row.

Write order (§0A A2). Linking: secrets, database, ledger item. A step of a move: database, then ledger item, and nothing
is sent before that. The note counter's block: ledger item first. Ending a link: ledger item, database, secrets
(`forget`). So the ledger item is ahead of the database only when the database is an older one put back, never because a
write was cut short; `check` tells the cases apart at start. A link made over one whose keys are gone leaves the old
ledger item standing until its own is written, so nothing it knows is lost when that comes to nothing.

In safe mode `keychain.check_keychain` refuses the login keychain; tests pass a temporary keychain file. Nothing from
either item is ever logged. The vault key's item "AccountDeck2 vault" is never touched.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field, replace
import hashlib
import json
from pathlib import Path
import threading
import zlib

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from ..core import DeckError, is_frozen
from ..platform import keychain as _keychain
from ..platform.keychain import KeychainError
from . import protocol
from .crypto import Identity

SERVICE = "AccountDeck2 link"                   # frozen once 2.4 is released, like "AccountDeck2 vault"...
LEDGER_SERVICE = "AccountDeck2 link ledger"     # ... and so is this one
FORMAT = 1
_LEDGER_MAX = 1 << 20                           # no ledger item unpacks to more
SEQ_MAX = 1 << 62                               # a peer's echo above this is nonsense: the counter never follows it
# A Linked Mac's own sign-in not merged yet (§0A A6). "adopted" until protocol.ACCOUNT_STATUSES has the word.
UNMERGED = "unmerged" if "unmerged" in protocol.ACCOUNT_STATUSES else "adopted"
_HELD = ("held", "adopted", "unmerged", "kept")     # link_accounts.status of a sign-in that is here and not moving

NEWER = "This Mac's link was saved by a newer AccountDeck. Update AccountDeck to use it."
RESTORED = "AccountDeck's data on this Mac was restored from a copy. Quit AccountDeck and open it again."


@dataclass(frozen=True)
class KeyringDoc:
    """The secrets item, keys as raw bytes."""
    mac: str
    x25519: bytes = field(repr=False)                           # 32-byte X25519 private key
    ed25519: bytes = field(repr=False)                          # 32-byte Ed25519 private seed
    relay_token: bytes | None = field(default=None, repr=False)     # this Mac's relay bearer token; None with a folder
    group: str | None = None                                    # None until this Mac is linked, as are the next two
    role: str | None = None
    carrier: dict | None = None                                 # link_meta's `carrier`

    @classmethod
    def of(cls, identity: Identity, **fields) -> KeyringDoc:
        return cls(identity.mac, identity.x25519.private_bytes_raw(), identity.ed25519.private_bytes_raw(), **fields)

    @property
    def identity(self) -> Identity:
        return Identity(self.mac, X25519PrivateKey.from_private_bytes(self.x25519),
                        Ed25519PrivateKey.from_private_bytes(self.ed25519))


@dataclass(frozen=True)
class PeerMark:
    """A peer as the ledger item keeps it. `token_sha256` (hex): its relay token's hash, on the Main Mac."""
    name: str
    x25519: bytes
    ed25519: bytes
    token_sha256: str | None = None


@dataclass(frozen=True)
class OutMark:
    """A sign-in this Mac gave away: `to` whom (None: nobody is known to hold it), at which epoch (0: outside this link,
    by a hand-over or in an earlier link), by which move."""
    to: str | None
    epoch: int
    move: str | None


@dataclass(frozen=True)
class HeldMark:
    """A sign-in this Mac holds: the move that brought it and its giver (None: it was made here), and its status."""
    origin: str | None
    epoch: int
    move: str | None
    status: str


@dataclass(frozen=True)
class LedgerDoc:
    """The ledger item. Without `main` there is no link in it, only the note numbers a join has used."""
    mac: str
    main: str | None = None
    ledger: int = 0
    seq_block: int = 0
    epoch_floor: int = 0
    peers: dict[str, PeerMark] = field(default_factory=dict)        # {Mac id: ...}, in the order they were linked
    out: dict[str, OutMark] = field(default_factory=dict)           # {account_ref: ...}
    held: dict[str, HeldMark] = field(default_factory=dict)         # {account_ref: ...}


@dataclass(frozen=True)
class Standing:
    """How this data folder stands to the two items at start (`Keyring.check`): what LinkService.recover acts on.

    keys  "none": no link. "ok": the keys of the link are here. "missing": they are gone, so this Mac cannot talk to
          its peers any more.
    data  "none": no link. "current". "ahead": the database did a step the ledger item has not heard of (a crash
          between the two writes): `record` it. "restored": the data folder is an older copy put back. Then, and only
          then:
    rows  {account row id: "away" | "here" | "signin"}: the Claude Code and Codex rows to put right. "away": another
          Mac has the sign-in: freeze the row, remove its record and stash. "here": this Mac holds it: the row is
          "v2", with whatever record is left. "signin": nobody is known to hold it: the record goes, and the row asks
          for a sign-in. Rows not listed stay as they are.
    lost  refs the item says are held here, with no row left for them: this Mac does not hold them any more.
    removed  peers the old database still has and the item does not: they were removed since, and stay removed.
    """
    keys: str
    data: str
    doc: KeyringDoc | None = None
    ledger: LedgerDoc | None = None
    rows: dict[str, str] = field(default_factory=dict)
    lost: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


def account_ref(provider: str, identity: str) -> str:
    """How an account is named where its identity must not appear: 16 hex of a SHA-256, the same on every Mac."""
    return hashlib.sha256(f"{provider}|{identity}".encode("utf-8")).hexdigest()[:16]


class Keyring:
    """The two items of the data folder `data_dir`; `keychain` names a keychain file (tests), else the login keychain.
    A KeychainError (locked, refused, unreadable, written by a newer build) reaches the caller, who waits: no move
    starts and no note is sent on a guess. What was read or written last is remembered, as only this process writes
    them."""

    def __init__(self, data_dir: Path, *, keychain: str | None = None):
        self.data_dir, self.keychain = Path(data_dir), keychain
        self.account = _keychain.vault_account(data_dir)
        self._lock = threading.RLock()
        self._known = {}                    # {service: its document as last read or written; None: there is no item}

    # ---- the secrets ----
    def load(self) -> KeyringDoc | None:
        """The secrets item, or None when there is none."""
        return self._load(SERVICE, _read_doc)

    def save(self, doc: KeyringDoc) -> None:
        """Writes the whole secrets item. KeychainError("unsupported"), and nothing runs, when it would not travel on
        stdin."""
        self._store(SERVICE, doc, lambda: _keychain.set(        # the text set_bytes would store, but never in argv
            SERVICE, self.account, _b64(_doc_bytes(doc)), keychain=self.keychain, stdin_only=True))

    def delete(self, *, ledger: bool = True) -> None:
        """Deletes both items, the ledger item first; no error when they are already gone. `ledger=False` takes only the
        secrets (a set-up that failed). To end a link use `forget`, which keeps the order with the database."""
        with self._lock:
            for service in ((LEDGER_SERVICE, SERVICE) if ledger else (SERVICE,)):
                self._store(service, None, lambda: _keychain.delete(service, self.account, keychain=self.keychain))

    def forget(self, store) -> None:
        """Ends the link on this Mac (Unlink's last step, a removal, Stop Linking): the ledger item, the link's tables,
        the secrets. Cut short after any of them, the next start sees a link (do it again) or none, never a restore."""
        with self._lock:
            self._store(LEDGER_SERVICE, None,
                        lambda: _keychain.delete(LEDGER_SERVICE, self.account, keychain=self.keychain))
            store.forget_link()
            self.delete(ledger=False)

    # ---- the ledger ----
    def load_ledger(self) -> LedgerDoc | None:
        """The ledger item, or None when there is none."""
        return self._load(LEDGER_SERVICE, _read_ledger)

    def record(self, store) -> LedgerDoc:
        """Brings the ledger item in line with the database, after the commit of a step (LinkService.raise_ledger) and
        at start when `check` says "ahead". Writes nothing when nothing changed. Refused when the item is ahead of the
        database: then the data folder was put back, and recovery comes first."""
        with self._lock:
            mac, known = store.meta("mac"), self.load_ledger()
            if mac is None or store.role() == "standalone":
                raise ValueError("Only a linked Mac has a ledger to record.")
            if known is not None and known.mac != mac:
                if known.main is not None and not _earlier(known, self.load(), mac):
                    raise DeckError(RESTORED, "recovery")
                known = LedgerDoc(mac, seq_block=known.seq_block, epoch_floor=known.epoch_floor)    # they only go up
            if known is not None and store.behind(known.ledger):
                raise DeckError(RESTORED, "recovery")
            fresh = _from_database(store, known)
            if fresh != self.load_ledger():
                self._store_ledger(fresh)
            return fresh

    def settled(self, store) -> bool:
        """True when the ledger item knows every step the database took. Nothing about a move may be sent, and no answer
        given, while this is False: `record` again first (the keychain was locked, say). Cheap: no keychain call."""
        with self._lock:
            known = self._known.get(LEDGER_SERVICE)
            return known is not None and (known.mac, known.ledger) == (store.meta("mac"), store.ledger())

    def reserve(self, store, top: int) -> None:
        """Raises the highest note number that may be used to `top`: in the ledger item first, then in the database
        (§4.3), so that no copy of the database put back can make a number repeat. Also while this Mac is only joining:
        what the item knows of an earlier link stays as it is."""
        with self._lock:
            known, doc = self.load_ledger(), self.load()
            if doc is None:
                raise KeychainError(_keychain.MESSAGES["missing"], "missing")
            known = known or LedgerDoc(doc.mac)
            self._store_ledger(replace(known, seq_block=max(known.seq_block, top)))
            store.raise_seq_block(top)

    def check(self, store) -> Standing:
        """Compares the data folder with the two items, at start, before anything touches an account. Reads only."""
        with self._lock:
            doc, ledger, meta = self.load(), self.load_ledger(), store.all_meta()
        linked = store.role() != "standalone"
        marked = ledger is not None and ledger.main is not None and not (
            linked and _earlier(ledger, doc, meta.get("mac")))
        mac = ledger.mac if marked else meta.get("mac") if linked else None
        keys = ("none" if mac is None else
                "ok" if doc is not None and doc.mac == mac and doc.group is not None else "missing")
        if not marked:
            # No ledger item, or one of an earlier link, or one that knows only note numbers: a link whose making was
            # cut short before its ledger item, or whose end was cut short after it. The database says what is true.
            return Standing(keys, "ahead" if linked else "none", doc, ledger)
        if linked and meta.get("mac") == ledger.mac and not store.behind(ledger.ledger):
            return Standing(keys, "current" if _from_database(store, ledger) == ledger else "ahead", doc, ledger)
        rows, found = {}, set()
        for row in store.store.accounts():
            if row["provider"] not in protocol.LINK_PROVIDERS:
                continue
            ref = account_ref(row["provider"], row["identity"])
            found.add(ref)
            if ref in ledger.out:
                mark = ledger.out[ref]
                rows[row["id"]] = "away" if mark.to is not None or not mark.epoch else "signin"
            elif ref in ledger.held:
                rows[row["id"]] = "here"
            elif ledger.mac != ledger.main and not is_frozen(row):
                rows[row["id"]] = "away"        # given back since: the item of a Linked Mac names all it holds
        removed = [] if meta.get("mac") != ledger.mac else [
            peer["mac"] for peer in store.peers() if peer["mac"] not in ledger.peers]
        return Standing(keys, "restored", doc, ledger, rows, [ref for ref in ledger.held if ref not in found], removed)

    # ---- one item ----
    def _load(self, service, read):
        with self._lock:
            if service not in self._known:
                data = _keychain.get_bytes(service, self.account, keychain=self.keychain)
                try:
                    self._known[service] = None if data is None else read(data)
                except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError, zlib.error):
                    raise KeychainError(_keychain.MESSAGES["unreadable"], "failed") from None
            return self._known[service]

    def _store(self, service, doc, write):
        with self._lock:
            self._known.pop(service, None)      # a write that fails half-way is read again, not assumed
            write()
            self._known[service] = doc

    def _store_ledger(self, doc):
        data = _ledger_bytes(doc)
        self._store(LEDGER_SERVICE, doc, lambda: _keychain.set_bytes(LEDGER_SERVICE, self.account, data,
                                                                     keychain=self.keychain))


def _earlier(ledger, doc, mac):
    """True when the ledger item is an earlier link's: the database, whose Mac id is `mac`, and the keys are both of a
    link made since, which was cut short before its own item. A database put back never has the keys on its side."""
    return ledger.mac != mac and doc is not None and doc.mac == mac


class NoteCounter:
    """This Mac's one note counter (§4.3), behind LinkService.next_seq. It only goes up, gaps are harmless: at each
    start it goes on after the last block reserved, and reserves the next one before it gives out a number from it."""

    def __init__(self, keyring: Keyring, store):
        self.keyring, self.store = keyring, store
        self._lock = threading.Lock()
        self._last = self._top = None       # the last number given out; the highest that may be

    def next(self) -> int:
        """The next number. A KeychainError when a new block is needed and cannot be written: the note waits."""
        with self._lock:
            self._start()
            if self._last >= self._top:
                top = self._last + protocol.SEQ_BLOCK
                self.keyring.reserve(self.store, top)
                self._top = top
            self._last += 1
            return self._last

    def jump(self, echo: int) -> None:
        """A peer has accepted a number of ours above our own counter: this Mac was put back whole, keychain and all
        (§0A A2, F17). The next number is past it. An echo no counter could reach is ignored, so that no peer can use
        the numbers up."""
        with self._lock:
            self._start()
            if self._last < echo <= SEQ_MAX:
                self._last = echo

    def _start(self):
        if self._last is None:
            known = self.keyring.load_ledger()
            self._last = self._top = max(0 if known is None else known.seq_block, self.store.seq_block())


# ---- the ledger item's content, from the link's rows ----

def _from_database(store, known: LedgerDoc | None) -> LedgerDoc:
    """What the ledger item must say now. `known`, the item as it is, is asked only for what the rows may not say: a
    peer's relay token hash, and the move behind an account once that move's own row is gone (pruned, or lost).

    Who has a sign-in is `link_accounts.holder`, which changes when a move closes (§6.3, §6.4), with two exceptions: a
    move that is `sent` is away whatever the row says, and one still `freezing` is here, since nothing was sent."""
    meta = store.all_meta()
    mac, main, known = meta["mac"], meta["main"], known or LedgerDoc(meta["mac"])
    peers = {}
    for peer in store.peers():
        before = known.peers.get(peer["mac"])
        peers[peer["mac"]] = PeerMark(peer["name"], peer["x25519"], peer["ed25519"],
                                      peer["info"].get("token_sha256") or (before.token_sha256 if before else None))
    out, staying, took = {}, set(), {}
    floor = max(known.epoch_floor, int(meta.get("epoch_floor") or 0))
    for move in store.moves():
        ref, floor = account_ref(move["provider"], move["identity"]), max(floor, move["epoch"])
        if move["state"] == "sent":
            out[ref] = OutMark(move["receiver"], move["epoch"], move["id"])
        elif move["state"] == "freezing" and move["kind"] != "deliver":     # a delivery was never an account here
            staying.add(ref)
        elif move["state"] == "took":
            took[ref, move["side"], move["epoch"]] = move
    held = {}
    for row in store.accounts():
        ref, epoch = account_ref(row["provider"], row["identity"]), row["epoch"]
        floor = max(floor, epoch)
        if ref in out:
            continue
        if row["holder"] == mac or ref in staying:
            move, before = took.get((ref, "receiver", epoch)), known.held.get(ref)
            if before is None or before.epoch != epoch:
                before = HeldMark(None, epoch, None, "held")
            held[ref] = HeldMark(move["giver"] if move else before.origin, epoch, move["id"] if move else before.move,
                                 row["status"] if row["status"] in _HELD else before.status)
        elif mac == main:
            move, before = took.get((ref, "giver", epoch)), known.out.get(ref)
            out[ref] = OutMark(row["holder"], epoch, move["id"] if move else
                               before.move if before is not None and before.epoch == epoch else None)
    for row in store.store.accounts():          # accounts the link has no row for
        ref = account_ref(row["provider"], row["identity"])
        if row["provider"] not in protocol.LINK_PROVIDERS or ref in out or ref in held:
            continue
        if mac == main and is_frozen(row):
            out[ref] = OutMark(None, 0, None)               # handed over, or lent in an earlier link: not here either
        elif mac != main and not is_frozen(row):
            held[ref] = HeldMark(None, 0, None, UNMERGED)   # signed in here by hand, not looked at yet
    return LedgerDoc(mac, main, store.ledger(), max(known.seq_block, store.seq_block()), floor, peers,
                     {ref: replace(mark, to=mark.to if mark.to in peers else None) for ref, mark in out.items()},
                     {ref: replace(mark, origin=mark.origin if mark.origin in peers else None)
                      for ref, mark in held.items()})


# ---- bytes ----

def _doc_bytes(doc):
    return _json({"v": FORMAT, "mac": doc.mac, "x25519": _b64(doc.x25519), "ed25519": _b64(doc.ed25519),
                  "relay_token": _b64(doc.relay_token), "group": doc.group, "role": doc.role, "carrier": doc.carrier})


def _read_doc(data):
    value = _versioned(data)
    for name in ("mac", "group"):
        if not (name == "group" and value[name] is None) and protocol.HEX32.fullmatch(value[name]) is None:
            raise ValueError("not an id")
    return KeyringDoc(value["mac"], _unb64(value["x25519"]), _unb64(value["ed25519"]), _unb64(value["relay_token"]),
                      value["group"], value["role"], value["carrier"])


def _ledger_bytes(doc):
    place = {mac: index for index, mac in enumerate(doc.peers)}
    return zlib.compress(_json({
        "v": FORMAT, "mac": _hex_b64(doc.mac), "main": _hex_b64(doc.main), "ledger": doc.ledger, "seq": doc.seq_block,
        "floor": doc.epoch_floor,
        "peers": [[_hex_b64(mac), peer.name, _b64(peer.x25519), _b64(peer.ed25519), _hex_b64(peer.token_sha256)]
                  for mac, peer in doc.peers.items()],
        "out": [[ref, place.get(mark.to), mark.epoch, _hex_b64(mark.move)] for ref, mark in doc.out.items()],
        "held": [[ref, place.get(mark.origin), mark.epoch, _hex_b64(mark.move), mark.status]
                 for ref, mark in doc.held.items()]}), 9)


def _read_ledger(data):
    value = _versioned(zlib.decompressobj().decompress(data, _LEDGER_MAX))
    peers = {_b64_hex(mac, 16): PeerMark(name, _unb64(x25519), _unb64(ed25519), _b64_hex(token, 32))
             for mac, name, x25519, ed25519, token in value["peers"]}
    macs = list(peers)
    return LedgerDoc(_b64_hex(value["mac"], 16), _b64_hex(value["main"], 16), int(value["ledger"]), int(value["seq"]),
                     int(value["floor"]), peers,
                     {ref: OutMark(None if to is None else macs[to], int(epoch), _b64_hex(move, 16))
                      for ref, to, epoch, move in value["out"]},
                     {ref: HeldMark(None if origin is None else macs[origin], int(epoch), _b64_hex(move, 16), status)
                      for ref, origin, epoch, move, status in value["held"]})


def _versioned(data):
    value = json.loads(data)
    if value["v"] != FORMAT:
        raise KeychainError(NEWER, "failed")
    return value


def _json(value):
    return json.dumps(value, separators=(",", ":")).encode("ascii")


def _b64(data):
    return None if data is None else base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text, size=32):
    if text is None:
        return None
    data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if len(data) != size:
        raise ValueError("not a key, an id or a hash of this size")
    return data


def _hex_b64(text):
    return None if text is None else _b64(bytes.fromhex(text))


def _b64_hex(text, size):
    return None if text is None else _unb64(text, size).hex()
