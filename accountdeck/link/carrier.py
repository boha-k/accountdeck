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
from collections.abc import Callable, Iterable
import contextlib
from dataclasses import dataclass
import errno
import heapq
import itertools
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
LINK_JSON_MAX = 4096                     # link.json holds some 50 bytes: {"api": 1, "group": "<32 hex>"}
FOLDER_FETCH_MAX = 64                    # one fetch reads at most so many notes (a full link's inbox has 34)...
FOLDER_FETCH_BYTES = 34 * NOTE_MAX       # ... and bytes: that inbox at its largest. The rest comes with the next fetch
FOLDER_LOOK_MAX = 100_000                # names one fetch looks at: a link's folder holds some dozens
_TEMPORARY = re.compile(r"\.tmp-[0-9a-f]{16}")


class FolderCarrier(Carrier):
    """Notes as files in `<root>/AccountDeck2 Link <first 8 hex of the group>/slots/<sender>~<recipient>~<slot>.note`,
    written to a temporary file, fsynced and renamed into place. A fetch returns at once (no long-poll); files whose
    (st_ino, st_size, st_mtime_ns) changed count as changed; other names (a sync service's conflict copies) are
    ignored. Membership is folder access.

    The folder must be there, with a link.json that names this group; only `create_group` makes it. A chosen folder
    that is missing (a disk not mounted, a sync service signed out) is "unreachable" and never made up: a note left in
    it would reach nobody. Files keep the folder's usual permissions, because the other Mac may use another account;
    what is in them is sealed.

    Whoever can write to the folder is not trusted either (§4.12, §10). The link's folder and its slots/ are opened as
    folders and never followed when they are links: notes would be written into, and old temporary files deleted from,
    some other folder of this Mac's. link.json and the notes are never followed, never waited for when they are pipes,
    and read only up to their limits. One fetch reads at most FOLDER_FETCH_MAX notes and FOLDER_FETCH_BYTES, the
    oldest first; the rest come with the next one. It looks at FOLDER_LOOK_MAX names at most (past them, notes wait
    until the folder has fewer files), and remembers a name only while its file is there. `senders`, when given, is
    called once a fetch for the Macs this one may hear from (its peers and open invites): a file of anybody else is then
    passed over unread and nothing of it is kept, so the files of strangers delay no note. What such a folder can still
    do is what any carrier can: hold notes back, or answer "protocol"."""
    kind = "folder"

    def __init__(self, root: Path, group: str, mac: str, *, senders: Callable[[], Iterable[str]] | None = None):
        super().__init__(group, mac)
        self.root = Path(root)
        self.folder = self.root / link_folder(group)
        self.senders = senders
        self._mine = re.compile(rf"({HEX32.pattern}|{INVITE_MEMBER.pattern})~{mac}~({'|'.join(SLOTS)})\.note")
        self._seen: dict[str, tuple] = {}        # file name -> its (st_ino, st_size, st_mtime_ns) when last read
        self._version = 0

    def put(self, recipient, slot, note):
        self._check(recipient, slot, note)
        with self._working(), self._opened(make_slots=True) as slots:
            _write(slots, slots, f"{self.mac}~{recipient}~{slot}.note", note)

    def fetch(self, wait):
        if self._closed.is_set():
            return []
        with self._working(), self._opened() as slots:
            if slots is None:
                return []                        # nobody has written yet, or the empty folder was not synced
            changed, failed = self._changed(slots)
            found, size = [], 0
            for _when, name, sender, slot, length in changed:
                if size + length > FOLDER_FETCH_BYTES:
                    break
                size += length
                try:
                    if (read := self._read(slots, name)) is not None:
                        found.append((read[0], sender, slot, read[1]))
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
            with self._working(), self._opened():
                pass
        return self._measured(probe)

    def close(self):
        self._closed.set()

    def create_group(self, setup_token):
        with self._working(), contextlib.ExitStack() as opened:
            root = _open_folder(opened, self.root)                   # it has to be there: it is not made
            with contextlib.suppress(FileExistsError):
                os.mkdir(self.folder.name, dir_fd=root)
            folder = _open_folder(opened, self.folder.name, root)
            with contextlib.suppress(FileExistsError):
                os.mkdir("slots", dir_fd=folder)
            slots = _open_folder(opened, "slots", folder)
            try:
                os.stat("link.json", dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                _write(slots, folder, "link.json", json.dumps({"api": 1, "group": self.group}).encode())
            self._find(folder)

    # Who is in the link is decided by the keys alone here: whoever can open the folder can write into it.
    def add_member(self, mac, token_sha256, *, invite, ttl):
        pass

    def remove_member(self, mac):
        pass

    def delete_group(self):
        """Leaves the files: they are sealed, and the last note may still have to reach a Mac that is asleep."""

    @contextlib.contextmanager
    def _opened(self, *, make_slots=False):
        """The link's slots/ as an open folder, after its link.json was found to be this link's; None while there is
        none, unless `make_slots` makes one. The chosen folder may be a link, as the owner chose it; inside it nothing
        is followed."""
        with contextlib.ExitStack() as opened:
            folder = _open_folder(opened, self.folder.name, _open_folder(opened, self.root))
            self._find(folder)
            if make_slots:
                with contextlib.suppress(FileExistsError):
                    os.mkdir("slots", dir_fd=folder)
            try:
                slots = _open_folder(opened, "slots", folder)
            except FileNotFoundError:
                if make_slots:
                    raise
                slots = None
            yield slots

    def _find(self, folder):
        """Makes sure the open folder is this link's: its link.json names this group. Raises OSError when that cannot
        be read; RecursionError, from nesting deeper than this thread's stack, is a link.json that isn't one."""
        try:
            _info, text = _small_file(folder, "link.json", LINK_JSON_MAX)
            made = json.loads(text) if text is not None and len(text) <= LINK_JSON_MAX else None
        except OSError as exc:
            if exc.errno != errno.ELOOP:
                raise
            made = None                          # a link
        except (ValueError, RecursionError):
            made = None
        if not isinstance(made, dict) or made.get("api") != 1 or made.get("group") != self.group:
            raise CarrierError("protocol")

    def _changed(self, slots):
        """([(st_mtime_ns, name, sender, slot, size)] of the FOLDER_FETCH_MAX oldest notes for this Mac that changed
        since they were last read, oldest first; the last OSError or None). Deletes the temporary files older than
        TEMPORARY_AGE, and forgets the names whose files are gone, and those of senders it may not hear from: made-up
        ones are not kept for good."""
        there, failed = set(), []
        heard = None if self.senders is None else frozenset(self.senders())

        def changed(listing):
            for entry in itertools.islice(listing, FOLDER_LOOK_MAX):
                try:
                    if (match := self._mine.fullmatch(entry.name)) and (heard is None or match[1] in heard):
                        info = entry.stat(follow_symlinks=False)
                        there.add(entry.name)
                        if not stat.S_ISREG(info.st_mode) or self._seen.get(entry.name) == _signature(info):
                            continue
                        if 0 < info.st_size <= NOTE_MAX:
                            yield info.st_mtime_ns, entry.name, match[1], match[2], info.st_size
                        else:
                            self._seen[entry.name] = _signature(info)    # empty or too large: passed over unread
                    elif _TEMPORARY.fullmatch(entry.name):
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode) and info.st_mtime < time.time() - TEMPORARY_AGE:
                            os.unlink(entry.name, dir_fd=slots)
                except FileNotFoundError:
                    pass                         # replaced or removed since it was listed: the next fetch sees it
                except OSError as exc:
                    failed.append(exc)
        with os.scandir(slots) as listing:
            oldest = heapq.nsmallest(FOLDER_FETCH_MAX, changed(listing))     # keeps no more than it returns
        self._seen = {name: seen for name, seen in self._seen.items() if name in there}
        return oldest, failed[-1] if failed else None

    def _read(self, slots, name):
        """(st_mtime_ns, note) of a note, else None. Others write here too: should the file have become a link or a
        pipe since it was listed, it is not followed or waited for."""
        info, note = _small_file(slots, name, NOTE_MAX)
        if note is not None and len(note) != info.st_size:
            return None                          # a sync service is writing it in place: the next fetch reads it
        self._seen[name] = _signature(info)
        return (info.st_mtime_ns, note) if note else None

    @contextlib.contextmanager
    def _working(self):
        """Logs one piece of work, and turns what went wrong with a file into "unreachable" (without its path)."""
        if self._closed.is_set():
            raise CarrierError("unreachable")
        started, result, number = time.monotonic(), "ok", None
        try:
            yield
        except CarrierError as exc:
            result = exc.kind
            raise
        except OSError as exc:
            result, number = "unreachable", exc.errno
            raise CarrierError("unreachable") from None
        finally:
            diagnostics.log("link.carrier", "debug" if result == "ok" else "info", kind=self.kind, result=result,
                            status=None, errno=number, ms=round((time.monotonic() - started) * 1000))


def _open_folder(opened, name, within=None):
    """`name` opened as a folder until `opened` (an ExitStack) closes; inside the open folder `within`, when given, and
    then never followed: whoever can write to the shared folder could make a folder of the link a link to another
    folder of this Mac's. Such a link, or a file in the place of a folder, is "protocol"."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | (os.O_NOFOLLOW if within is not None else 0), dir_fd=within)
    except OSError as exc:
        if within is None or exc.errno not in (errno.ENOTDIR, errno.ELOOP):    # macOS says ENOTDIR for a link
            raise
        raise CarrierError("protocol") from None
    opened.callback(os.close, fd)
    return fd


def _small_file(folder, name, limit):
    """(its fstat, its bytes) of the file `name` in the open folder `folder`; the bytes are None unless it is a regular
    file of at most `limit` bytes. A link is not followed (OSError ELOOP), and a pipe is never waited for."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return info, None
        with open(fd, "rb", closefd=False) as stream:
            return info, stream.read(limit + 1)
    finally:
        os.close(fd)


def _write(folder, target, name, data):
    """Writes `data` to a new temporary file in the open folder `folder`, flushes it to the disk and renames it onto
    `name` in the open folder `target`: there whole or not at all."""
    temporary = f".tmp-{secrets.token_hex(8)}"
    try:
        with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=folder),
                  "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=folder)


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
