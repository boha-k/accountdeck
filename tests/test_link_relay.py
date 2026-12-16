"""The relay of Linked Macs (SPEC §4.11): its conformance items, run against both things that implement it, the client
that talks to it, and the Worker's settings.

`FakeRelay` is checked always. The Worker (relay/worker.js) is checked as well when ACCOUNTDECK_RELAY_URL and
ACCOUNTDECK_RELAY_SETUP_TOKEN name one, on this Mac under `wrangler dev` or deployed (relay/README.md says how). That
takes about two minutes, most of it waiting until Cloudflare has put the link's object out of memory. Every test makes
a group of its own there and deletes it.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import http.client
import io
import json
import os
import pathlib
import re
import socketserver
import threading
import time
import tomllib
import tracemalloc
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.parse

from tests import helpers  # noqa: F401  (turns safe mode on)

from accountdeck.config import DEFAULT_PORT, V1_PORT, SafetyViolation
from accountdeck.link.carrier import CarrierError
from accountdeck.link.fake_relay import FakeRelay
from accountdeck.link.protocol import NOTE_MAX, RETRY_AFTER_MAX
from accountdeck.link.relay import RelayCarrier
from accountdeck.providers.http import gate, register_test_host, unregister_test_host
from tests.test_link_carrier import fate

SETUP = "made-up-setup-token"
WORKER = os.environ.get("ACCOUNTDECK_RELAY_URL", "").rstrip("/")


def new_mac(prefix=""):
    """A Mac as the relay sees it: an id and a token."""
    return SimpleNamespace(id=prefix + os.urandom(8 if prefix else 16).hex(), token=os.urandom(32))


def answer(text, status="200 OK"):
    """The pieces of an HTTP answer with `text` (ASCII) as its body, for a server that misbehaves."""
    return [f"HTTP/1.1 {status}\r\nContent-Length: {len(text)}\r\n\r\n{text}".encode()]


def sha256(token):
    return hashlib.sha256(token).hexdigest()


def b64url(token):
    return base64.urlsafe_b64encode(token).rstrip(b"=").decode()


class Conformance:
    """The list of §4.11, one test per item. The client here is a plain one, so it also reaches a deployed Worker,
    which RelayCarrier must not in safe mode."""

    def setUp(self):
        super().setUp()
        self.begin()
        self.secrets = {self.setup_token}
        self.answered = None             # the headers of the last answer
        self.line, self.used = self.connect(), time.monotonic()
        self.main, self.pro = new_mac(), new_mac()
        self.group = self.new_group(self.main)
        self.assertEqual(self.add(self.pro), (204, None))

    def connect(self, timeout=40):
        parts = urllib.parse.urlsplit(self.url)
        kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        line = kind(parts.hostname, parts.port, timeout=timeout)
        self.addCleanup(line.close)
        return line

    def call(self, method, path, who=None, body=None, *, token=None, named=None, line=None, announced=None):
        """(status, JSON or None) of one request by `who`; `token` and `named` take the place of its token and id, and
        `announced` is the length of a body it announces and never sends. Part of item 20 is checked here, on every
        answer: no secret of any request comes back in it."""
        headers = {"User-Agent": "AccountDeck/conformance"}
        if announced is not None:
            headers["Content-Length"] = str(announced)
        if who is not None:
            self.secrets |= {b64url(who.token), who.token.hex(), sha256(who.token)}
            token = token or b64url(who.token)
            headers["X-AD2-Mac"] = named or who.id
        if token:
            headers["Authorization"] = f"Bearer {token}"
        line = line or self.line
        if line is self.line:
            if time.monotonic() - self.used > 5:
                line.close()             # a server hangs up on a quiet connection; the request opens a new one
            self.used = time.monotonic()
        line.request(method, path, json.dumps(body) if isinstance(body, dict) else body, headers)
        response = line.getresponse()
        self.answered, text = response.headers, response.read().decode()
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        for secret in self.secrets:
            self.assertNotIn(secret, str(response.headers) + text)
        return response.status, json.loads(text) if text else None

    def at(self, *parts):
        return "/".join(("/v1/g", self.group, *parts))

    def new_group(self, main, group=None, *, token=None):
        group = group or os.urandom(16).hex()
        answer = self.call("POST", "/v1/groups", token=token or self.setup_token, body={
            "group": group, "admin": main.id, "admin_token_sha256": sha256(main.token)})
        self.assertEqual(answer, (201, {"group": group}))
        self.addCleanup(self.call, "DELETE", f"/v1/g/{group}", main)
        return group

    def add(self, mac, ttl=None, who=None):
        kind = "invite" if mac.id.startswith("invite-") else "member"
        return self.call("PUT", self.at("members", mac.id), who or self.main,
                         {"token_sha256": sha256(mac.token), "kind": kind, "ttl": ttl})

    def put(self, sender, recipient, slot="ctl", note=b"sealed note"):
        return self.call("PUT", self.at("slots", recipient.id, slot), sender, note)

    def sent(self, *args, **kwargs):
        status, answer = self.put(*args, **kwargs)
        self.assertEqual(status, 200)
        return answer["version"]

    def inbox(self, mac, query="", **kwargs):
        return self.call("GET", self.at("inbox") + query, mac, **kwargs)

    def notes(self, mac, query=""):
        """[(sender, slot, note)] of an inbox."""
        status, answer = self.inbox(mac, query)
        self.assertEqual(status, 200)
        return [(item["from"], item["slot"], base64.b64decode(item["note"])) for item in answer["items"]]

    @contextlib.contextmanager
    def waiting(self, mac, query="?wait=20"):
        """A GET that waits while the block runs: `result()` is then its answer and the seconds it took."""
        line = self.connect()

        def get():
            started = time.monotonic()
            answer = self.inbox(mac, query, line=line)
            return answer, time.monotonic() - started
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(get)
            time.sleep(0.1)
            yield future

    def test_01_health_needs_no_authentication(self):
        self.assertEqual(self.call("GET", "/v1/health"), (200, {"ok": True, "api": 1}))

    def test_02_everything_else_needs_authorization(self):
        for method, path in (("GET", self.at("inbox")), ("POST", "/v1/groups"), ("DELETE", self.at()[:-1]),
                             ("GET", "/v1/nothing"), ("GET", "/")):
            self.assertEqual(self.call(method, path), (401, {"error": "auth"}), path)

    def test_03_a_group_is_made_once_and_with_the_setup_token(self):
        body = {"group": os.urandom(16).hex(), "admin": self.main.id, "admin_token_sha256": sha256(self.main.token)}
        self.assertEqual(self.call("POST", "/v1/groups", token="another-token", body=body), (401, {"error": "auth"}))
        for wrong in ({"group": "x"}, {"admin": "invite-" + "0" * 16}, {"admin_token_sha256": [sha256(b"")]}):
            self.assertEqual(self.call("POST", "/v1/groups", token=self.setup_token, body={**body, **wrong}),
                             (400, {"error": "bad_request"}), wrong)
        self.new_group(self.main, body["group"])
        conflict = (409, {"error": "conflict"})
        self.assertEqual(self.call("POST", "/v1/groups", token=self.setup_token, body=body), conflict)
        self.assertEqual(self.call("DELETE", f"/v1/g/{body['group']}", self.main), (204, None))
        self.assertEqual(self.call("POST", "/v1/groups", token=self.setup_token, body=body), conflict)

    def test_04_malformed_ids_and_slots(self):
        short, capital = self.pro.id[:-1], "A" * 32
        for path in (f"/v1/g/{capital}/inbox", self.at("members", short), self.at("members", "invite-" + "g" * 16),
                     self.at("slots", short, "ctl"), self.at("slots", self.main.id, "other")):
            method = "GET" if path.endswith("inbox") else "PUT"
            self.assertEqual(self.call(method, path, self.main, b"x"), (400, {"error": "bad_request"}), path)
        self.assertEqual(self.inbox(self.pro, named=short), (400, {"error": "bad_request"}))

    def test_05_a_member_is_its_id_and_its_token(self):
        self.assertEqual(self.inbox(self.pro)[0], 200)
        stranger, refused = new_mac(), (401, {"error": "auth"})
        self.assertEqual(self.inbox(stranger), refused)
        self.assertEqual(self.inbox(stranger, named=self.pro.id), refused)
        self.assertEqual(self.inbox(self.pro, named=self.main.id), refused)
        self.assertEqual(self.inbox(self.pro, token="not base64url!"), refused)
        self.assertEqual(self.call("GET", self.at("inbox"), token=b64url(self.pro.token)), refused)    # names no Mac
        self.assertEqual(self.call("GET", f"/v1/g/{os.urandom(16).hex()}/inbox", self.pro), refused)
        self.assertEqual(self.add(self.pro, who=stranger), refused)

    def test_06_only_the_admin_administers(self):
        status, answer = self.call("GET", self.at("members"), self.main)
        self.assertEqual((status, sorted(answer["members"], key=lambda one: one["mac"])), (200, sorted(
            ({"mac": mac.id, "kind": "member", "expires": None} for mac in (self.main, self.pro)),
            key=lambda one: one["mac"])))
        forbidden = (403, {"error": "forbidden"})
        self.assertEqual(self.call("GET", self.at("members"), self.pro), forbidden)
        self.assertEqual(self.add(new_mac(), who=self.pro), forbidden)
        self.assertEqual(self.call("DELETE", self.at("members", self.main.id), self.pro), forbidden)
        self.assertEqual(self.call("DELETE", f"/v1/g/{self.group}", self.pro), forbidden)
        # The admin came with the group and goes with it.
        self.assertEqual(self.call("DELETE", self.at("members", self.main.id), self.main), forbidden)
        self.assertEqual(self.add(self.main), forbidden)

    def test_07_an_invite_may_only_ask_to_join_and_ends(self):
        joining, forbidden = new_mac("invite-"), (403, {"error": "forbidden"})
        for ttl in (None, 0, 3601, "60"):
            self.assertEqual(self.add(joining, ttl=ttl), (400, {"error": "bad_request"}), ttl)
        self.assertEqual(self.add(joining, ttl=1.5), (204, None))
        self.sent(joining, self.main, "join")
        self.sent(self.main, joining, "welcome")
        self.assertEqual(self.notes(joining), [(self.main.id, "welcome", b"sealed note")])
        self.assertEqual(self.put(joining, self.main, "ctl"), forbidden)
        self.assertEqual(self.put(joining, self.pro, "join"), forbidden)
        self.assertEqual(self.call("GET", self.at("members"), joining), forbidden)
        self.assertEqual(self.call("DELETE", f"/v1/g/{self.group}", joining), forbidden)
        self.later(2)
        self.assertEqual(self.inbox(joining), (401, {"error": "auth"}))
        self.assertEqual(self.put(self.main, joining, "welcome"), (404, {"error": "not_found"}))

    def test_08_who_may_write_to_whom(self):
        air, forbidden = new_mac(), (403, {"error": "forbidden"})
        self.add(air)
        self.sent(self.pro, self.main)
        self.sent(self.main, self.pro)
        for sender, recipient in ((self.pro, air), (self.pro, self.pro), (self.pro, new_mac()), (self.main, self.main)):
            self.assertEqual(self.put(sender, recipient), forbidden)
        self.assertEqual(self.put(self.main, new_mac()), (404, {"error": "not_found"}))
        self.assertEqual(self.notes(air), [])

    def test_09_note_sizes(self):
        largest = os.urandom(262_144)
        self.assertEqual(self.put(self.pro, self.main, note=largest + b"x"), (413, {"error": "too_large"}))
        self.assertEqual(self.put(self.pro, self.main, note=b""), (400, {"error": "bad_request"}))
        self.assertEqual(self.notes(self.main), [])
        self.sent(self.pro, self.main, note=largest)
        self.assertEqual(self.notes(self.main), [(self.pro.id, "ctl", largest)])

    def test_10_a_put_replaces_and_versions_only_rise(self):
        versions = [self.sent(self.pro, self.main, note=b"one"), self.sent(self.main, self.pro),
                    self.sent(self.pro, self.main, note=b"two")]
        self.assertEqual(self.notes(self.main), [(self.pro.id, "ctl", b"two")])
        # The highest version goes away with its note; the relay must still know it after a start.
        self.assertEqual(self.call("DELETE", self.at("members", self.pro.id), self.main), (204, None))
        self.rest()
        self.add(self.pro)
        versions.append(self.sent(self.pro, self.main))
        self.rest()
        versions.append(self.sent(self.pro, self.main))
        self.assertEqual(versions, sorted(set(versions)))

    def test_11_the_inbox_gives_what_is_new_to_its_owner(self):
        air = new_mac()
        self.add(air)
        first = self.sent(self.pro, self.main, "deck", b"pro deck")
        second = self.sent(air, self.main, "ctl", b"air ctl")
        self.sent(self.main, air, "ctl", b"not for the Main Mac")
        third = self.sent(self.pro, self.main, "ctl", b"pro ctl")
        status, answer = self.inbox(self.main)
        self.assertEqual((status, answer["version"]), (200, third))
        self.assertEqual([item["version"] for item in answer["items"]], [first, second, third])
        self.assertEqual(self.notes(self.main), [(self.pro.id, "deck", b"pro deck"), (air.id, "ctl", b"air ctl"),
                                                 (self.pro.id, "ctl", b"pro ctl")])
        self.assertEqual(self.notes(self.main, f"?after={second}"), [(self.pro.id, "ctl", b"pro ctl")])
        self.assertEqual(self.inbox(self.main, f"?after={third}"), (200, {"version": third, "items": []}))
        self.assertEqual(self.inbox(self.pro, "?after=7"), (200, {"version": 7, "items": []}))

    def test_12_a_get_waits_until_something_lands(self):
        with self.waiting(self.pro, "?wait=0.5") as nothing:
            self.assertEqual(nothing.result()[0], (200, {"version": 0, "items": []}))
            self.assertGreaterEqual(nothing.result()[1], 0.45)
        before = self.sent(self.main, self.pro, note=b"seen")
        with self.waiting(self.pro, f"?after={before}&wait=20") as held, \
                self.waiting(self.pro, f"?after={before}&wait=20") as another:
            self.rest()
            self.sent(self.pro, self.main)                   # for somebody else
            self.assertFalse(held.done())
            started = time.monotonic()
            version = self.sent(self.main, self.pro, "deck", b"new")
            for waited in (held, another):
                (status, answer), _seconds = waited.result()
                self.assertEqual((status, answer["version"], [item["slot"] for item in answer["items"]]),
                                 (200, version, ["deck"]))
            self.assertLess(time.monotonic() - started, 10)     # woken by the note, not at the end of their 20 s
        with self.waiting(self.pro) as there_already:
            self.assertLess(there_already.result()[1], 10)      # there is something already: not its 20 s

    def test_13_wait_is_clamped_and_after_is_checked(self):
        started = time.monotonic()
        for query in ("?wait=-5", "?wait=0", "?after=0", ""):
            self.assertEqual(self.inbox(self.pro, query), (200, {"version": 0, "items": []}), query)
        self.assertLess(time.monotonic() - started, 10)         # none waits; held, each would take 25 s
        for query in ("?after=-1", "?after=1.5", "?after=x", "?after=", "?wait=soon"):
            self.assertEqual(self.inbox(self.pro, query), (400, {"error": "bad_request"}), query)
        if self.patient:
            with self.waiting(self.pro, "?wait=99") as held:
                self.assertEqual(held.result()[0], (200, {"version": 0, "items": []}))
                self.assertTrue(24.9 < held.result()[1] < 27, held.result()[1])

    def test_14_a_removed_member_is_out_at_once(self):
        self.sent(self.pro, self.main)
        self.sent(self.main, self.pro)
        gone = (204, None)
        with self.waiting(self.pro, f"?after={self.sent(self.main, self.pro)}&wait=20") as held:
            self.assertEqual(self.call("DELETE", self.at("members", self.pro.id), self.main), gone)
            self.assertEqual(held.result()[0], (401, {"error": "auth"}))
        self.assertEqual(self.call("DELETE", self.at("members", self.pro.id), self.main), gone)
        self.assertEqual(self.inbox(self.pro), (401, {"error": "auth"}))
        self.assertEqual(self.notes(self.main), [])
        self.add(self.pro)
        self.assertEqual(self.notes(self.pro), [])
        # A new token replaces the old one, which ends at once too.
        renewed = SimpleNamespace(id=self.pro.id, token=os.urandom(32))
        with self.waiting(self.pro) as held:
            self.add(renewed)
            self.assertEqual(held.result()[0], (401, {"error": "auth"}))
        self.assertEqual((self.inbox(self.pro)[0], self.inbox(renewed)[0]), (401, 200))

    def test_15_a_deleted_group_is_gone_for_good(self):
        gone = (410, {"error": "gone"})
        with self.waiting(self.pro) as held:
            self.assertEqual(self.call("DELETE", f"/v1/g/{self.group}", self.main), (204, None))
            self.assertEqual(held.result()[0], gone)
        self.rest()
        self.assertEqual(self.inbox(self.pro), gone)
        self.assertEqual(self.put(self.main, self.pro), gone)
        self.assertEqual(self.add(self.pro), gone)
        self.assertEqual(self.call("DELETE", f"/v1/g/{self.group}", self.main), gone)

    def test_16_too_many_requests(self):
        with self.waiting(self.pro, "?wait=0.3") as held:
            held.result()                                    # counts once, however long it waits
        for _ in range(239):
            self.assertEqual(self.inbox(self.pro)[0], 200)
        self.assertEqual(self.inbox(self.pro), (429, {"error": "rate_limited"}))
        self.assertTrue(0 < int(self.answered["Retry-After"]) <= 60, self.answered["Retry-After"])
        self.assertEqual(self.inbox(self.main)[0], 200)

    def test_17_how_many_may_take_part(self):
        macs = [new_mac() for _ in range(7)]                 # with the Main Mac and the Pro: nine
        self.assertEqual({self.add(mac)[0] for mac in macs}, {204})
        self.assertEqual(self.add(new_mac()), (409, {"error": "conflict"}))
        self.assertEqual({self.add(new_mac("invite-"), ttl=60)[0] for _ in range(2)}, {204})
        self.assertEqual(self.add(new_mac("invite-"), ttl=60), (409, {"error": "conflict"}))
        self.assertEqual(self.add(macs[0])[0], 204)          # one that is in already
        self.call("DELETE", self.at("members", macs[0].id), self.main)
        self.assertEqual(self.add(new_mac())[0], 204)

    def test_18_a_note_nobody_replaced_for_30_days_is_deleted(self):
        self.sent(self.pro, self.main, "ctl", b"old")
        self.sent(self.pro, self.main, "deck", b"renewed")
        self.later(29 * 86400)
        renewed = self.sent(self.pro, self.main, "deck", b"renewed")
        self.assertEqual(len(self.notes(self.main)), 2)
        self.later(86400 + 60)
        self.assertEqual(self.notes(self.main), [(self.pro.id, "deck", b"renewed")])
        self.assertGreater(self.sent(self.pro, self.main), renewed)

    def test_19_unknown_paths_and_methods(self):
        for path in ("/v1/nothing", "/v2/health", "/", self.at("slots", self.main.id), self.at("inbox", "more")):
            self.assertEqual(self.call("GET", path, self.main), (404, {"error": "not_found"}), path)
        for method, path in (("POST", "/v1/health"), ("GET", "/v1/groups"), ("PUT", f"/v1/g/{self.group}"),
                             ("POST", self.at("members")), ("GET", self.at("members", self.pro.id)),
                             ("GET", self.at("slots", self.main.id, "ctl")), ("DELETE", self.at("inbox"))):
            self.assertEqual(self.call(method, path, self.main), (405, {"error": "method"}), path)

    def test_21_a_token_without_its_shape_goes_no_further(self):
        """Step 2 of the order of checks (§0A A18): a token that isn't 32 bytes in base64url without padding is refused
        before a link's object is reached and before a body is read. So a request that announces a note and never
        sends it is answered at once, also for a link nobody made. Cloudflare itself holds the answer until the note
        has come, and hangs up after 15 seconds without it (seen on December 15, 2026): there the note is sent."""
        token, refused, made_up = self.pro.token, (401, {"error": "auth"}), f"/v1/g/{os.urandom(16).hex()}"
        routes = (("PUT", self.at("slots", self.main.id, "ctl")), ("PUT", self.at("members", new_mac().id)),
                  ("PUT", f"{made_up}/slots/{self.main.id}/ctl"), ("GET", self.at("inbox")),
                  ("GET", f"{made_up}/inbox"), ("DELETE", self.at("members", self.pro.id)))
        for shapeless in (b64url(token[:31]), b64url(token + b"!"), b64url(token) + "=", "AAAA"):
            for method, path in routes:
                note = {} if method != "PUT" else {"announced": NOTE_MAX} if self.early else {"body": bytes(NOTE_MAX)}
                answer = self.call(method, path, self.pro, token=shapeless, line=self.connect(timeout=5), **note)
                self.assertEqual(answer, refused, (shapeless, method, path))
        self.assertEqual(self.notes(self.main), [])
        self.assertEqual(self.notes(self.pro), [])


class FakeRelayTests(Conformance, unittest.TestCase):
    patient, early = False, True
    setup_token = SETUP

    def begin(self):
        self.now = time.time()
        self.relay = FakeRelay(setup_token=SETUP, clock=lambda: self.now)
        self.url = self.relay.start()
        self.addCleanup(self.relay.stop)

    def later(self, seconds):
        self.now += seconds

    def rest(self):
        pass                             # it has nothing to forget

    def test_20_a_500_says_nothing_and_nothing_is_logged(self):
        with contextlib.redirect_stderr(io.StringIO()) as printed, contextlib.redirect_stdout(printed):
            self.sent(self.pro, self.main)
            self.inbox(new_mac())
            self.relay.hub.fail_next("protocol")
            self.assertEqual(self.put(self.pro, self.main), (500, {"error": "internal"}))
        self.assertEqual(printed.getvalue(), "")

    def test_forget_loses_a_link_as_if_deleted_or_never_made(self):
        """For the tests of what the Macs do when the relay lost their link (S15): 410 from then on, as after its Main
        Mac deleted it; with `deleted=False` 401, as on a relay that never had it, which may make it again."""
        gone, refused = (410, {"error": "gone"}), (401, {"error": "auth"})
        again = {"group": self.group, "admin": self.main.id, "admin_token_sha256": sha256(self.main.token)}
        self.sent(self.pro, self.main)
        with self.waiting(self.pro) as held:
            self.relay.forget(self.group)
            self.assertEqual(held.result()[0], gone)
        for answer in (self.inbox(self.main), self.put(self.main, self.pro), self.add(new_mac()),
                       self.call("DELETE", self.at(), self.main)):
            self.assertEqual(answer, gone)
        self.assertEqual(self.call("POST", "/v1/groups", token=SETUP, body=again), (409, {"error": "conflict"}))
        self.group = self.new_group(self.main)
        self.add(self.pro)
        self.sent(self.pro, self.main)
        with self.waiting(self.pro) as held:
            self.relay.forget(self.group, deleted=False)
            self.assertEqual(held.result()[0], refused)
        self.assertEqual(self.inbox(self.main), refused)
        self.new_group(self.main, self.group)
        self.assertEqual(self.notes(self.main), [])


if WORKER:
    class WorkerTests(Conformance, unittest.TestCase):
        """What can't be had from outside: a clock that can be moved, for item 18 and for the stored high-water mark of
        item 10 (a version is at least the time, so the mark shows only when the clock steps back), and a fault inside,
        for the 500 of item 20."""
        patient = True
        early = WORKER.startswith("http://")    # under `wrangler dev`: Cloudflare's edge waits for the body (item 21)
        setup_token = os.environ.get("ACCOUNTDECK_RELAY_SETUP_TOKEN", "")
        url = WORKER

        def begin(self):
            self.assertTrue(self.setup_token, "ACCOUNTDECK_RELAY_SETUP_TOKEN is needed too")

        def later(self, seconds):
            if seconds > 60:
                self.skipTest("a Worker's clock can't be moved")
            time.sleep(seconds)

        def rest(self):
            time.sleep(13)               # an object nobody asks anything for 10 s leaves memory

        def test_the_apps_own_client(self):
            host = urllib.parse.urlsplit(self.url).netloc
            if not host.startswith("127.0.0.1:"):
                self.skipTest("safe mode keeps the app's own client on this Mac")
            register_test_host(host)
            self.addCleanup(unregister_test_host, host)
            main, pro = (RelayCarrier(self.url, self.group, mac.id, mac.token) for mac in (self.main, self.pro))
            for carrier in (main, pro):
                self.addCleanup(carrier.close)
            largest = os.urandom(262_144)
            with ThreadPoolExecutor(1) as pool:
                waiting = pool.submit(pro.fetch, 20)
                time.sleep(0.1)
                pro.put(main.mac, "deck", largest)
                self.assertEqual([item.note for item in main.fetch(5)], [largest])
                self.assertFalse(waiting.done())
                main.put(pro.mac, "deck", largest)
                self.assertEqual([item.note for item in waiting.result()], [largest])
                waiting = pool.submit(pro.fetch, 20)
                time.sleep(0.1)
                main.remove_member(pro.mac)
                with self.assertRaises(CarrierError) as caught:
                    waiting.result()
            self.assertEqual((caught.exception.kind, caught.exception.status), ("auth", 401))


class RelayCarrierTests(unittest.TestCase):
    """The client, against FakeRelay and against servers that do not behave."""

    def setUp(self):
        self.relay = FakeRelay(setup_token=SETUP)
        self.url = self.relay.start()
        self.addCleanup(self.relay.stop)
        self.macs, self.group = [new_mac(), new_mac()], os.urandom(16).hex()
        self.main, self.pro = (self.carrier(mac) for mac in self.macs)
        self.main.create_group(SETUP)
        self.main.add_member(self.pro.mac, sha256(self.macs[1].token), invite=False, ttl=None)

    def carrier(self, mac, url=None, **kwargs):
        carrier = RelayCarrier(url or self.url, self.group, mac.id, mac.token, **kwargs)
        self.addCleanup(carrier.close)
        return carrier

    def refused(self, call, *args):
        with self.assertRaises(CarrierError) as caught:
            call(*args)
        return caught.exception.kind, caught.exception.status

    def test_notes_go_both_ways_while_a_fetch_waits(self):
        with ThreadPoolExecutor(1) as pool:
            started = time.monotonic()
            waiting = pool.submit(self.pro.fetch, 20)
            time.sleep(0.1)
            self.pro.put(self.main.mac, "ctl", b"from the Pro")     # on the second connection
            [item] = self.main.fetch(20)                          # it is there already: no waiting
            self.assertEqual((item.sender, item.slot, item.note), (self.pro.mac, "ctl", b"from the Pro"))
            self.assertFalse(waiting.done())
            self.main.put(self.pro.mac, "deck", b"from the Main Mac")
            self.assertEqual([item.note for item in waiting.result()], [b"from the Main Mac"])
            self.assertLess(time.monotonic() - started, 10)     # no fetch waits out its 20 s
        self.assertEqual((self.main.fetch(0), self.pro.fetch(0)), ([], []))      # each is given once
        self.assertTrue(self.main.health()["ok"])

    def test_close_ends_a_waiting_fetch_and_every_connection(self):
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(self.pro.fetch, 20)
            time.sleep(0.1)
            started = time.monotonic()
            self.pro.close()
            self.assertEqual(waiting.result(), [])
            self.assertLess(time.monotonic() - started, 10)     # close ends it; the relay would answer at 20 s
        self.assertEqual(self.pro.fetch(20), [])
        self.assertEqual(self.refused(self.pro.put, self.main.mac, "ctl", b"x"), ("unreachable", None))
        self.assertIsNone(self.pro._waiting._connection or self.pro._asking._connection)

    def test_every_failure_has_its_kind_and_changes_nothing(self):
        self.main.put(self.pro.mac, "deck", b"seen")
        self.assertEqual(len(self.pro.fetch(0)), 1)
        self.main.put(self.pro.mac, "ctl", b"still there")
        for kind, status in (("unreachable", None), ("auth", 401), ("gone", 410), ("too_large", 413),
                             ("protocol", 500)):
            self.relay.hub.fail_next(kind, 2)
            self.assertEqual(self.refused(self.pro.fetch, 5), (kind, status))
            self.assertEqual(self.pro.health()["ok"], False)
        self.relay.hub.fail_next("rate_limited")
        with self.assertRaises(CarrierError) as caught:
            self.pro.fetch(5)
        self.assertEqual((caught.exception.kind, caught.exception.retry_after), ("rate_limited", 1.0))
        self.assertEqual(self.refused(self.pro.remove_member, self.pro.mac), ("auth", 403))
        self.assertEqual(self.refused(self.main.create_group, SETUP), ("protocol", 409))
        self.assertEqual(self.refused(self.main.create_group, "a token with spaces"), ("auth", None))
        self.assertEqual(self.refused(self.main.put, self.pro.mac, "ctl", bytes(262_145)), ("too_large", None))
        self.assertEqual([item.note for item in self.pro.fetch(0)], [b"still there"])

    def test_a_relay_that_was_away_is_found_again(self):
        self.pro.put(self.main.mac, "ctl", b"before")
        self.relay.stop()
        self.assertEqual(self.refused(self.pro.put, self.main.mac, "ctl", b"lost"), ("unreachable", None))
        self.relay.start()
        self.pro.put(self.main.mac, "ctl", b"after")         # and not "unreachable" because of the old connection
        self.assertEqual([item.note for item in self.main.fetch(0)], [b"after"])
        self.main.remove_member(self.pro.mac)
        self.assertEqual(self.refused(self.pro.fetch, 0), ("auth", 401))
        self.main.delete_group()
        self.assertEqual(self.refused(self.main.fetch, 0), ("gone", 410))

    def test_answers_that_are_not_the_relays(self):
        good = {"from": self.main.mac, "slot": "ctl", "version": 5, "note": "eA=="}
        for pieces in ([b"not HTTP at all\r\n\r\n"], answer("<html>Sign in to this Wi-Fi</html>"),
                       answer("[" * 100_000), answer(""), answer("", "302 Found\r\nLocation: http://127.0.0.1:1/"),
                       *(answer(json.dumps({"version": 5, "items": [{**good, **wrong}]})) for wrong in (
                           {"from": "../x"}, {"slot": "other"}, {"note": ""}, {"note": "?"}, {"version": True},
                           {"version": -5}, {"version": 6})),
                       answer(json.dumps({"version": 9, "items": []}))):
            odd = self.carrier(self.macs[1], self.misbehaving(pieces))
            self.assertEqual(self.refused(odd.fetch, 0)[0], "protocol", pieces[0][:200])
            self.assertEqual(odd._after, 0)
        silent = self.carrier(self.macs[1], self.misbehaving(answer("")))
        self.assertEqual(self.refused(silent.put, self.main.mac, "ctl", b"x"), ("protocol", 200))      # not delivered
        text = json.dumps({"version": 5, "items": [good]})
        for pieces in (answer(text), self.in_chunks(text)):
            fine = self.carrier(self.macs[1], self.misbehaving(pieces))
            self.assertEqual([item.version for item in fine.fetch(0)], [5])

    def test_a_relay_that_breaks_off_or_drips_holds_nobody(self):
        whole = json.dumps({"version": 0, "items": []})
        for cut in ([b'HTTP/1.1 200 OK\r\nContent-Length: 900\r\n\r\n{"version":'], self.in_chunks(whole)[:-1]):
            breaking_off = self.carrier(self.macs[1], self.misbehaving(cut))
            self.assertEqual(self.refused(breaking_off.fetch, 0)[0], "unreachable")
        # A header line every 0.4 s for 36 s, each well within the 1 s a read may take: only the limit on the whole
        # answer ends it. (More lines would not do: http.client stops at 100.)
        drip = self.misbehaving([b"HTTP/1.1 200 OK\r\n", *[b"X-Slow: 1\r\n"] * 90], gap=0.4)
        started = time.monotonic()
        dripped_on = self.carrier(self.macs[1], drip, timeout=1)
        self.assertEqual(self.refused(dripped_on.put, self.main.mac, "ctl", b"x")[0], "unreachable")
        self.assertLess(time.monotonic() - started, 10)

    # What a relay says is not taken on its word (SECURITY-1, "Small ones" and section 5; §4.10).
    def test_an_answer_over_answer_max_is_too_large_and_not_read_to_its_end(self):
        mebibyte = b"x" * 1024 * 1024
        whole = [b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % (17 * len(mebibyte)), *[mebibyte] * 17]
        self.assertEqual(self.refused(self.carrier(self.macs[1], self.misbehaving(whole)).fetch, 0), ("too_large", 200))
        # A gigabyte promised, 17 MiB sent, then nothing: the client stops at ANSWER_MAX, it doesn't wait for the rest.
        # Waiting would hold this fetch of 20 s until its limit, 30 s; the server keeps the connection open longer.
        promised = b"HTTP/1.1 200 OK\r\nContent-Length: 1000000000\r\n\r\n"
        endless = self.misbehaving([promised, *[mebibyte] * 17], stall=60)
        started = time.monotonic()
        self.assertEqual(self.refused(self.carrier(self.macs[1], endless).fetch, 20), ("too_large", 200))
        self.assertLess(time.monotonic() - started, 10)

    def test_an_answer_of_tiny_values_costs_no_more_than_its_size(self):
        text = b'{"version":5,"items":[' + b"{}," * (8 * 1024 * 1024 // 3) + b"{}]}"
        head = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(text)
        tiny = self.carrier(self.macs[1], self.misbehaving([head, text]))
        tracemalloc.start()
        try:
            self.assertEqual(self.refused(tiny.fetch, 0), ("protocol", 200))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 4 * len(text))                 # made into objects, it would be some 25 times its size

    def test_a_version_no_relay_has_is_not_believed(self):
        good = {"from": self.main.mac, "slot": "ctl", "note": "eA=="}
        for version in (10**15, 10**18):                     # 16 digits and more: the relay refuses such an `after`
            odd = self.carrier(self.macs[1], self.misbehaving(answer(json.dumps(
                {"version": version, "items": [{**good, "version": version}]}))))
            self.assertEqual(self.refused(odd.fetch, 0), ("protocol", 200))
            self.assertEqual(odd._after, 0)
        top = self.carrier(self.macs[1], self.misbehaving(answer(json.dumps(
            {"version": 10**15 - 1, "items": [{**good, "version": 10**15 - 1}]}))))
        self.assertEqual([item.version for item in top.fetch(0)], [10**15 - 1])

    def test_retry_after_counts_up_to_an_hour(self):
        for said, waits in (("1000000000000000000", RETRY_AFTER_MAX), ("7", 7.0),
                            ("Fri, 01 Jan 2100 00:00:00 GMT", RETRY_AFTER_MAX)):
            busy = self.carrier(self.macs[1], self.misbehaving(answer("{}", f"429 Too Many\r\nRetry-After: {said}")))
            with self.assertRaises(CarrierError) as caught:
                busy.fetch(0)
            self.assertEqual((caught.exception.kind, caught.exception.retry_after), ("rate_limited", waits), said)

    def test_an_address_without_a_relay_never_sees_the_setup_token(self):
        for pieces in (answer("<html>Sign in to this Wi-Fi</html>"), answer(json.dumps({"ok": True, "api": 2})),
                       answer('{"error":"auth"}', "401 Unauthorized"), answer("{}", "409 Conflict"),
                       answer("{}", "404 Not Found"), []):
            heard = []
            nowhere = self.carrier(self.macs[0], self.misbehaving(pieces, heard=heard))
            self.assertEqual(self.refused(nowhere.create_group, SETUP),
                             ("protocol", None) if pieces else ("unreachable", None), pieces[:1])
            self.assertEqual([request.split(b" ", 2)[:2] for request in heard], [[b"GET", b"/v1/health"]])
            self.assertNotIn(SETUP.encode(), b"".join(heard))

    @staticmethod
    def in_chunks(text):
        """An answer without a length, as a server on the way may send it on; the last piece says that it is whole."""
        return [b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
                *(f"{len(part):x}\r\n{part}\r\n".encode() for part in (text[:9], text[9:])), b"0\r\n\r\n"]

    def misbehaving(self, pieces, gap=0.0, *, heard=None, stall=0.0):
        """The address of a server that reads a request and answers with `pieces`, `gap` seconds apart, then waits up to
        `stall` seconds for the client to hang up. `heard`, a list, gets each request it read, whole."""
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                size, request = 0, []
                while line := self.rfile.readline():
                    request.append(line)
                    if not line.strip():
                        break
                    if line.lower().startswith(b"content-length:"):
                        size = int(line.split(b":")[1])
                request.append(self.rfile.read(size))
                if heard is not None:
                    heard.append(b"".join(request))
                with contextlib.suppress(OSError):           # the client may have had enough
                    for piece in pieces:
                        self.wfile.write(piece)
                        time.sleep(gap)
                    if stall:
                        self.connection.settimeout(stall)
                        self.rfile.read(1)                   # until the client hangs up
        while True:
            server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
            if server.server_address[1] not in (DEFAULT_PORT, V1_PORT):
                break
            server.server_close()
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        host = "127.0.0.1:{}".format(server.server_address[1])
        register_test_host(host)
        for undo in (thread.join, server.server_close, server.shutdown):
            self.addCleanup(undo)
        self.addCleanup(unregister_test_host, host)
        return f"http://{host}"

    def test_the_hubs_faults_are_the_same_through_the_relay(self):
        def over_http(hub):
            self.relay.stop()
            self.relay.hub = hub
            self.relay.start()
            hub.number(self.main.mac)                        # as when it created the group
            return self.main, self.pro
        self.assertEqual(fate(3, over_http), fate(3))

    def test_safe_mode_lets_nothing_but_the_test_server_through(self):
        mac = new_mac()
        for url in ("https://relay.example.workers.dev", "http://127.0.0.1:9"):
            for refuse in (gate, lambda url: self.carrier(mac, url)):
                self.assertRaises(SafetyViolation, refuse, url)
        self.assertTrue(gate(self.url))
        for url in (self.url + "/v1", self.url + "?x=1", self.url.replace("//", "//me:pw@"), "ftp://127.0.0.1", "x"):
            self.assertRaises(ValueError, self.carrier, mac, url)
        with mock.patch("accountdeck.providers.http.safe_mode", return_value=False):
            self.assertFalse(gate("https://relay.example.workers.dev"))
            self.assertRaises(ValueError, gate, self.url)    # outside tests, plain HTTP reaches nothing

    def test_the_log_names_neither_the_relay_nor_a_secret(self):
        with mock.patch("accountdeck.link.relay.diagnostics.log") as log:
            self.pro.put(self.main.mac, "ctl", b"a sealed note")
            self.main.fetch(0)
            self.relay.hub.fail_next("gone")
            self.refused(self.pro.fetch, 0)
        self.assertEqual([call.kwargs["result"] for call in log.call_args_list], ["ok", "ok", "gone"])
        said = str(log.mock_calls)
        for secret in (b64url(self.macs[1].token), b64url(self.macs[0].token), "a sealed note", "127.0.0.1",
                       self.pro.mac, self.group):
            self.assertNotIn(secret, said)


if __name__ == "__main__":
    unittest.main()


class WorkerSettingsTests(unittest.TestCase):
    def test_the_worker_is_deployed_under_a_name_of_its_own(self):
        """The relay's address starts with the Worker's name, so the name gets a random part at deploy (§4.13):
        wrangler.toml holds a placeholder that wrangler refuses (its rule for a name allows no capital letters), and
        step 1 of the README replaces it."""
        folder = pathlib.Path(__file__).resolve().parents[1] / "relay"
        name = tomllib.loads((folder / "wrangler.toml").read_text())["name"]
        self.assertIsNone(re.fullmatch(r"[a-z0-9_][a-z0-9-_]*", name), name)
        placeholder = re.search(r"[A-Z][A-Z-]*", name)[0]
        self.assertTrue(f"s/{placeholder}/$(openssl rand -hex 8)/" in (folder / "README.md").read_text(),
                        "README.md doesn't put a random part in its place")
