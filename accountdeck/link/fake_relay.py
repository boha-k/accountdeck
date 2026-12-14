"""A loopback HTTP server that implements the relay's API (SPEC §4.11) in plain Python, for tests.

It must pass the same conformance items as `relay/worker.js` (tests/test_link_relay.py), so it makes the same checks in
the same order: change them together. Like the Worker, it reads a request's body only once the checks that come before
it passed (§4.11): a token that hasn't the shape of one leaves the body unread, and the connection ends after the
answer. It listens on 127.0.0.1 on a free port (never 53157 or 53147), registers itself with
`providers.http.register_test_host` (safe mode only), and holds the setup token's SHA-256, never the token. It logs
nothing.

`hub` is the carrier.MemoryHub that keeps its notes, so the same faults apply: lost, doubled, late and held-back notes
between two Macs, and `fail_next` for any request ("unreachable" hangs up without an answer, "protocol" is a 500). To
choose the seed, set `hub` before `start`. `clock` is what ages invites, notes and the rate limit; a held GET waits in
real time. `forget` makes it lose a link.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import http.server
import json
import math
import re
import socket
import socketserver
import sys
import threading
import time
import traceback
from types import SimpleNamespace
import urllib.parse

from ..config import DEFAULT_PORT, V1_PORT
from ..providers.http import register_test_host, unregister_test_host
from .carrier import FAILURES, MemoryHub, is_mac
from .protocol import HEX32, INVITE_MEMBER, NOTE_MAX, SHA256_HEX, SLOTS, WAIT

JSON_MAX = 4096
BODY_MAX = 4 * NOTE_MAX              # more than this is not read: the connection ends after the answer
INVITE_TTL_MAX = 3600.0
CALLS_A_MINUTE = 240                 # per member; a held GET counts once
NOTE_AGE_MAX = 30 * 86400.0          # a note nobody replaced for this long is deleted
LIMITS = {"member": 9, "invite": 2}  # per group: the Main Mac with 8 Linked Macs, and open invites

_GROUP = r"/v1/g/(?P<group>[^/]+)"
_ROUTES = [(re.compile(path), methods) for path, methods in (
    (r"/v1/health", {"GET": "health"}),
    (r"/v1/groups", {"POST": "create_group"}),
    (_GROUP, {"DELETE": "delete_group"}),
    (_GROUP + r"/members", {"GET": "list_members"}),
    (_GROUP + r"/members/(?P<mac>[^/]+)", {"PUT": "set_member", "DELETE": "remove_member"}),
    (_GROUP + r"/slots/(?P<recipient>[^/]+)/(?P<slot>[^/]+)", {"PUT": "put_note"}),
    (_GROUP + r"/inbox", {"GET": "inbox"}),
)]
_IDS = {"group": HEX32.fullmatch, "mac": is_mac, "recipient": is_mac, "slot": SLOTS.__contains__}
_AFTER = re.compile(r"[0-9]{1,15}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")       # every member's token: 32 bytes in base64url without padding
_WAIT = re.compile(r"-?[0-9]{1,9}(\.[0-9]{1,9})?")


class _Refused(Exception):
    def __init__(self, status, error, *, retry_after=None):
        self.status, self.error, self.retry_after = status, error, retry_after


class _HangUp(Exception):
    """The connection ends without an answer."""


@dataclass
class _Member:
    sha256: str
    kind: str                        # "member" | "invite"
    expires: float | None            # on `clock`


@dataclass
class _Group:
    admin: str
    members: dict[str, _Member]
    calls: dict[str, list[float]] = field(default_factory=dict)      # mac -> when it called within the last minute
    gone: bool = False


class FakeRelay:
    hub = None          # the MemoryHub whose faults apply; set by start()

    def __init__(self, *, setup_token: str, clock=time.time):
        self.clock = clock
        self._setup_sha256 = hashlib.sha256(setup_token.encode()).hexdigest()
        self._groups: dict[str, _Group] = {}
        self._server = self._thread = None
        self._port = 0               # after the first start, the same one again
        self._stopping = False

    def start(self) -> str:
        """Starts serving; returns its base URL (http://127.0.0.1:<port>), registered as a test host. After `stop` it
        starts again at the same address with everything it had, like a relay that was away."""
        self.hub = self.hub or MemoryHub()
        self._stopping = False
        server = _Server(self, self._port)
        while server.server_port in (V1_PORT, DEFAULT_PORT):
            server.server_close()
            server = _Server(self, 0)
        self._port = server.server_port
        try:
            register_test_host(f"127.0.0.1:{self._port}")
        except BaseException:
            server.server_close()
            raise
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, args=(0.02,), name="ad2-fake-relay", daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self._port}"

    def stop(self) -> None:
        """Stops serving and unregisters the test host; returns once the server thread ended, and every connection
        with it. A held GET ends without an answer."""
        server, self._server = self._server, None
        if server is None:
            return
        unregister_test_host(f"127.0.0.1:{self._port}")
        server.shutdown()
        self._thread.join()
        server.server_close()
        with self.hub.changed:
            self._stopping = True
            self.hub.changed.notify_all()
        server.hang_up()

    def forget(self, group: str, *, deleted: bool = True) -> None:
        """Makes the relay lose a link, for a test of what the Macs do then. As if its Main Mac had deleted it: 410 from
        then on, and its id can't be made again. With `deleted=False`, as if the relay had never had it (one set up
        anew, with nothing): 401 from then on, and it may be made again. Either way its notes are gone and a held GET
        ends."""
        with self.hub.changed:
            link = self._groups[group]
            if deleted:
                link.gone = True
            else:
                del self._groups[group]
            link.members.clear()
            self.hub.discard(group, lambda *_note: True)
            self.hub.changed.notify_all()

    # ---- the API: each returns (status, JSON or None) or raises _Refused ----
    def answer(self, method, target, headers, read):
        """`read()` gives the request's body; it is called only by a route that wants one, after its earlier checks."""
        failure = self.hub.next_failure()
        if failure == "unreachable":
            raise _HangUp
        if failure:
            raise _Refused(FAILURES[failure], "internal" if failure == "protocol" else failure,
                           retry_after=1 if failure == "rate_limited" else None)
        path, _, query = target.partition("?")
        if path != "/v1/health" and "Authorization" not in headers:
            raise _Refused(401, "auth")
        match, methods = next(((match, methods) for pattern, methods in _ROUTES if (match := pattern.fullmatch(path))),
                              (None, None))
        if match is None:
            raise _Refused(404, "not_found")
        if method not in methods:
            raise _Refused(405, "method")
        ids = match.groupdict()
        if not all(_IDS[name](value) for name, value in ids.items()):
            raise _Refused(400, "bad_request")
        query = {name: values[0] for name, values in urllib.parse.parse_qs(query, keep_blank_values=True).items()}
        return getattr(self, f"_{methods[method]}")(SimpleNamespace(headers=headers, read=read, query=query, **ids))

    def _health(self, _call):
        return 200, {"ok": True, "api": 1}

    def _create_group(self, call):
        if not hmac.compare_digest(hashlib.sha256((_bearer(call) or "").encode()).hexdigest(), self._setup_sha256):
            raise _Refused(401, "auth")
        fields = _fields(call.read())
        group, admin, sha256 = fields.get("group"), fields.get("admin"), fields.get("admin_token_sha256")
        if not (_is(HEX32, group) and _is(HEX32, admin) and _is(SHA256_HEX, sha256)):
            raise _Refused(400, "bad_request")
        with self.hub.changed:
            if group in self._groups:            # also one that was deleted: an id is used once
                raise _Refused(409, "conflict")
            self._groups[group] = _Group(admin, {admin: _Member(sha256, "member", None)})
            self.hub.number(admin)
        return 201, {"group": group}

    def _delete_group(self, call):
        caller = _caller(call)
        with self.hub.changed:
            group = self._enter(call.group, caller, only_admin=True)
            group.gone = True
            group.members.clear()
            self.hub.discard(call.group, lambda *_note: True)
            self.hub.changed.notify_all()
        return 204, None

    def _list_members(self, call):
        caller = _caller(call)
        with self.hub.changed:
            group = self._enter(call.group, caller, only_admin=True)
            return 200, {"members": [{"mac": mac, "kind": member.kind, "expires": member.expires}
                                     for mac, member in group.members.items()]}

    def _set_member(self, call):
        caller = _caller(call)
        fields = _fields(call.read())
        sha256, kind, ttl = fields.get("token_sha256"), fields.get("kind"), fields.get("ttl")
        if INVITE_MEMBER.fullmatch(call.mac):
            sound = kind == "invite" and type(ttl) in (int, float) and 0 < ttl <= INVITE_TTL_MAX
        else:
            sound = kind == "member" and ttl is None
        if not sound or not _is(SHA256_HEX, sha256):
            raise _Refused(400, "bad_request")
        with self.hub.changed:
            group = self._enter(call.group, caller, only_admin=True)
            if call.mac == group.admin:
                raise _Refused(403, "forbidden")
            alike = sum(member.kind == kind for member in group.members.values())
            if call.mac not in group.members and alike >= LIMITS[kind]:
                raise _Refused(409, "conflict")
            group.members[call.mac] = _Member(sha256, kind, None if ttl is None else self.clock() + ttl)
            self.hub.number(call.mac)
            self.hub.changed.notify_all()        # whoever waits with an older token
        return 204, None

    def _remove_member(self, call):
        caller = _caller(call)
        with self.hub.changed:
            group = self._enter(call.group, caller, only_admin=True)
            if call.mac == group.admin:
                raise _Refused(403, "forbidden")
            if call.mac in group.members:
                self._forget(call.group, call.mac)
        return 204, None

    def _put_note(self, call):
        caller = _caller(call)
        note = call.read()
        if len(note) > NOTE_MAX:
            raise _Refused(413, "too_large")
        if not note:
            raise _Refused(400, "bad_request")
        mac = caller[0]
        with self.hub.changed:
            group = self._enter(call.group, caller)
            if mac == group.admin:
                allowed = call.recipient != group.admin
            else:
                allowed = call.recipient == group.admin and (
                    call.slot == "join" or group.members[mac].kind == "member")
            if not allowed:
                raise _Refused(403, "forbidden")
            if call.recipient not in group.members:
                raise _Refused(404, "not_found")
            return 200, {"version": self.hub.put(call.group, mac, call.recipient, call.slot, note, now=self.clock())}

    def _inbox(self, call):
        mac, sha256 = caller = _caller(call)
        after, wait = call.query.get("after", "0"), call.query.get("wait", "0")
        if not _AFTER.fullmatch(after) or not _WAIT.fullmatch(wait):
            raise _Refused(400, "bad_request")
        after, wait = int(after), min(max(float(wait), 0.0), WAIT)
        with self.hub.changed:
            group = self._enter(call.group, caller)

            def ended():
                member = group.members.get(mac)
                return self._stopping or member is None or member.sha256 != sha256
            items = self.hub.inbox(call.group, mac, after, wait, ended)
            if self._stopping:
                raise _HangUp
            if group.gone:
                raise _Refused(410, "gone")
            if ended():
                raise _Refused(401, "auth")
        return 200, {"version": items[-1].version if items else after, "items": [
            {"from": item.sender, "slot": item.slot, "version": item.version,
             "note": base64.b64encode(item.note).decode()} for item in items]}

    def _enter(self, group_id, caller, *, only_admin=False):
        """The group `caller` (its Mac id and its token's SHA-256) may use, or why not. Called with the hub held."""
        group, now = self._groups.get(group_id), self.clock()
        if group is not None and group.gone:
            raise _Refused(410, "gone")
        if group is None:
            raise _Refused(401, "auth")
        for mac, member in list(group.members.items()):
            if member.expires is not None and member.expires <= now:
                self._forget(group_id, mac)
        self.hub.discard(group_id, lambda _sender, _recipient, at: at <= now - NOTE_AGE_MAX)
        mac, sha256 = caller
        member = group.members.get(mac)
        if member is None or not hmac.compare_digest(member.sha256, sha256):
            raise _Refused(401, "auth")
        calls = group.calls[mac] = [at for at in group.calls.get(mac, ()) if at > now - 60]
        if len(calls) >= CALLS_A_MINUTE:
            raise _Refused(429, "rate_limited", retry_after=math.ceil(calls[0] + 60 - now))
        calls.append(now)
        if only_admin and mac != group.admin:
            raise _Refused(403, "forbidden")
        return group

    def _forget(self, group_id, mac):
        """Takes a member out: its token, the notes it sent or was sent, and its waiting requests."""
        group = self._groups[group_id]
        del group.members[mac]
        group.calls.pop(mac, None)
        self.hub.discard(group_id, lambda sender, recipient, _at: mac in (sender, recipient))
        self.hub.changed.notify_all()


def _is(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _bearer(call):
    match = re.fullmatch(r"(?i:bearer) ([\x21-\x7e]+)", call.headers.get("Authorization") or "")
    return match[1] if match else None


def _caller(call):
    """Who says to be calling: (Mac id, SHA-256 of the token's bytes). `_enter` finds out whether it is true. A token
    that hasn't the shape of one gets no further than no token: in the Worker, it never reaches a link's object."""
    mac = call.headers.get("X-AD2-Mac")
    if mac is not None and not is_mac(mac):
        raise _Refused(400, "bad_request")
    text = _bearer(call) or ""
    if mac is None or not _TOKEN.fullmatch(text):
        raise _Refused(401, "auth")
    return mac, hashlib.sha256(base64.urlsafe_b64decode(text + "=")).hexdigest()


def _fields(body):
    """The fields of a JSON body; none when it is too long or not an object, so every check on a field fails."""
    try:
        fields = json.loads(body) if len(body) <= JSON_MAX else None
    except (ValueError, RecursionError):
        fields = None
    return fields if isinstance(fields, dict) else {}


# ---- HTTP ----
class _Server(http.server.ThreadingHTTPServer):
    request_queue_size = 64

    def __init__(self, relay, port):
        super().__init__(("127.0.0.1", port), _Handler)
        self.relay = relay
        self.open = {}               # handler thread -> its connection, kept alive between requests

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)         # HTTPServer's own also looks up the host's name
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        thread = threading.Thread(target=self.process_request_thread, args=(request, client_address),
                                  name="ad2-fake-relay-call", daemon=True)
        self.open[thread] = request
        thread.start()

    def shutdown_request(self, request):
        super().shutdown_request(request)
        self.open.pop(threading.current_thread(), None)

    def hang_up(self):
        for thread, connection in list(self.open.items()):
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass                 # it ended by itself
            thread.join()

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), ConnectionError):         # a client that left is no error
            super().handle_error(request, client_address)


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    wbufsize = -1                    # headers and body leave together

    def _serve(self):
        size, body = int(self.headers.get("Content-Length") or 0), None

        def read():
            nonlocal body
            if body is None:
                body = self.rfile.read(min(size, BODY_MAX))
            return body
        retry_after = None
        try:
            status, answer = self.server.relay.answer(self.command, self.path, self.headers, read)
        except _HangUp:
            self.close_connection = True
            return
        except _Refused as exc:
            status, answer, retry_after = exc.status, {"error": exc.error}, exc.retry_after
        except Exception:
            traceback.print_exc()    # a mistake in here: shown to whoever runs the test, not to the client
            status, answer = 500, {"error": "internal"}
        if size > BODY_MAX or (size and body is None):
            self.close_connection = True     # what is left of the body would be taken for the next request
        text = b"" if answer is None else json.dumps(answer, separators=(",", ":")).encode()
        self.send_response_only(status)
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        if text:
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(text)))
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(text)

    do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = do_OPTIONS = do_PATCH = _serve

    def log_message(self, *_args):
        pass
