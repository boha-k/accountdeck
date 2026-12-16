"""The relay carrier: HTTPS to the owner's Cloudflare Worker (SPEC §4.10, §4.11).

`http.client.HTTPSConnection` with the default TLS context, no proxy and no redirects; `providers.http.gate(url)`
first, so safe mode refuses every host but a registered loopback test server (fake_relay.FakeRelay), which is the one
place plain HTTP is used. Requests send `User-Agent: AccountDeck/<version>` (Cloudflare turns an unnamed client away
before the Worker runs), `Authorization: Bearer <token, base64url without padding>` and
`X-AD2-Mac: <mac id | invite-<16 hex>>`; group creation sends the setup token instead. A fetch is
`GET /v1/g/{group}/inbox?after={n}&wait={s}` (wait clamped to 0..25), remembering the highest version it was given.
Neither the token, nor a note body, nor the relay host is ever logged.

One call is one request, but for `create_group`, which asks `/v1/health` first: nothing is tried twice here, so what
the service counts (§4.13) is what the relay sees.

What a relay says is not taken on its word (§4.10): an answer is read up to ANSWER_MAX bytes (a longer one is
"too_large") and its JSON values are counted before they are made; a version has at most 15 digits, as the relay takes
back no longer `after`; a Retry-After counts up to RETRY_AFTER_MAX; the setup token goes only to an address whose
`/v1/health` answered as a relay does.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import itertools
import json
import re
import select
import socket
import threading
import time
import urllib.parse

from .. import __version__, diagnostics
from ..config import SafetyViolation
from ..providers.errors import retry_after_seconds
from ..providers.http import _HTTPConnection, _HTTPSConnection, gate    # these also give up on a stuck name lookup
from .carrier import Carrier, CarrierError, InboxItem, is_mac
from .protocol import NOTE_MAX, RETRY_AFTER_MAX, SLOTS, WAIT

KINDS = {401: "auth", 403: "auth", 410: "gone", 413: "too_large", 429: "rate_limited"}     # any other is "protocol"
CONNECT_TIMEOUT = 10.0
WAIT_GRACE = 10.0                # an answer may come this long after the wait that was asked for
IDLE_MAX = 90.0                  # a connection unused for longer is not trusted: a router may have forgotten it
ANSWER_MAX = 16 * 1024 * 1024    # every slot of a full link at its largest is 12 MiB in base64
VALUES_MAX = 1_000               # JSON values in an answer, by its commas and brackets: a full inbox has some 170
VERSION_MAX = 10**15 - 1         # a relay's versions have up to 15 digits (§4.13), and so has the `after` it takes
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class RelayCarrier(Carrier):
    kind = "relay"

    def __init__(self, url: str, group: str, mac: str, token: bytes, *, timeout: float = 30.0):
        super().__init__(group, mac)
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme not in ("https", "http") or not _HOST.fullmatch(parts.hostname or "")
                or parts.path not in ("", "/") or parts.query or parts.fragment or "@" in parts.netloc):
            raise ValueError("A relay's address looks like https://name.account.workers.dev")
        gate(url)
        self.url, self.timeout = url, timeout
        self._token_sha256 = hashlib.sha256(token).hexdigest()
        self._identity = {"Authorization": "Bearer " + base64.urlsafe_b64encode(token).rstrip(b"=").decode(),
                          "X-AD2-Mac": mac}
        self._after = 0
        self._waiting, self._asking = _Line(url), _Line(url)     # the fetch's connection, and everyone else's

    def put(self, recipient, slot, note):
        self._check(recipient, slot, note)
        self._ask("PUT", f"{self._group}/slots/{recipient}/{slot}", bytes(note))

    def fetch(self, wait):
        wait = min(max(wait, 0.0), WAIT)
        path = f"{self._group}/inbox?after={self._after}&wait={wait:.3f}"
        try:
            answer = self._ask("GET", path, line=self._waiting, limit=wait + min(self.timeout, WAIT_GRACE))
        except CarrierError:
            if self._closed.is_set():
                return []
            raise
        items = _items(answer, self._after)
        if items:
            self._after = items[-1].version
        return items

    def health(self):
        return self._measured(self._a_relay)

    def close(self):
        self._closed.set()
        self._waiting.close()
        self._asking.close()

    def create_group(self, setup_token):
        """Fails with "protocol" and status 409 when the relay knows the group already, or knew it and deleted it.
        The setup token goes out only once `/v1/health` has shown a relay at this address, so a mistyped address never
        sees it; one that doesn't answer as a relay is "protocol" without a status (never "auth", which would blame
        the token, and never a 409, which would say the token was right), or "unreachable" or "rate_limited"."""
        if not re.fullmatch(r"[\x21-\x7e]+", setup_token):
            raise CarrierError("auth")           # no header can carry it, and no relay was set up with it
        try:
            self._a_relay()
        except CarrierError as exc:
            if exc.kind in ("unreachable", "rate_limited"):
                raise
            raise CarrierError("protocol") from None
        self._ask("POST", "/v1/groups",
                  {"group": self.group, "admin": self.mac, "admin_token_sha256": self._token_sha256},
                  identity={"Authorization": f"Bearer {setup_token}"})

    def add_member(self, mac, token_sha256, *, invite, ttl):
        self._ask("PUT", f"{self._group}/members/{mac}",
                  {"token_sha256": token_sha256, "kind": "invite" if invite else "member", "ttl": ttl})

    def remove_member(self, mac):
        self._ask("DELETE", f"{self._group}/members/{mac}")

    def delete_group(self):
        self._ask("DELETE", self._group)

    @property
    def _group(self):
        return f"/v1/g/{self.group}"

    def _a_relay(self):
        """Raises a CarrierError unless `/v1/health` answers as a relay of this API does."""
        answer = self._ask("GET", "/v1/health", identity={})
        if not isinstance(answer, dict) or answer.get("ok") is not True or answer.get("api") != 1:
            raise CarrierError("protocol", status=200)

    def _ask(self, method, path, body=None, *, line=None, limit=None, identity=None):
        """One request: the JSON of a 2xx answer (None for a 204), else a CarrierError. `body` is a note or a dict;
        `identity` takes the place of this Mac's own id and token."""
        if self._closed.is_set():
            raise CarrierError("unreachable")
        headers = {"User-Agent": f"AccountDeck/{__version__}", **(self._identity if identity is None else identity)}
        if body is not None:
            note = isinstance(body, bytes)
            headers["Content-Type"] = "application/octet-stream" if note else "application/json"
            body = body if note else json.dumps(body).encode()
        started, status, answer, error = time.monotonic(), None, None, None
        try:
            line = line or self._asking
            status, answer_headers, data = line.ask(method, path, headers, body, limit or self.timeout)
            if not 200 <= status < 300:
                wait = retry_after_seconds(answer_headers.get("Retry-After")) if status == 429 else None
                raise CarrierError(KINDS.get(status, "protocol"), status=status,
                                   retry_after=None if wait is None else min(wait, RETRY_AFTER_MAX))
            answer = None if status == 204 else _json(data)          # an empty 200 is one that was cut off
        except CarrierError as exc:
            error = exc
        except (ValueError, RecursionError):
            error = CarrierError("protocol", status=status)      # an answer, but not the relay's
        if error is None or not self._closed.is_set():           # what `close` cut off is no failure
            diagnostics.log("link.carrier", "info" if error else "debug", kind=self.kind,
                            status=error.status if error else status, result=error.kind if error else "ok",
                            ms=round((time.monotonic() - started) * 1000))
        if error:
            raise error
        return answer


def _json(data):
    """The JSON of an answer. Its values are counted first, by their commas and brackets, for what they would cost:
    15 MiB of `{},` is 400 MB of objects for a moment, and no answer of a relay's has VALUES_MAX values."""
    if data.count(b",") + data.count(b"[") + data.count(b"{") > VALUES_MAX:
        raise ValueError("more values than an answer of a relay's has")
    return json.loads(data)


def _items(answer, after):
    """The notes of an inbox answer. The relay is not trusted: one thing in it that cannot be, and none of it counts.
    A version above VERSION_MAX is one of those: the relay would refuse it back as `after`, and the Mac hear nothing."""
    try:
        items = [InboxItem(one["from"], one["slot"], base64.b64decode(one["note"], validate=True), one["version"])
                 for one in answer["items"]]
        versions = [after, *(item.version for item in items)]
        sound = (all(type(version) is int and version <= VERSION_MAX for version in versions)
                 and answer["version"] == versions[-1]
                 and all(earlier < later for earlier, later in itertools.pairwise(versions))
                 and all(is_mac(item.sender) and item.slot in SLOTS and 0 < len(item.note) <= NOTE_MAX
                         for item in items))
    except (KeyError, TypeError, ValueError):
        sound = False
    if not sound:
        raise CarrierError("protocol", status=200)
    return items


class _Line:
    """One connection to the relay, kept open between requests; one request at a time. `close` may come from any
    thread and ends the request under way."""

    def __init__(self, url):
        parts = urllib.parse.urlsplit(url)
        self._url, self._host, self._port = url, parts.hostname, parts.port
        self._secure = parts.scheme == "https"
        self._turn = threading.Lock()
        self._connection = None          # only the thread whose turn it is opens, uses or drops it
        self._used = 0.0
        self._cut_off = self._closed = False

    def ask(self, method, path, headers, body, limit):
        """(status, headers, body) of the answer, which has to be complete within `limit` seconds. "unreachable" when
        none came or it broke off, "protocol" when it is not HTTP, "too_large" when it is longer than ANSWER_MAX: its
        rest is not read."""
        try:
            with self._turn:
                return self._ask(method, path, headers, body, limit)
        finally:
            if self._closed:
                self._free()

    def close(self):
        self._closed = True
        self._cut()
        self._free()

    def _ask(self, method, path, headers, body, limit):
        # The socket's timeout bounds each read, not their sum: a relay that drips its answer would hold the caller.
        watchdog = threading.Timer(limit, self._cut)
        watchdog.daemon, watchdog.name = True, "ad2-relay-limit"
        self._cut_off = False
        watchdog.start()
        try:
            connection = self._ready(limit)
            if self._closed or self._cut_off:
                raise ConnectionError("cut off before the request")
            connection.sock.settimeout(limit)
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            data = response.read(ANSWER_MAX + 1)
            if len(data) > ANSWER_MAX:           # before its length is looked at: what is left of it is not read
                self._drop()
                raise CarrierError("too_large", status=response.status)
            if response.length or self._cut_off:     # http.client takes headers that end early for whole ones
                raise ConnectionError("the answer broke off")
        except (OSError, http.client.HTTPException, SafetyViolation) as exc:
            self._drop()
            broke_off = self._cut_off or isinstance(exc, (OSError, http.client.IncompleteRead, SafetyViolation))
            raise CarrierError("unreachable" if broke_off else "protocol") from None
        finally:
            watchdog.cancel()
        if connection.sock is None:      # the relay said it closes
            self._connection = None
        self._used = time.time()
        return response.status, response.headers, data

    def _ready(self, limit):
        """The open connection if it is still good, else a new one."""
        if self._connection is not None:
            idle = time.time() - self._used      # the wall clock: the hours this Mac slept count too
            if 0 <= idle < IDLE_MAX and not _readable(self._connection.sock):
                return self._connection
            self._drop()
        gate(self._url)                  # every time: a test server may have stopped, and its port be another's now
        open_one = _HTTPSConnection if self._secure else _HTTPConnection
        self._connection = open_one(self._host, self._port, timeout=min(limit, CONNECT_TIMEOUT))
        self._connection.connect()
        return self._connection

    def _cut(self):
        """Makes the request under way fail, from another thread: its next read finds the end of the stream."""
        self._cut_off = True
        connection = self._connection
        sock = connection.sock if connection is not None else None
        if sock is not None:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)   # not SSLSocket's own, which also drops its TLS state
            except OSError:
                pass

    def _free(self):
        """Drops the connection of a closed line, unless a request is under way: that one does it at its end."""
        if self._turn.acquire(blocking=False):
            try:
                self._drop()
            finally:
                self._turn.release()

    def _drop(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None


def _readable(sock):
    """Whether an idle connection has something to read: it was closed from the other end, or is out of step."""
    poll = select.poll()
    poll.register(sock, select.POLLIN)
    return bool(poll.poll(0))
