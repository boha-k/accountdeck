"""The carrier interface (SPEC §4.10) and two carriers: a shared folder (§4.12) and an in-memory hub for tests and the
rig. The relay carrier is in relay.py, its loopback stand-in in fake_relay.py.

A carrier keeps one current note per (sender, recipient, slot): a put replaces the earlier one (latest wins), and a
fetch returns what is new or changed since the last fetch. Notes are sealed (crypto.py): a carrier never looks inside
one, and none is trusted.

Threads: only `ad2-link` fetches. Every other method may be called from any thread, also while that fetch waits, so
the relay carrier keeps a second connection for them. (§4.10 says only `ad2-link` calls a carrier, but a Mac that waits
25 s in its fetch could then not send the request it was just given, which §5.4 wants at the relay at once.)

HTTP answers map to CarrierError kinds: a connection failure or timeout "unreachable"; 401 and 403 "auth"; 410
"gone"; 413 "too_large"; 429 "rate_limited" (with Retry-After); anything else "protocol". An error is only reported:
a carrier deletes and forgets nothing because of one, a 401 or a 410 least of all (§0A A4).
"""
from __future__ import annotations

import abc
import collections
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import random
import re
import secrets
import stat
import threading
import time

from .. import diagnostics
from .crypto import link_folder
from .protocol import HEX32, INVITE_MEMBER, NOTE_MAX, SLOTS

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


def is_mac(mac: str) -> bool:
    """Whether `mac` can name a Mac: its 32-hex id, or "invite-<16 hex>" while it joins."""
    return bool(HEX32.fullmatch(mac) or INVITE_MEMBER.fullmatch(mac))


class Carrier(abc.ABC):
    """Where the Macs leave notes for each other. The administration methods are called on the Main Mac; the folder
    and memory carriers accept them and do nothing, except that a folder is made by `create_group`.

    After `close` a carrier stays closed: a fetch returns [], everything else fails with "unreachable"."""
    kind: str                                   # "relay" | "folder" | "memory"

    def __init__(self, group: str, mac: str):
        if not HEX32.fullmatch(group) or not is_mac(mac):
            raise ValueError("A carrier needs the link's group id and this Mac's id.")     # both end up in paths
        self.group, self.mac = group, mac
        self._closed = threading.Event()

    @abc.abstractmethod
    def put(self, recipient: str, slot: str, note: bytes) -> None:
        """Leaves `note` for `recipient` in `slot`, replacing this Mac's earlier note there."""

    @abc.abstractmethod
    def fetch(self, wait: float) -> list[InboxItem]:
        """The slots addressed to this Mac that are new or changed since the last call (every current one on the
        first), in carrier order. Returns as soon as there is something, or after `wait` seconds (0: at once)."""

    @abc.abstractmethod
    def health(self) -> dict:
        """{"ok": bool, "ms": int, "detail": str}; never raises. `detail` is "" or the CarrierError's text. It says
        whether the carrier itself answers, not whether it still knows this Mac: only a fetch shows that."""

    @abc.abstractmethod
    def close(self) -> None:
        """Ends a waiting fetch, which then returns [], and frees the connections."""

    @abc.abstractmethod
    def create_group(self, setup_token: str) -> None:
        """Creates this link's group with this Mac as its admin (relay: POST /v1/groups with the setup token)."""

    @abc.abstractmethod
    def add_member(self, mac: str, token_sha256: str, *, invite: bool, ttl: float | None) -> None:
        """Lets `mac` (or "invite-<16 hex>" with `invite`, for `ttl` seconds) use the group; only the token's hash is
        sent: SHA-256, in hex, over the bytes that Mac's carrier is given as its token."""

    @abc.abstractmethod
    def remove_member(self, mac: str) -> None:
        """Stops `mac`'s token at once and deletes the slots it sent or was sent."""

    @abc.abstractmethod
    def delete_group(self) -> None:
        """Deletes the group; every later request for it fails with "gone"."""

    @staticmethod
    def _check(recipient: str, slot: str, note: bytes) -> None:
        """The same refusals from every carrier, before anything is sent: an id or a slot that is none (a mistake in
        the caller, and it would become part of a path), and a note no carrier takes."""
        if not is_mac(recipient) or slot not in SLOTS or not note:
            raise ValueError("A note needs a Mac id, a slot and some bytes.")
        if len(note) > NOTE_MAX:
            raise CarrierError("too_large")

    @staticmethod
    def _measured(probe) -> dict:
        started, detail = time.monotonic(), ""
        try:
            probe()
        except CarrierError as exc:
            detail = str(exc)
        return {"ok": not detail, "ms": round((time.monotonic() - started) * 1000), "detail": detail}


# ---- the shared folder ----
TEMPORARY_AGE = 3600.0                   # a temporary file this old was left by a write that never finished
_TEMPORARY = re.compile(r"\.tmp-[0-9a-f]{16}")


class FolderCarrier(Carrier):
    """Notes as files in `<root>/AccountDeck2 Link <first 8 hex of the group>/slots/<sender>~<recipient>~<slot>.note`,
    written to a temporary file, fsynced and renamed into place. A fetch returns at once (no long-poll); files whose
    (st_ino, st_size, st_mtime_ns) changed count as changed; other names (a sync service's conflict copies) are
    ignored. Membership is folder access.

    The folder must be there, with a link.json that names this group; only `create_group` makes it. A chosen folder
    that is missing (a disk not mounted, a sync service signed out) is "unreachable" and never made up: a note left in
    it would reach nobody. Files keep the folder's usual permissions, because the other Mac may use another account;
    what is in them is sealed."""
    kind = "folder"

    def __init__(self, root: Path, group: str, mac: str):
        super().__init__(group, mac)
        self.root = Path(root)
        self.folder = self.root / link_folder(group)
        self._slots = self.folder / "slots"
        self._mine = re.compile(rf"({HEX32.pattern}|{INVITE_MEMBER.pattern})~{mac}~({'|'.join(SLOTS)})\.note")
        self._seen: dict[str, tuple] = {}        # file name -> its (st_ino, st_size, st_mtime_ns) when last read
        self._version = 0

    def put(self, recipient, slot, note):
        self._check(recipient, slot, note)
        with self._working():
            self._find()
            self._slots.mkdir(exist_ok=True)
            self._write(self._slots / f"{self.mac}~{recipient}~{slot}.note", note)

    def fetch(self, wait):
        if self._closed.is_set():
            return []
        with self._working():
            self._find()
            try:
                entries = list(os.scandir(self._slots))
            except FileNotFoundError:
                return []                        # nobody has written yet, or the empty folder was not synced
            found, failed = [], None
            for entry in entries:
                try:
                    if match := self._mine.fullmatch(entry.name):
                        if (read := self._read(entry)) is not None:
                            found.append((read[0], match[1], match[2], read[1]))
                    elif _TEMPORARY.fullmatch(entry.name):
                        if entry.stat(follow_symlinks=False).st_mtime < time.time() - TEMPORARY_AGE:
                            os.unlink(entry)
                except FileNotFoundError:
                    pass                         # replaced or removed since it was listed: the next fetch sees it
                except OSError as exc:
                    failed = exc
            if failed and not found:
                raise failed
        items = []
        for _changed, sender, slot, note in sorted(found):
            self._version += 1
            items.append(InboxItem(sender, slot, note, self._version))
        return items

    def health(self):
        def probe():
            with self._working():
                self._find()
        return self._measured(probe)

    def close(self):
        self._closed.set()

    def create_group(self, setup_token):
        with self._working():
            if not self.folder.is_dir():
                self.folder.mkdir()              # not its parents: the chosen folder has to be there
            self._slots.mkdir(exist_ok=True)
            if not (self.folder / "link.json").exists():
                self._write(self.folder / "link.json", json.dumps({"api": 1, "group": self.group}).encode())
            self._find()

    # Who is in the link is decided by the keys alone here: whoever can open the folder can write into it.
    def add_member(self, mac, token_sha256, *, invite, ttl):
        pass

    def remove_member(self, mac):
        pass

    def delete_group(self):
        """Leaves the files: they are sealed, and the last note may still have to reach a Mac that is asleep."""

    def _find(self):
        """Makes sure the folder is this link's. Raises OSError when it cannot be read."""
        try:
            made = json.loads((self.folder / "link.json").read_bytes())
        except ValueError:
            made = None
        if not isinstance(made, dict) or made.get("api") != 1 or made.get("group") != self.group:
            raise CarrierError("protocol")

    def _write(self, path, data):
        temporary = self._slots / f".tmp-{secrets.token_hex(8)}"
        try:
            with open(temporary, "xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _read(self, entry):
        """(st_mtime_ns, note) of a file that changed since it was last read, else None."""
        info = entry.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or self._seen.get(entry.name) == _signature(info):
            return None
        # Others write here too: should the file have become a link or a pipe by now, it is not followed or waited for.
        with open(os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            sound = 0 < info.st_size <= NOTE_MAX
            note = stream.read(NOTE_MAX + 1) if sound else b""
        if sound and len(note) != info.st_size:
            return None                          # a sync service is writing it in place: the next fetch reads it
        self._seen[entry.name] = _signature(info)
        return (info.st_mtime_ns, note) if sound else None

    @contextlib.contextmanager
    def _working(self):
        """Logs one piece of work, and turns what went wrong with a file into "unreachable" (without its path)."""
        if self._closed.is_set():
            raise CarrierError("unreachable")
        started, result, errno = time.monotonic(), "ok", None
        try:
            yield
        except CarrierError as exc:
            result = exc.kind
            raise
        except OSError as exc:
            result, errno = "unreachable", exc.errno
            raise CarrierError("unreachable") from None
        finally:
            diagnostics.log("link.carrier", "debug" if result == "ok" else "info", kind=self.kind, result=result,
                            status=None, errno=errno, ms=round((time.monotonic() - started) * 1000))


def _signature(info):
    return info.st_ino, info.st_size, info.st_mtime_ns


# ---- in memory, for tests and the rig ----
# The HTTP status behind each kind of failure; FakeRelay answers with it, and "unreachable" is no answer at all.
FAILURES = {"unreachable": None, "auth": 401, "gone": 410, "too_large": 413, "rate_limited": 429, "protocol": 500}


@dataclass
class _Kept:
    """The current note of one (group, recipient, sender, slot)."""
    note: bytes
    version: int
    at: float                        # when it was put, on the clock of FakeRelay
    echo: bytes | None = None        # a fault: what is handed out once more after `note` was...
    echo_version: int = 0            # ... as if it were newer (0 until then)
    held: bool = False               # not handed out because the two Macs were cut off from each other


class MemoryHub:
    """The shared store of every MemoryCarrier of one test, with faults that apply to all of them: drop a note with
    probability p, deliver one twice, hand older notes back after newer ones within `window`, cut two Macs off from
    each other, and fail the next `count` requests with a CarrierError of `kind`. `seed` makes the faults repeat.

    What happens to a note depends on the seed, the fault, the two Macs, the slot and how many notes went there before
    it, and on nothing else: not on threads, time or ids (a Mac counts by when it first appeared on the hub). So the
    same puts with the same seed meet the same faults. A put never shows its fault: like a real sender, it is told
    that all went well.

    `changed` guards everything here and is notified whenever a waiting fetch should look again. FakeRelay keeps its
    notes in a hub too."""

    def __init__(self, *, seed: int = 0):
        self.seed = seed
        self.changed = threading.Condition()
        self._inboxes = collections.defaultdict(dict)    # (group, recipient) -> {(sender, slot): _Kept}
        self._recent = collections.defaultdict(list)     # (group, stream) -> the last notes kept, for `reorder`
        self._puts = collections.Counter()               # stream -> notes put so far
        self._numbers: dict[str, int] = {}
        self._version = 0
        self._drop = self._duplicate = 0.0
        self._window = 0
        self._cut: set[frozenset] = set()
        self._failures = collections.deque()

    # ---- the faults ----
    def drop(self, p: float) -> None:
        """From now on a note is lost with probability `p`; the one before it stays."""
        self._drop = p

    def duplicate(self, p: float) -> None:
        """From now on a note is delivered a second time, as new, with probability `p`."""
        self._duplicate = p

    def reorder(self, window: int) -> None:
        """From now on a note may be followed by an older one of the same slot, up to `window` notes back (how far, or
        not at all, is drawn evenly); 0 turns it off."""
        self._window = window

    def partition(self, a: str, b: str, on: bool = True) -> None:
        """Holds back every note between `a` and `b`, both ways; `on=False` lets the latest ones through."""
        with self.changed:
            pair = frozenset((a, b))
            if on:
                self._cut.add(pair)
                return
            self._cut.discard(pair)
            for (_group, recipient), inbox in self._inboxes.items():
                for (sender, _slot), kept in inbox.items():
                    if kept.held and frozenset((sender, recipient)) == pair:
                        # A new version: the recipient may have been given higher ones from others meanwhile.
                        kept.version, kept.echo_version, kept.held = self._next(), 0, False
            self.changed.notify_all()

    def fail_next(self, kind: str, count: int = 1) -> None:
        """The next `count` requests of any kind, by any Mac, fail with `kind` and change nothing."""
        if kind not in ERROR_KINDS:
            raise ValueError(f"Unknown carrier error kind {kind!r}")
        with self.changed:
            self._failures.extend([kind] * count)

    # ---- the store, for MemoryCarrier and FakeRelay ----
    def next_failure(self) -> str | None:
        """The kind the request being made has to fail with, if a test asked for one."""
        with self.changed:
            return self._failures.popleft() if self._failures else None

    def number(self, mac: str) -> int:
        with self.changed:
            return self._numbers.setdefault(mac, len(self._numbers))

    def put(self, group, sender, recipient, slot, note, *, now=0.0) -> int:
        """Keeps `note` and returns its version, which is never below `now` in ms: the Worker numbers so too."""
        with self.changed:
            version = self._next(int(now * 1000))
            stream = (self.number(sender), self.number(recipient), slot)
            nth = self._puts[stream]
            self._puts[stream] += 1

            def drawn(fault):
                return random.Random(f"{self.seed} {fault} {stream} {nth}").random()
            if drawn("drop") < self._drop:
                return version
            recent, echo = self._recent[group, stream], None
            back = int(drawn("reorder") * (self._window + 1))
            if 0 < back <= len(recent):
                echo = recent[-back]
            elif drawn("duplicate") < self._duplicate:
                echo = note
            recent.append(note)
            del recent[:max(0, len(recent) - self._window)]
            self._inboxes[group, recipient][sender, slot] = _Kept(note, version, now, echo)
            self.changed.notify_all()
            return version

    def inbox(self, group, mac, after, wait=0.0, ended=lambda: False) -> list[InboxItem]:
        """What `mac` may be given above `after`, in carrier order. Waits up to `wait` seconds for something, or until
        `ended()`."""
        until = time.monotonic() + wait
        with self.changed:
            while not (items := self._look(group, mac, after)) and not ended():
                left = until - time.monotonic()
                if left <= 0:
                    break
                self.changed.wait(left)
            return items

    def discard(self, group, unwanted) -> None:
        """Deletes the notes of `group` for which `unwanted(sender, recipient, at)` is true."""
        with self.changed:
            for (owner, recipient), inbox in self._inboxes.items():
                if owner == group:
                    for (sender, slot), kept in list(inbox.items()):
                        if unwanted(sender, recipient, kept.at):
                            del inbox[sender, slot]

    def _look(self, group, mac, after):
        items = []
        for (sender, slot), kept in self._inboxes.get((group, mac), {}).items():
            if frozenset((sender, mac)) in self._cut:
                kept.held = kept.held or kept.version > after
            elif kept.version > after:
                items.append(InboxItem(sender, slot, kept.note, kept.version))
                if kept.echo is not None and not kept.echo_version:
                    kept.echo_version = self._next()
            elif kept.echo_version > after:
                items.append(InboxItem(sender, slot, kept.echo, kept.echo_version))
        return sorted(items, key=lambda item: item.version)

    def _next(self, floor=0):
        self._version = max(self._version + 1, floor)
        return self._version


class MemoryCarrier(Carrier):
    """One Mac's view of a MemoryHub; `fetch(wait)` waits on the hub's condition, never on the wall clock alone."""
    kind = "memory"

    def __init__(self, hub: MemoryHub, group: str, mac: str):
        super().__init__(group, mac)
        self.hub = hub
        self._after = 0
        hub.number(mac)

    def put(self, recipient, slot, note):
        self._check(recipient, slot, note)
        self._request()
        self.hub.put(self.group, self.mac, recipient, slot, bytes(note))

    def fetch(self, wait):
        if self._closed.is_set():
            return []
        self._request()
        items = self.hub.inbox(self.group, self.mac, self._after, wait, self._closed.is_set)
        if items:
            self._after = items[-1].version
        return items

    def health(self):
        return self._measured(self._request)

    def close(self):
        self._closed.set()
        with self.hub.changed:
            self.hub.changed.notify_all()

    def create_group(self, setup_token):
        self._request()

    def add_member(self, mac, token_sha256, *, invite, ttl):
        self._request()

    def remove_member(self, mac):
        self._request()

    def delete_group(self):
        self._request()

    def _request(self):
        kind = "unreachable" if self._closed.is_set() else self.hub.next_failure()
        if kind:
            raise CarrierError(kind, status=FAILURES[kind], retry_after=1.0 if kind == "rate_limited" else None)
