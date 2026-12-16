"""This Mac's link keys, and what a data folder put back from a copy must not wind back: two items in the login keychain
(SPEC §3.4, §0A A2). Account of both: `keychain.vault_account(data_dir)`.

"AccountDeck2 link" holds the secrets and what never changes while linked, as JSON (b64: base64url without padding):

    {"v": 1, "mac": "<32 hex>", "x25519": "<b64: 32-byte private key>", "ed25519": "<b64: 32-byte private seed>",
     "relay_token": "<b64: 32 bytes>" | null, "group": "<32 hex>" | null, "role": "main" | "linked" | null,
     "carrier": {"kind": "relay", "url"} | {"kind": "folder", "path"} | null, "hw": "<64 hex>" | null}

It is written when linking changes, and only through stdin: a value too long for one `security -i` line would go into
the arguments of `security`, where the process list shows it, so `save` refuses it. Group, role and carrier are null
until this Mac is linked (a joining Mac has keys before a group).

"AccountDeck2 link ledger" holds nothing secret and is written after every step of a move: zlib (level 9) over JSON, so
that 50 accounts and 8 Linked Macs stay small. A peer is named by its place in `peers`:

    {"v": 1, "mac": "<b64 16>", "main": "<b64 16>" | null, "hw": "<b64 32>" | null, "ledger": n, "seq": n, "floor": n,
     "peers": [["<b64 mac>", "name", "<b64 x25519>", "<b64 ed25519>", "<b64 sha256 of its relay token>" | null], ...],
     "out":  [["<16 hex ref>", peer | null, epoch, "<b64 move>" | null, "<fingerprint, 16 hex at most>" | null], ...],
     "held": [["<16 hex ref>", peer | null, epoch, "<b64 move>" | null, "status", 1 | null], ...]}

It is the database's rows, said again (`record`): one function of those rows, not a second bookkeeping, so catching up
after a crash is the same call as the step itself. `out`: the sign-ins this Mac gave away and has not got back; with no
peer, nobody is known to hold it (it ends at Sign In Again). `held`: those it holds that belong to the link; on a Linked
Mac, every usable Claude Code and Codex row. Its sixth element is 1 while the account waits for the owner, because
another Mac brought it and nobody has accepted it here (§0A A18, A21): a database put back from before that, or from
before the account existed, must not make it an accepted one. An item written before that element existed has five, and
says that nothing waits. What the item says of an account stays until a link row says something else: an account that
was removed, or that an older copy doesn't know, may be back with the next copy.

`link-sync` in the data folder holds the database's `ledger` as the barrier after the last write of the item wrote it
(core.full_sync, `stamp`): the one in LinkService.raise_ledger, or the one `forget` ends with (§0A A27). When that is
the item's number, the data folder beside the database is today's, whatever put the database back (`stamped`).

It outlives the link (§0A A9). A data folder from before the link's end, put back later, would otherwise bring back what
another Mac still has. So the end of a link rewrites it, without `main` and peers (`forget`), and nothing ever deletes
it; the next link goes on counting from its numbers. Each epoch in an older copy is then below those in use now.

`hw` says which Mac wrote an item (platform/hwid.py). A Mac that was set up from another one has that one's data folder
and keychain, and the other one may still run with the same sign-ins. So this one, a copied Mac (`copied`), never speaks
in the link it came with, and uses none of these sign-ins before its owner has decided (§6.11, §0A A12). Every write
puts this Mac's own `hw` in, but for one: `reserve` leaves the ledger item's as it is. A join takes note numbers long
before it is done, and if it comes to nothing this Mac is still a copy.

Write order (§0A A2). Linking: secrets, database, ledger item. A step of a move: database, ledger item, `link-sync`, and
nothing is sent before that. The note counter's block: ledger item first. Ending a link: ledger item, database, secrets,
`link-sync` (`forget`). So the ledger item is ahead of the database only when the database is an older one put back, or
when `forget` was cut short after its first write; `check` tells the two apart at start.

An item that makes no sense counts as none and is logged, by its name alone. One that a newer build wrote raises
NewerItem and is never written over, so a later format must stay JSON with a higher `v` (the ledger item: zlib over it).

In safe mode `keychain.check_keychain` refuses the login keychain; tests pass a temporary keychain file. Nothing from
either item is ever logged. The vault key's item "AccountDeck2 vault" is never touched.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import threading
import zlib

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from .. import core, diagnostics
from ..core import RESTORED as DB_RESTORED, DeckError, is_frozen
from ..platform import hwid, keychain as _keychain
from ..platform.keychain import KeychainError
from . import protocol
from .crypto import Identity
from .protocol import account_ref

SERVICE = "AccountDeck2 link"                   # frozen once 2.4 is released, like "AccountDeck2 vault"...
LEDGER_SERVICE = "AccountDeck2 link ledger"     # ... and so is this one
STAMP = "link-sync"                             # ... and this file's name in the data folder (§3.3)
FORMAT = 1
_LEDGER_MAX = 1 << 20                           # no ledger item unpacks to more
_STAMP_MAX = 64                                 # bytes; a file as long holds no number of ours
BROUGHT = "brought"                             # the mark of an account another Mac brought (service.BROUGHT_FLAG)

NEWER = "This Mac’s link was saved by a newer AccountDeck. Update AccountDeck to use it."
RESTORED = "AccountDeck’s data on this Mac was restored from a copy. Quit AccountDeck and open it again."


class NewerItem(KeychainError):
    """An item that a newer AccountDeck wrote. Nothing of it is used, and it is never written over. Unlike a locked
    keychain it doesn't get better by waiting (§6.11)."""

    def __init__(self):
        super().__init__(NEWER, "failed")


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
    hw: str | None = None                                       # `Keyring.save` puts this Mac's in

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
    """A sign-in this Mac doesn't have: `to` whom it went (None: nobody is known to hold it), at which epoch (0: no link
    took it, as with an account that is still on a PC), by which move (None on a Linked Mac once the Main Mac took it:
    then a copy put back has nothing to offer again). While that move has no answer, `fingerprint` has the first 16 hex
    of the sign-in's that was sent: of a copy's records only that very one may be offered again (§6.11)."""
    to: str | None
    epoch: int
    move: str | None
    fingerprint: str | None = None


@dataclass(frozen=True)
class HeldMark:
    """A sign-in this Mac holds: the move that brought it and its giver (None: it was made here), and its status.
    `waits`: the account waits for the owner here (`waiting`). Not which Mac brought it: that may be a Mac of a link
    that has ended, and the account goes on waiting after it."""
    origin: str | None
    epoch: int
    move: str | None
    status: str
    waits: bool = False


@dataclass(frozen=True)
class LedgerDoc:
    """The ledger item. Without `main` there is no link: it says how the last one ended, or only which note numbers a
    join has used."""
    mac: str
    main: str | None = None
    ledger: int = 0
    seq_block: int = 0
    epoch_floor: int = 0
    peers: dict[str, PeerMark] = field(default_factory=dict)        # {Mac id: ...}, in the order they were linked
    out: dict[str, OutMark] = field(default_factory=dict)           # {account_ref: ...}
    held: dict[str, HeldMark] = field(default_factory=dict)         # {account_ref: ...}
    hw: str | None = None

    def knows(self, move: str) -> bool:
        """Whether an entry names the move `move`. A `link-out` of a move that neither the database nor the item knows
        is one that only the vault still knows (§6.11); one the item knows, the item decides. The Main Mac's own Add is
        named once its sign-in has its place (§0A A24 point 3); an item written before that names none."""
        return any(mark.move == move for mark in (*self.out.values(), *self.held.values()))


@dataclass(frozen=True)
class Standing:
    """How this data folder stands to the two items at start (`Keyring.check`), for LinkService.recover (§6.11).

    keys  "copied": the folder is another Mac's and its owner has not decided yet (`Keyring.copied`). Whatever else is
          in here, nothing of the link runs. "none": no link. "ok": the keys of the link are here. "missing": they are
          gone, so this Mac cannot talk to its peers any more.
    data  "none": no link, and the folder is not from before the last one's end. "current". "ahead": the database did a
          step the ledger item has not heard of (a crash between the two writes): `record` it. "restored": the data
          folder is an older copy put back, also one from before a link's end (then `keys` is "none", whatever link the
          folder names). Then, and only then:
    rows  {account row id: "away" | "here" | "old" | "signin"}: the Claude Code and Codex rows to put right, which
          Moves.restore does. Rows not listed stay as they are.
          "away": another Mac has the sign-in. The row is frozen; its record and stash go.
          "here": this Mac holds it. The row is "v2", with whatever record the copy has.
          "old": this Mac holds the account, but the sign-in in its vault is from before it last changed hands, and a
          Mac that has left the link may still have that one. The row is "v2"; its record and stash go, so it asks for
          a sign-in.
          "signin": nobody is known to hold it. Its record and stash go and it asks for a sign-in; frozen while there is
          a link, but "v2" when `keys` is "none", because without a link nothing would ever unfreeze it.
          Rows with the mark of a copied Mac (`came_along`): on a copied Mac they wait for its owner and are not listed.
          Nor is one that is usable there: after the first start, which freezes them all, that is a sign-in made since.
          On any other Mac the folder is from before its owner decided. Then each of them is listed, and the mark goes.
    lost  refs the item says are held here, with no row left for them: this Mac does not hold them now. The item goes on
          naming them, as a newer copy may have them.
    removed  peers the old database still has and the item does not: they were removed since, and stay removed.
    """
    keys: str
    data: str
    doc: KeyringDoc | None = None
    ledger: LedgerDoc | None = None
    rows: dict[str, str] = field(default_factory=dict)
    lost: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


class Keyring:
    """The two items of the data folder `data_dir`; `keychain` names a keychain file (tests), else the login keychain,
    and `hw` this Mac (tests), else its hardware does. A KeychainError (locked, refused; NewerItem) reaches the caller,
    who waits: no move starts and no note is sent on a guess. What was read or written last is remembered, as only this
    process writes them. Nothing here may be called inside a store transaction: another thread may have this one's lock
    and be waiting for the database."""

    def __init__(self, data_dir: Path, *, keychain: str | None = None, hw: str | None = None):
        self.data_dir, self.keychain = Path(data_dir), keychain
        self.hw = hwid.hardware_hash() if hw is None else hw
        self.account = _keychain.vault_account(data_dir)
        self._lock = threading.RLock()
        self._known = {}                    # {service: its document as last read or written; None: there is no item}

    # ---- the secrets ----
    def load(self) -> KeyringDoc | None:
        """The secrets item, or None when there is none."""
        return self._load(SERVICE)

    def save(self, doc: KeyringDoc) -> None:
        """Writes the whole secrets item, as this Mac's. KeychainError("unsupported"), and nothing runs, when it would
        not travel on stdin."""
        doc = replace(doc, hw=self.hw)
        self._store(SERVICE, doc, lambda: _keychain.set(        # the text set_bytes would store, but never in argv
            SERVICE, self.account, _b64(_doc_bytes(doc)), keychain=self.keychain, stdin_only=True))

    def delete(self) -> None:
        """Deletes the secrets item; no error when there is none. The ledger item always stays. To end a link use
        `forget`."""
        self._store(SERVICE, None, lambda: _keychain.delete(SERVICE, self.account, keychain=self.keychain))

    def delete_unused(self, mac: str, *, group: str | None = None) -> bool:
        """Deletes the keys of a join that came to nothing (§4.7, §0A A18): those of Mac id `mac`, while they have no
        group, or the group `group` that the caller knows no link was written with. A link written since keeps its keys,
        and so do the newer ones of a join begun since: the check and the deletion are one step against `save`. True
        when they were deleted."""
        with self._lock:
            doc = self.load()
            if doc is None or doc.mac != mac or doc.group not in (None, group):
                return False
            self.delete()
            return True

    def forget(self, store) -> None:
        """Ends the link on this Mac: the last step of Unlink, a removal, Stop Linking and a failed set-up, of putting
        right a folder from before a link's end, and of Use Them Here on a copied Mac. The ledger item is rewritten
        (`_ended`), the link's tables go except for the numbers, and the secrets are deleted. Cut short after any of the
        three, the database says "leaving" or the link is gone, and calling it again does the rest. Not inside a
        transaction.

        A copied Mac, whose link_meta has `copied` until its tables go, gets its own `hw` into the item here. That is
        what ends the copy, so the item is written also when there is no link to end (§6.11, C4).

        It ends with the barrier, given the number that the item and the database then share, so that `stamped` is True
        again and AccountDeck's own restore of its database is believed on this Mac (§0A A27). Cut short before it, the
        stamp is behind, which makes a start too careful, never wrong, and calling `forget` again writes it."""
        with self._lock:
            known, _doc = self.load_ledger(), self.load()       # both, so that a NewerItem stops it before it begins
            copied = "copied" in store.all_meta()
            rewritten = known is not None and known.main is None and store.behind(known.ledger) and (
                not _others(known.hw, self.hw))
            if not rewritten and (store.role() != "standalone" or copied and known is not None):
                if known is not None and store.behind(known.ledger):
                    raise DeckError(RESTORED, "recovery")
                store.set_meta(status="leaving")        # how `check` knows the next write from a folder put back
                known, rewritten = _ended(store, known, self.hw), True
                self._store_ledger(known)
            if rewritten or copied:
                with store.transaction():
                    store.forget_link()
                    if rewritten:
                        store.raise_epoch_floor(known.epoch_floor)
                        store.set_meta(ledger=known.ledger)
            self.delete()
            if known is not None and store.ledger() == known.ledger:
                self._barrier(known.ledger)             # after the commit: the stamp names a number the database has

    def _barrier(self, ledger: int) -> None:
        """The barrier after a write of the ledger item that no note follows (§0A A27 point 2). If it fails, the stamp
        stays behind, which is too careful, never wrong: that is logged, and the end of the link stands."""
        try:
            core.full_sync(self.data_dir, ledger)
        except OSError as error:
            diagnostics.log_exception("link.barrier_failed", error)

    # ---- the ledger ----
    def load_ledger(self) -> LedgerDoc | None:
        """The ledger item, or None when there is none."""
        return self._load(LEDGER_SERVICE)

    def ended(self, store) -> LedgerDoc | None:
        """What this Mac remembers of its links, for a new one to go on from (Pairing._start_link): the ledger item as
        it is, or, with a link in the database that can't be used any more, as that link's end would leave it. As it is
        also where the database is the older one of the two: only a copied Mac may link then."""
        with self._lock:
            known = self.load_ledger()
            if store.role() == "standalone" or known is not None and store.behind(known.ledger):
                return known
            return _ended(store, known, self.hw)

    def record(self, store) -> LedgerDoc:
        """Brings the ledger item in line with the database, after the commit of a step (LinkService.raise_ledger) and
        at start when `check` says "ahead"; its caller follows it with the barrier, core.full_sync given the database's
        `ledger` (§0A A27 point 2). Writes nothing when nothing changed. Refused when the item is ahead of the
        database: then the data folder was put back, and recovery comes first. On a copied Mac there is nothing to
        record, and the item written as this Mac's would hide that it is one."""
        with self._lock:
            if store.role() == "standalone" or self.copied(store):
                raise ValueError("Only a linked Mac has a ledger to record.")
            known = self.load_ledger()
            if known is not None and store.behind(known.ledger):
                raise DeckError(RESTORED, "recovery")
            fresh = _from_database(store, known, self.hw)
            if fresh != known:
                self._store_ledger(fresh)
            return fresh

    def settled(self, store) -> bool:
        """True when the ledger item knows every step the database took; never on a copied Mac. Nothing about a move may
        be sent, and no answer given, while this is False: `record` again first (the keychain was locked, say). Cheap:
        no keychain call."""
        with self._lock:
            known = self._known.get(LEDGER_SERVICE)
            return known is not None and (known.mac, known.ledger) == (store.meta("mac"), store.ledger()) and (
                SERVICE in self._known and not self.copied(store))

    def reserve(self, store, top: int) -> None:
        """Raises the highest note number that may be used to `top`: in the ledger item first, then in the database
        (§4.3), so that no copy of the database put back can make a number repeat. Also while this Mac is only joining:
        what the item knows of an earlier link stays as it is, and whose item it is (`hw`)."""
        with self._lock:
            known, doc = self.load_ledger(), self.load()
            if doc is None:
                raise KeychainError(_keychain.MESSAGES["missing"], "missing")
            known = known or LedgerDoc(doc.mac)
            self._store_ledger(replace(known, seq_block=max(known.seq_block, top)))
            store.raise_seq_block(top)

    def copied(self, store) -> bool:
        """True when this data folder is another Mac's and its owner has not decided yet what it is to be here (§6.11).
        Either it came with that Mac's keychain, and the items name other hardware; or it was put here by hand, over
        this Mac's own. LinkService then runs as on a Mac without a link. Cheap once the items were read."""
        with self._lock:
            doc, ledger, meta = self.load(), self.load_ledger(), store.all_meta()
            if ledger is not None and meta.get("role") and not store.behind(ledger.ledger) and (
                    ledger.main is None or ledger.mac != meta["mac"]):
                # The database is in a link that the item has not heard of. That link is new and its last write is
                # missing, if this Mac wrote its keys; those come first (Pairing). If not, it is another Mac's.
                return doc is None or doc.mac != meta["mac"] or _others(doc.hw, self.hw)
            if ledger is not None and None not in (ledger.hw, self.hw):
                return ledger.hw != self.hw
            # The item can't say. The secrets can, but only yes: a join begun here has written them anew.
            return "copied" in meta or doc is not None and doc.group is not None and _others(doc.hw, self.hw)

    def stamped(self) -> bool:
        """Whether the number in `link-sync` is the ledger item's (§6.11; §0A A19 point 5, A23 point 1). Then the data
        folder around the database is today's, whatever put the database back: its vault, its sign-in windows and its
        `link-` records. A start believes the note `db_restored` only when this is True as well, and the Main Mac's own
        Add that only the vault still knows goes on only then. False without a ledger item, and with a `link-sync`
        that is missing, empty, unreadable or older: a folder put back by hand, or a cut between the item and that
        file, makes one start too careful, never too trusting. Reads the keychain at most once."""
        return _stamped(self.data_dir, self.load_ledger())

    def check(self, store, epoch_of=None) -> Standing:
        """Compares the data folder with the two items, at start, before anything touches an account. Reads only.
        `ledger` goes on counting from one link to the next, so the numbers alone say which of the two is older.
        `epoch_of(row)` answers for an account's row with the epoch kept beside its sign-in in the vault, or None."""
        with self._lock:
            doc, ledger, copied = self.load(), self.load_ledger(), self.copied(store)
        linked, restored = store.role() != "standalone", _put_back(ledger, store)
        # Whether there is a link says the one of the two that has taken more steps.
        mac = (ledger.mac if ledger.main else None) if restored else store.meta("mac") if linked else None
        keys = ("copied" if copied else "none" if mac is None else
                "ok" if doc is not None and doc.mac == mac else "missing")
        if not restored:
            if not linked:
                return Standing(keys, "none", doc, ledger)
            # Only a `forget` cut short leaves the item ahead here: there is nothing to record any more.
            known = ledger is not None and (store.behind(ledger.ledger) or _from_database(
                store, ledger, ledger.hw if copied else self.hw) == ledger)
            return Standing(keys, "current" if known else "ahead", doc, ledger)
        accounts, mark = _accounts(store), store.all_meta().get("copied")
        frozen_here = copied and mark is not None and mark.get("hw") == self.hw         # its first start has been
        rows = {ref: row for ref, row in accounts.items()
                if not copied or not came_along(row) and (is_frozen(row) or not frozen_here)}
        removed = [peer["mac"] for peer in store.peers() if peer["mac"] not in ledger.peers] if (
            ledger.main and store.meta("mac") == ledger.mac) else []
        # AccountDeck itself puts back only the database: the vault beside it is today's, if the stamp says so too.
        today = isinstance(store.store.setting(DB_RESTORED), dict) and _stamped(self.data_dir, ledger)
        return Standing(keys, "restored", doc, ledger, _rows_to_put_right(store, ledger, rows, epoch_of, today),
                        [ref for ref in ledger.held if ref not in accounts], removed)

    # ---- one item ----
    def _load(self, service):
        with self._lock:
            if service not in self._known:
                text = _keychain.get_raw(service, self.account, keychain=self.keychain)
                name, read = ("secrets", _read_doc) if service == SERVICE else ("ledger", _read_ledger)
                try:
                    self._known[service] = None if text is None else read(_unpadded(text.decode("ascii")))
                except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError, zlib.error):
                    # It doesn't get better by waiting. No ledger item: the database is the truth. No secrets: lost.
                    diagnostics.log("link.item_damaged", lvl="error", item=name)
                    self._known[service] = None
            return self._known[service]

    def _store(self, service, doc, write):
        with self._lock:
            self._load(service)                 # NewerItem: nothing is written over what a newer build keeps there
            self._known.pop(service)            # a write that fails half-way is read again, not assumed
            write()
            self._known[service] = doc

    def _store_ledger(self, doc):
        data = _ledger_bytes(doc)
        self._store(LEDGER_SERVICE, doc, lambda: _keychain.set_bytes(LEDGER_SERVICE, self.account, data,
                                                                     keychain=self.keychain))


def _put_back(ledger, store):
    """True when the data folder is older than the ledger item, which knows a step the database doesn't. Only `forget`
    writes the item before the database, by one step and with the database already at "leaving"."""
    if ledger is None or not store.behind(ledger.ledger):
        return False
    return not (ledger.main is None and store.meta("status") == "leaving" and ledger.ledger == store.ledger() + 1)


def stamp(data_dir) -> int | None:
    """The number in the data folder's `link-sync`: the database's `ledger` as the last barrier given one wrote it
    (core.full_sync: ASCII digits and a newline, and nothing else; §3.3, §0A A27). A barrier given none leaves it as it
    is. None when the file is missing, empty or unreadable, or holds anything but such a number."""
    try:
        with open(Path(data_dir) / STAMP, "rb") as file:
            data = file.read(_STAMP_MAX)
    except OSError:
        return None
    text = data.strip()
    return int(text) if len(data) < _STAMP_MAX and text.isdigit() else None


def _stamped(data_dir, ledger):
    return ledger is not None and stamp(data_dir) == ledger.ledger


def came_along(row) -> bool:
    """True when the sign-in of this account (a row of `accounts`) came with a copied Mac and its owner has not decided
    what becomes of it: the row is frozen and has the mark `copied` in its flags (§6.11)."""
    return bool((row["flags"] or {}).get("copied"))


def _waiting(row) -> bool:
    """Whether the account of this row of `accounts` waits for the owner: another Mac brought it, and nobody has
    accepted it here yet (`flags.brought`, §3.3; §0A A18, A21, A23). `accepted` says when, or true."""
    brought = (row["flags"] or {}).get(BROUGHT)
    return isinstance(brought, dict) and not brought.get("accepted")


def _others(hw, own):
    """True when an item with this `hw` was written by another Mac than the one with `own`; without one nobody knows."""
    return None not in (hw, own) and hw != own


def _rows_to_put_right(store, ledger, accounts, epoch_of, vault_is_current):
    """Standing.rows of a data folder put back: each row of `accounts` ({ref: row}) that the ledger item speaks for.

    An account that is here has to have the sign-in it got with its epoch. The sign-in itself is asked for that, because
    often only the database is put back, beside today's vault. One without an epoch, as an older build saves it, goes by
    its link row, or is today's when `vault_is_current`: only the database was put back."""
    epochs = {account_ref(row["provider"], row["identity"]): row["epoch"] for row in store.accounts()}
    rows = {}
    for ref, row in accounts.items():
        marked = came_along(row)
        frozen = is_frozen(row) and not marked      # the mark came off when the owner decided, and the copy is older
        if ref in ledger.out:
            mark = ledger.out[ref]
            if mark.epoch:
                rows[row["id"]] = ("away" if mark.to is not None else
                                   "here" if vault_is_current and ledger.main is None else "signin")
            elif not frozen:                    # a frozen one is no business of the link: its sign-in may be on its way
                rows[row["id"]] = "away"        # from a PC, with the record there already
        elif ref in ledger.held:
            epoch, saved = ledger.held[ref].epoch, epoch_of(row) if epoch_of is not None else None
            same = saved == epoch if saved is not None else vault_is_current or epochs.get(ref, 0) == epoch
            rows[row["id"]] = "here" if same else "old"
        elif ledger.main not in (None, ledger.mac) and not frozen:
            rows[row["id"]] = "away"            # given back since: the item of a Linked Mac names all it holds
        elif marked:                            # and any other names what a link ever took: this one is still here
            rows[row["id"]] = "here"
    return rows


def believable(store, mac: str, payload: dict) -> bool:
    """The Main Mac: whether the floor and the epochs in a ctl from Linked Mac `mac` can be an honest Mac's (§4.3 step
    3). A note that says more is dropped whole, so that no Mac can use the epochs up in one jump. One that was just
    added, and of which nothing fresh was heard yet, may come from a link that had a high floor: it is believed, and
    the epochs in the same note are measured from it."""
    floor, said = store.epoch_floor(), payload["floor"]
    if store.peer(mac)["heard"] is None and said <= protocol.FLOOR_FIRST_MAX:
        floor = max(floor, said)
    epochs = [item["epoch"] for part in ("moves", "answers", "holdings") for item in payload[part]]
    return max([said, *epochs]) <= floor + protocol.EPOCH_STEP_MAX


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

    def believes(self, echo: int) -> bool:
        """Whether a peer can honestly have accepted a note of ours with this number (§4.3 step 3). A note that says
        more is dropped whole, so that no peer can use the numbers up in one jump."""
        with self._lock:
            self._start()
            return echo <= min(self._last + protocol.ECHO_STEP_MAX, protocol.SEQ_MAX)

    def jump(self, echo: int) -> None:
        """A peer has accepted a number of ours above our own counter: this Mac was put back whole, keychain and all
        (§0A A2, F17). The next number is past it. One that `believes` refuses changes nothing."""
        if self.believes(echo):
            with self._lock:
                self._last = max(self._last, echo)

    def _start(self):
        if self._last is None:
            known = self.keyring.load_ledger()
            self._last = self._top = max(0 if known is None else known.seq_block, self.store.seq_block())


# ---- the ledger item's content, from the link's rows ----

def _accounts(store):
    """{account_ref: row} of the Claude Code and Codex accounts in `accounts`."""
    return {account_ref(row["provider"], row["identity"]): row for row in store.store.accounts()
            if row["provider"] in protocol.LINK_PROVIDERS}


def _link_rows(store, known):
    """{account_ref: link row}, without those older than what the item says is here: they came with a copy of the folder
    from before that, so the item knows better (`_remembered`)."""
    rows = {account_ref(row["provider"], row["identity"]): row for row in store.accounts()}
    return {ref: row for ref, row in rows.items() if ref not in known.held or row["epoch"] >= known.held[ref].epoch}


def _remembered(known, rows, accounts):
    """(out, held): the item's own marks that no link row (`rows`) speaks for, of accounts of an earlier link and those
    whose rows an older copy of the folder didn't have. They stay until the account gets a link row: once forgotten, the
    next copy put back would bring back a sign-in that another Mac has. A sign-in that no link took away (epoch 0) is
    forgotten when the account is usable here."""
    return ({ref: mark for ref, mark in known.out.items()
             if ref not in rows and (mark.epoch or ref not in accounts or is_frozen(accounts[ref]))},
            {ref: mark for ref, mark in known.held.items() if ref not in rows})


def _ended(store, known: LedgerDoc | None, hw: str | None) -> LedgerDoc:
    """What the ledger item says once the database's link is over (§3.4): no link and no peers, every account with a
    link row either still here or given away to nobody in particular, and the next step's number. Only the link rows say
    who had it: Stop Linking has made the frozen accounts "v2" again by now. One that was removed here has a link row
    and no account: an old copy must not bring it back. Without a link, on a copied Mac whose link had ended before the
    copy was made, the item stays as it is but for `hw` and the number."""
    known = known or LedgerDoc(store.meta("mac"))
    mac = store.meta("mac") or known.mac
    moves, rows, accounts = store.moves(), _link_rows(store, known), _accounts(store)
    out, held = {account_ref(move["provider"], move["identity"]): OutMark(None, move["epoch"], None)
                 for move in moves if move["state"] == "sent"}, {}
    for ref, row in rows.items():
        if ref in out:
            continue
        if row["holder"] == mac and ref in accounts:
            held[ref] = HeldMark(None, row["epoch"], None, row["status"])
        else:
            out[ref] = OutMark(None, max(1, row["epoch"]), None)        # 0 would mean: no link took it
    also_out, also_held = _remembered(known, {**out, **held}, accounts)
    out.update({ref: OutMark(None, mark.epoch, None) for ref, mark in also_out.items()})
    for ref, mark in also_held.items():
        if mark.epoch:                          # one that never moved can't be on another Mac either
            held[ref] = replace(mark, origin=None, move=None)
    return LedgerDoc(mac, None, max(known.ledger, store.ledger()) + 1, max(known.seq_block, store.seq_block()),
                     _floor(store, known, rows, moves), {}, out, _waits(held, accounts), hw)


def _waits(held, accounts):
    """`held` with the sixth element as each account's row says it now; one this folder has no row for keeps what the
    item said. The rows are the item's ground in this too: a restore marks them from the item before `record` runs."""
    return {ref: replace(mark, waits=_waiting(accounts[ref])) if ref in accounts else mark
            for ref, mark in held.items()}


def _floor(store, known, rows, moves):
    return max(known.epoch_floor, store.epoch_floor(), *(item["epoch"] for item in (*rows.values(), *moves)))


def _from_database(store, known: LedgerDoc | None, hw: str | None) -> LedgerDoc:
    """What the ledger item must say now. `known`, the item as it is, is asked only for what the rows may not say: a
    peer's relay token hash, the move behind an account once that move's own row is gone (pruned, or lost), and the
    accounts that have no link row (`_remembered`).

    Who has a sign-in is `link_accounts.holder`, which changes when a move closes (§6.3, §6.4), with two exceptions: a
    move that is `sent` is away whatever the row says, and one still `freezing` is here, since nothing was sent. But the
    retire of an account that another Mac has is about a login typed here by hand, and not about that Mac's (§6.14).
    Any other frozen account isn't here, also when its link row says so: that row came with an older copy.

    What is held names the move that brought it at the row's epoch: a take, or the Main Mac's own Add, a delivery to
    itself that ends `aborted` once its sign-in has its place and carries the epoch the row got then (§6.5; §0A A24
    point 3). One that ended so without a place has an epoch no row has."""
    meta = store.all_meta()
    mac, main, known = meta["mac"], meta["main"], known or LedgerDoc(meta["mac"])
    moves, rows, accounts = store.moves(), _link_rows(store, known), _accounts(store)
    peers = {}
    for peer in store.peers():
        before = known.peers.get(peer["mac"])
        peers[peer["mac"]] = PeerMark(peer["name"], peer["x25519"], peer["ed25519"],
                                      peer["info"].get("token_sha256") or (before.token_sha256 if before else None))
    out, staying, took = {}, set(), {}
    for move in moves:
        ref = account_ref(move["provider"], move["identity"])
        if move["state"] == "sent":
            out[ref] = OutMark(move["receiver"], move["epoch"], move["id"], (move["fingerprint"] or "")[:16] or None)
        elif move["state"] == "freezing" and move["kind"] != "deliver" and (        # a delivery was never one here
                move["kind"] != "retire" or ref not in rows or rows[ref]["holder"] == mac):
            staying.add(ref)
        elif move["state"] == "took":
            took[ref, move["side"], move["epoch"]] = move
        elif (move["kind"], move["giver"], move["receiver"], move["state"]) == ("deliver", mac, mac, "aborted"):
            took[ref, "receiver", move["epoch"]] = move
    here = {ref for ref, row in accounts.items() if ref in staying or not is_frozen(row)}
    held = {}
    for ref, row in rows.items():
        if ref in out:
            continue
        epoch = row["epoch"]
        if ref in here and (row["holder"] == mac or ref in staying):
            move, before = took.get((ref, "receiver", epoch)), known.held.get(ref)
            if before is None or before.epoch != epoch:
                before = HeldMark(None, epoch, None, "held")
            held[ref] = HeldMark(move["giver"] if move else before.origin, epoch, move["id"] if move else before.move,
                                 row["status"])
        elif mac == main or ref not in here:    # another Mac's, nobody's or removed: no old copy may bring it back
            epoch, by = max(1, epoch), None     # 0 would mean: no link took it
            if mac == main:
                move, before = took.get((ref, "giver", epoch)), known.out.get(ref)
                by = move["id"] if move else before.move if before is not None and before.epoch == epoch else None
            out[ref] = OutMark(row["holder"], epoch, by)
    also_out, also_held = _remembered(known, {**rows, **out}, accounts)
    out.update({ref: replace(mark, fingerprint=None) for ref, mark in also_out.items()})
    held.update(also_held)
    for ref in accounts:                        # what no link row has here
        if ref in out or ref in held:
            continue
        if ref not in here:
            out[ref] = OutMark(None, 0, None)               # still on a PC
        elif mac != main:
            held[ref] = HeldMark(None, rows[ref]["epoch"] if ref in rows else 0, None, "unmerged")  # signed in by hand
    return LedgerDoc(mac, main, store.ledger(), max(known.seq_block, store.seq_block()),
                     _floor(store, known, rows, moves), peers,
                     {ref: replace(mark, to=mark.to if mark.to in peers else None) for ref, mark in out.items()},
                     {ref: replace(mark, origin=mark.origin if mark.origin in peers else None)
                      for ref, mark in _waits(held, accounts).items()}, hw)


# ---- bytes ----

def _doc_bytes(doc):
    return _json({"v": FORMAT, "mac": doc.mac, "x25519": _b64(doc.x25519), "ed25519": _b64(doc.ed25519),
                  "relay_token": _b64(doc.relay_token), "group": doc.group, "role": doc.role, "carrier": doc.carrier,
                  "hw": doc.hw})


def _read_doc(data):
    value = _versioned(data)
    keys, linked = [_unb64(value[name]) for name in ("x25519", "ed25519")], value["group"] is not None
    if protocol.HEX32.fullmatch(value["mac"]) is None or None in keys or (
            value["hw"] is not None and protocol.SHA256_HEX.fullmatch(value["hw"]) is None) or (
            linked and (protocol.HEX32.fullmatch(value["group"]) is None or value["role"] not in protocol.PEER_ROLES
                        or value["carrier"]["kind"] not in protocol.CARRIER_KINDS)):
        raise ValueError("not this Mac's keys")
    return KeyringDoc(value["mac"], *keys, _unb64(value["relay_token"]), value["group"], value["role"],
                      value["carrier"], value["hw"])


def _ledger_bytes(doc):
    place = {mac: index for index, mac in enumerate(doc.peers)}
    return zlib.compress(_json({
        "v": FORMAT, "mac": _hex_b64(doc.mac), "main": _hex_b64(doc.main), "hw": _hex_b64(doc.hw),
        "ledger": doc.ledger, "seq": doc.seq_block, "floor": doc.epoch_floor,
        "peers": [[_hex_b64(mac), peer.name, _b64(peer.x25519), _b64(peer.ed25519), _hex_b64(peer.token_sha256)]
                  for mac, peer in doc.peers.items()],
        "out": [[ref, place.get(mark.to), mark.epoch, _hex_b64(mark.move), mark.fingerprint]
                for ref, mark in doc.out.items()],
        "held": [[ref, place.get(mark.origin), mark.epoch, _hex_b64(mark.move), mark.status, 1 if mark.waits else None]
                 for ref, mark in doc.held.items()]}), 9)


def _read_ledger(data):
    value = _versioned(zlib.decompressobj().decompress(data, _LEDGER_MAX))
    peers = {_b64_hex(mac, 16): PeerMark(name, _unb64(x25519), _unb64(ed25519), _b64_hex(token, 32))
             for mac, name, x25519, ed25519, token in value["peers"]}
    macs = list(peers)
    return LedgerDoc(_b64_hex(value["mac"], 16), _b64_hex(value["main"], 16), int(value["ledger"]), int(value["seq"]),
                     int(value["floor"]), peers,
                     {ref: OutMark(None if to is None else macs[to], int(epoch), _b64_hex(move, 16), fingerprint)
                      for ref, to, epoch, move, fingerprint in value["out"]},
                     {ref: HeldMark(None if origin is None else macs[origin], int(epoch), _b64_hex(move, 16), status,
                                    _read_waits(waits))
                      for ref, origin, epoch, move, status, *waits in value["held"]}, _b64_hex(value["hw"], 32))


def _read_waits(found):
    """The sixth element of a `held` entry, as the rest after its fifth: 1 or null. An entry with five, as the builds
    of 2.4 before §0A A18 wrote it, says that the account doesn't wait."""
    if found not in ([], [None]) and (len(found) != 1 or type(found[0]) is not int or found[0] != 1):
        raise ValueError("not a mark of an account that waits")
    return found == [1]


def _versioned(data):
    value = json.loads(data)
    if isinstance(value["v"], int) and value["v"] > FORMAT:
        raise NewerItem()
    if value["v"] != FORMAT:
        raise ValueError("no version of this item")
    return value


def _json(value):
    return json.dumps(value, separators=(",", ":")).encode("ascii")


def _b64(data):
    return None if data is None else base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unpadded(text):
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def _unb64(text, size=32):
    if text is None:
        return None
    data = _unpadded(text)
    if len(data) != size:
        raise ValueError("not a key, an id or a hash of this size")
    return data


def _hex_b64(text):
    return None if text is None else _b64(bytes.fromhex(text))


def _b64_hex(text, size):
    return None if text is None else _unb64(text, size).hex()
