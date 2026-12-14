"""The carrier interface (SPEC §4.10) and two carriers: a shared folder (§4.12) and an in-memory hub for tests and the
rig. P2 fills them; P0 fixes the interface. The relay carrier is in relay.py, its loopback stand-in in fake_relay.py.

A carrier keeps one current note per (sender, recipient, slot): a put replaces the earlier one (latest wins), and a
fetch returns what is new or changed since the last fetch.

Threads: only `ad2-link` fetches. Every other method may be called from any thread, also while that fetch waits, so the
relay carrier keeps a second connection for them. (§4.10 says only `ad2-link` calls a carrier, but a Mac that waits 25 s
in its fetch could then not send the request it was just given, which §5.4 wants at the relay at once.)

HTTP answers map to CarrierError kinds: a connection failure or timeout "unreachable"; 401 and 403 "auth"; 410
"gone"; 413 "too_large"; 429 "rate_limited" (with Retry-After); anything else "protocol".
"""
from __future__ import annotations

import abc
from dataclasses import dataclass
from pathlib import Path

from .protocol import SLOTS  # noqa: F401  (re-exported: the carrier's slot names)

ERROR_KINDS = ("unreachable", "auth", "gone", "too_large", "rate_limited", "protocol")


@dataclass(frozen=True)
class InboxItem:
    sender: str          # 32-hex Mac id, or "invite-<16 hex>" for a joining Mac
    slot: str            # one of SLOTS
    note: bytes
    version: int         # carrier order, compared only within one carrier


class CarrierError(Exception):
    """A carrier request that failed; `kind` is one of ERROR_KINDS, `status` the HTTP status when there was one,
    `retry_after` the seconds a 429 asked for."""

    def __init__(self, kind: str, *, status: int | None = None, retry_after: float | None = None):
        if kind not in ERROR_KINDS:
            raise ValueError(f"Unknown carrier error kind {kind!r}")
        super().__init__(kind if status is None else f"{kind} ({status})")
        self.kind, self.status, self.retry_after = kind, status, retry_after


class Carrier(abc.ABC):
    """Where the Macs leave notes for each other. The administration methods are called on the Main Mac; the folder
    and memory carriers accept them and do nothing."""
    kind: str                                   # "relay" | "folder" | "memory"

    @abc.abstractmethod
    def put(self, recipient: str, slot: str, note: bytes) -> None:
        """Leaves `note` for `recipient` in `slot`, replacing this Mac's earlier note there."""

    @abc.abstractmethod
    def fetch(self, wait: float) -> list[InboxItem]:
        """The slots addressed to this Mac that are new or changed since the last call (every current one on the
        first), in carrier order. Returns as soon as there is something, or after `wait` seconds (0: at once)."""

    @abc.abstractmethod
    def health(self) -> dict:
        """{"ok": bool, "ms": int, "detail": str}; never raises."""

    @abc.abstractmethod
    def close(self) -> None:
        """Ends a waiting fetch, which then returns [], and frees the connections."""

    @abc.abstractmethod
    def create_group(self, setup_token: str) -> None:
        """Creates this link's group with this Mac as its admin (relay: POST /v1/groups with the setup token)."""

    @abc.abstractmethod
    def add_member(self, mac: str, token_sha256: str, *, invite: bool, ttl: float | None) -> None:
        """Lets `mac` (or "invite-<16 hex>" with `invite`, for `ttl` seconds) use the group; only the token's hash is
        sent."""

    @abc.abstractmethod
    def remove_member(self, mac: str) -> None:
        """Stops `mac`'s token at once and deletes the slots it sent or was sent."""

    @abc.abstractmethod
    def delete_group(self) -> None:
        """Deletes the group; every later request for it fails with "gone"."""


class FolderCarrier(Carrier):
    """Notes as files in `<root>/AccountDeck2 Link <first 8 hex of the group>/slots/<sender>~<recipient>~<slot>.note`,
    written to a temporary file, fsynced and renamed into place. A fetch returns at once (no long-poll); files whose
    (st_ino, st_size, st_mtime_ns) changed count as changed; other names (a sync service's conflict copies) are
    ignored. Membership is folder access."""
    kind = "folder"

    def __init__(self, root: Path, group: str, mac: str):
        self.root, self.group, self.mac = Path(root), group, mac

    def put(self, recipient, slot, note):
        raise NotImplementedError("FolderCarrier.put: P2")

    def fetch(self, wait):
        raise NotImplementedError("FolderCarrier.fetch: P2")

    def health(self):
        raise NotImplementedError("FolderCarrier.health: P2")

    def close(self):
        raise NotImplementedError("FolderCarrier.close: P2")

    def create_group(self, setup_token):
        raise NotImplementedError("FolderCarrier.create_group: P2")

    def add_member(self, mac, token_sha256, *, invite, ttl):
        raise NotImplementedError("FolderCarrier.add_member: P2")

    def remove_member(self, mac):
        raise NotImplementedError("FolderCarrier.remove_member: P2")

    def delete_group(self):
        raise NotImplementedError("FolderCarrier.delete_group: P2")


class MemoryHub:
    """The shared store of every MemoryCarrier of one test, with faults that apply to all of them: drop a note with
    probability p, deliver one twice, hand older notes back after newer ones within `window`, cut two Macs off from
    each other, and fail the next `count` requests with a CarrierError of `kind`. `seed` makes the faults repeat."""

    def __init__(self, *, seed: int = 0):
        self.seed = seed

    def drop(self, p: float) -> None:
        raise NotImplementedError("MemoryHub.drop: P2")

    def duplicate(self, p: float) -> None:
        raise NotImplementedError("MemoryHub.duplicate: P2")

    def reorder(self, window: int) -> None:
        raise NotImplementedError("MemoryHub.reorder: P2")

    def partition(self, a: str, b: str, on: bool = True) -> None:
        raise NotImplementedError("MemoryHub.partition: P2")

    def fail_next(self, kind: str, count: int = 1) -> None:
        raise NotImplementedError("MemoryHub.fail_next: P2")


class MemoryCarrier(Carrier):
    """One Mac's view of a MemoryHub; `fetch(wait)` waits on the hub's condition, never on the wall clock alone."""
    kind = "memory"

    def __init__(self, hub: MemoryHub, group: str, mac: str):
        self.hub, self.group, self.mac = hub, group, mac

    def put(self, recipient, slot, note):
        raise NotImplementedError("MemoryCarrier.put: P2")

    def fetch(self, wait):
        raise NotImplementedError("MemoryCarrier.fetch: P2")

    def health(self):
        raise NotImplementedError("MemoryCarrier.health: P2")

    def close(self):
        raise NotImplementedError("MemoryCarrier.close: P2")

    def create_group(self, setup_token):
        raise NotImplementedError("MemoryCarrier.create_group: P2")

    def add_member(self, mac, token_sha256, *, invite, ttl):
        raise NotImplementedError("MemoryCarrier.add_member: P2")

    def remove_member(self, mac):
        raise NotImplementedError("MemoryCarrier.remove_member: P2")

    def delete_group(self):
        raise NotImplementedError("MemoryCarrier.delete_group: P2")
