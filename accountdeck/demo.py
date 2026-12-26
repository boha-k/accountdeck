"""Demo mode (PLAN §8.3, §11.4): a whole AccountDeck 2 on synthetic data.

`build_demo(root, scenario)` builds one of `fixtures.SCENARIOS` under `root` (a temporary folder) and
returns the started `Engine`; `run.py --demo <scenario>` serves it. Everything the demo touches is
synthetic and inside `root`:

- the machine is `Paths.synthetic(root)` with a Claude Desktop profile (macOS format, under a synthetic
  "Claude Safe Storage" password) and a Codex home that `providers.fake` writes, and
  `procs.FakeProcessController` (an in-memory Mac process table);
- the providers are `FakeClaude` / `FakeCodex` / `DemoCLI` following scripts, so usage moves as the
  virtual clock runs: windows pass their reset, refill and start over, as they would for real accounts;
- the clock is `DemoClock`: real time from a start (`--now`) on, so a demo shows the moment it was
  meant to; tests move it with `advance()`.

The accounts, windows, errors, banners and pending operations of each scenario come from
`fixtures.example_state(scenario)`, the same fixture the dashboard tests render, so the demo and the
fixtures cannot drift apart. The saved accounts are seeded through the real `AccountService` and
`CLIAccounts` (capture and save) and the store, then read by the real engine.
"""
from __future__ import annotations

import copy
import datetime as dt
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import secrets
import threading
import time
from types import SimpleNamespace
import uuid

from . import __version__, alerts, contract, diagnostics, fixtures, intel, needs, rules, switching, updates
from .cli_accounts import login_ends
from .config import Paths, SafetyViolation
from .core import DeckError, FileTransaction, Vault, agy_transaction_key, atomic_write, is_frozen, json_bytes, read_json
from .diagnostics import Manifest
from .engine import Engine
from .link import crypto, pairing, protocol, words
from .link.crypto import normalize_code
from .link.service import LinkService, account_defaults
from .operations import Operation, OperationCancelled
from .procs import FakeProcessController, filetime, is_test_owned_path
from .providers.claude import claim_reset
from .providers.claude_cli import ClaudeCLI, object_file, profile as cli_profile
from .providers.codex import token_state
from .providers.errors import ProviderError
from .switch_cli import CLISwitch
from .providers.fake import (FakeAntigravity, FakeClaude, FakeCodex, FakeStatusSource, ResetLedger, Timeline, agy_record,
                             agy_usage_output, build_fake_home, test_cipher)
from .usage import claude_reset_block, claude_usage, codex_usage
from . import resets as resets_module

__all__ = ["DemoClock", "DemoProcesses", "build_demo", "SCENARIOS"]

SCENARIOS = tuple(fixtures.SCENARIOS)
NAMESPACE = uuid.UUID("6b1d6f0e-3f7a-4d0a-9d55-7a3f2f1c0d11")
REFILL_LAG = 60.0               # a provider reports a passed reset this long afterwards
LATE_REFILL = 150.0             # ... and a reset that had passed when the demo started, this long after the start
FROZEN = 6 * 3600.0             # accounts a scenario shows as stale or broken are not read for this long
LOADING_S = 25.0                # the `loading` scenario's first readings arrive after this long
OUTAGE_S = 600.0                # the `outage` scenario's incident ends after this long
HISTORY_OFFSETS = (1800, 3600, 2 * 3600, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 3 * 86400)
DEFAULT_WINDOWS = {"claude": (("five_hour", 8.0, 10800.0), ("seven_day", 20.0, 400000.0)),
                   "claude_cli": (("five_hour", 8.0, 10800.0), ("seven_day", 20.0, 400000.0)),
                   "codex": (("codex:primary", 10.0, 10000.0), ("codex:secondary", 15.0, 300000.0))}
CODEX_THREADS = ("Refactor the billing module", "Fix the flaky importer test", "Explain the release checklist")
SESSION_KEYS = ("pid", "status", "kind", "entrypoint", "name", "cwd", "updatedAt", "statusUpdatedAt", "procStart", "version")
AGY_EXIT_S = 600.0              # the `antigravity` scenario's running agy closes this long after the start
AGY_SIGNIN_S = 30.0             # someone signs in in the demo's agy sign-in window this long after it opened
AGY_WINDOW_S = 60.0             # ... and that window's agy closes this long after it opened
# The scenarios whose Claude answers read as they do since 2026-11 (`_served`), and what their plans say.
SERVED = ("ultra", "mixed")
PLAN_DATA = {"Ultra": "default_claude_max_20x", "Max": "default_claude_max_5x"}


class DemoClock:
    """Virtual time: real time from `start` on (at `speed` times real speed), plus whatever `advance` added."""

    def __init__(self, start=None, speed=1.0):
        self.start = time.time() if start is None else float(start)
        self.speed = float(speed)
        self._origin, self._offset, self._lock = time.monotonic(), 0.0, threading.Lock()

    def __call__(self):
        with self._lock:
            return self.start + self._offset + (time.monotonic() - self._origin) * self.speed

    def advance(self, seconds):
        with self._lock:
            self._offset += float(seconds)


class _Gate:
    """Holds the fake providers' answers back until the virtual clock reaches `opens` (or the engine stops)."""

    def __init__(self, clock, opens):
        self.clock, self.opens, self.engine = clock, opens, None

    def wait(self):
        for _ in range(1200):        # never longer than a minute of real time
            if self.clock() >= self.opens or (self.engine is not None and self.engine.stopping.is_set()):
                return
            time.sleep(0.05)


class DemoClaude(FakeClaude):
    gate = None

    def _payload(self, profile):
        if self.gate is not None:
            self.gate.wait()
        return super()._payload(profile)


class DemoCodex(FakeCodex):
    gate = None
    refused = None          # refresh token -> (message, code) of a login its scenario shows as signed out
    activity = None

    def _probe(self, work, identity, refresh):
        if self.gate is not None:
            self.gate.wait()
        rates, usage = super()._probe(work, identity, refresh)
        return rates, (self.activity or {}).get(identity, usage)

    def usage(self, profile, **options):
        """A login its scenario shows as signed out stays so: every read of it is refused, the one Codex uses too,
        which a read would otherwise show as live (accounts._read_codex). A new sign-in brings another login."""
        said = (self.refused or {}).get(((profile or {}).get("tokens") or {}).get("refresh_token"))
        if said is not None:
            raise DeckError(*said)
        return super().usage(profile, **options)


class DemoCLI(ClaudeCLI):
    def __init__(self, paths, scripts, clock, ids, ledger=None):
        super().__init__(paths, clock=clock)
        self.timelines = {key: Timeline(script, clock) for key, script in scripts.items()}
        self.ids = ids
        self.ledger = ledger if ledger is not None else ResetLedger(clock)

    def _identity(self, credentials):
        return self.ids.get(credentials["claudeAiOauth"]["accessToken"].removeprefix("demo-access-"))

    def read_resets(self, credentials):
        self.reset_token(credentials)
        return self.ledger.claude_answer(self._identity(credentials))

    def claim_reset(self, credentials, org, grant_id, request_id):
        identity = self._identity(credentials)
        return claim_reset(lambda method, url, *, json_body=None, **_: self.ledger.claude_claim(identity, json_body),
                           self.reset_token(credentials), org, grant_id, request_id)

    def resolve_account(self, credentials, *, timeout=None):
        key = credentials["claudeAiOauth"]["accessToken"].removeprefix("demo-access-")
        return {"accountUuid": self.ids.get(key), "emailAddress": "", "organizationUuid": ""}

    def usage(self, credentials):
        key = credentials["claudeAiOauth"]["accessToken"].removeprefix("demo-access-")
        data = self.ledger.claude_payload(self.ids.get(key), self.timelines[key].current())
        return claude_usage(data, now=self.clock())

    def refresh(self, credentials, *, timeout=None):
        result = copy.deepcopy(credentials)
        result["claudeAiOauth"]["expiresAt"] = (self.clock() + 8 * 3600) * 1000
        result["claudeAiOauth"]["refreshToken"] += "-rotated"
        return result


class DemoProcesses(FakeProcessController):
    """The demo's machine. Opening a folder or a terminal is a no-op that stays inside the demo folder. A process
    given an end on the virtual clock (`ends_at`) exits once the clock passes it, so moving the demo's clock
    (`demo-clock`) can close it."""

    clock = None

    def ends_at(self, pid, when):
        with self._lock:
            self._ends = {**getattr(self, "_ends", {}), pid: when}

    def _tick(self):
        with self._lock:
            super()._tick()
            ends = getattr(self, "_ends", None)
            if ends and self.clock is not None:
                now = self.clock()
                for pid, when in list(ends.items()):
                    if now >= when:
                        del ends[pid]
                        self._exit(pid)

    def add_session(self, name, status, *, since, cwd_name, parent, entrypoint="claude-desktop", version="2.1.284"):
        """A Code-tab session of Claude Desktop whose registry row carries the demo's own timestamps."""
        path = Path(self.paths.claude_profile) / "claude-code" / version / "claude"
        row = self.add_row("claude", path=path, parent=parent)
        self._write_session(row.pid, {
            "pid": row.pid, "sessionId": str(uuid.uuid4()), "cwd": str(Path(self.paths.home) / "projects" / cwd_name),
            "startedAt": int(since * 1000), "procStart": str(row.ctime), "version": version, "kind": "interactive",
            "entrypoint": entrypoint, "name": name, "status": status, "updatedAt": int(since * 1000),
            "statusUpdatedAt": int(since * 1000)})
        return row

    def age(self, pid, started):
        """Backdates a process to `started` (Unix seconds); returns its row."""
        with self._lock:
            row = self._table[pid]
            self._table[pid] = replace(row, ctime=filetime(started))
            return self._table[pid]

    def open_folder(self, path):
        self.calls.append(("open_folder", str(path)))
        if not is_test_owned_path(path):
            raise SafetyViolation("Safe mode: the demo only opens its own folders.")

    def open_terminal(self, cwd, env):
        self.calls.append(("open_terminal", str(cwd)))
        if not is_test_owned_path(cwd):
            raise SafetyViolation("Safe mode: the demo only opens its own folders.")


# ---- usage scripts ----

def _iso(when):
    return None if when is None else dt.datetime.fromtimestamp(when, dt.timezone.utc).isoformat()


def _minutes(key):
    if key in ("five_hour", "codex:primary"):
        return 300
    return 10080 if key.startswith("seven_day") or key == "codex:secondary" else None


def _windows(account, provider, base):
    """[{"key", "used", "reset"}] of an account's last reading (a default one when it has none)."""
    found = [dict(w) for w in account.get("raw_windows") or ()]
    if not found:
        found = [{"key": key, "used": used, "reset": base + reset} for key, used, reset in DEFAULT_WINDOWS[provider]]
    return found


def _claude_payload(windows, credits=(), account=None):
    payload = {w["key"]: {"utilization": w["used"], "resets_at": _iso(w["reset"])} for w in windows}
    spend = next((c for c in credits if c.get("label") == "Usage credits"), None)
    if spend is not None:
        payload["spend"] = {"enabled": bool(spend.get("enabled"))}
    if account is None:
        return payload
    for window in account["windows"] + account["other_windows"]:
        if rules.locked(window) and window["id"] in payload:
            payload[window["id"]]["locked_reason"] = "This limit is locked for this account."
    return _served(payload) if account.get("served") else payload


def _served(payload):
    """A Claude answer as it reads since 2026-11: `five_hour` null unless the account has that limit, the weekly
    limit also as a limits[] row, a model's only as one, and a codename window limits[] does not list."""
    def row(kind, group, value, scope=None):
        return {"kind": kind, "group": group, "percent": value["utilization"], "resets_at": value["resets_at"],
                "severity": "normal", "is_active": kind == "weekly_all", "scope": scope,
                **({"locked_reason": value["locked_reason"]} if kind == "weekly_scoped" and "locked_reason" in value else {})}
    five, weekly, fable = payload.get("five_hour"), payload.get("seven_day"), payload.pop("seven_day_fable", None)
    payload["limits"] = [*([row("session", "session", five)] if five else []),
                         *([row("weekly_all", "weekly", weekly)] if weekly else []),
                         *([row("weekly_scoped", "weekly", fable, {"model": {"id": None, "display_name": "Fable"}, "surface": None})]
                           if fable else [])]
    return {"five_hour": None, **payload, "iguana_necktie": {"utilization": 37.0, "resets_at": (weekly or {}).get("resets_at")}}


def _codex_payload(windows, account=None):
    bucket = {"limitId": "codex"}
    by_key = {w["key"]: w for w in windows}
    for key, slot in (("codex:primary", "primary"), ("codex:secondary", "secondary")):
        if key in by_key:
            w = by_key[key]
            bucket[slot] = {"usedPercent": w["used"], "windowDurationMins": _minutes(key),
                            "resetsAt": None if w["reset"] is None else int(w["reset"])}
    payload = {"rateLimits": bucket}
    if account is None:
        return payload
    blocked = {w["id"]: w["blocked"] for w in account["windows"] + account["other_windows"] if w.get("blocked")}
    reached = next((why for why in blocked.values() if why != "not_allowed"), None)
    if reached:
        bucket["rateLimitReachedType"] = reached
    if "not_allowed" in blocked.values():
        payload["ordinaryUsageAllowed"] = False
    credit = next((c for c in account["credits"] if c.get("label") == "Codex credits"), None)
    if credit is not None:
        bucket["credits"] = {"balance": credit.get("balance"), "unlimited": credit.get("unlimited"),
                             "hasCredits": credit.get("hasCredits")}
    allowance = next((c.get("details") for c in account["credits"] if c.get("label") == "Codex allowance"), None)
    if allowance:
        bucket["individualLimit"] = allowance
    raw = (account.get("_resets_raw") or {}).get("codex")
    if raw is not None:            # the scenario's own answer, credit ids included (fixtures.codex_resets_raw)
        payload["rateLimitResetCredits"] = copy.deepcopy(raw)
    return payload


def _payload(provider, windows, account=None):
    return _codex_payload(windows, account) if provider == "codex" else _claude_payload(
        windows, () if account is None else account["credits"], account)


def _rolling(provider, account, base, windows):
    """A script [(offset, payload)]: the reading as it is now, and each window passing its reset (a
    minute late) and starting over, so a demo left running keeps moving."""
    events = []
    for w in windows:
        minutes = _minutes(w["key"])
        if w["reset"] is None or minutes is None:
            continue
        late = w["reset"] <= base
        offset = LATE_REFILL if late else w["reset"] - base + REFILL_LAG
        if provider == "codex":
            after = {"used": 0.0, "reset": max(w["reset"], base + offset) + minutes * 60}
        elif minutes == 300:
            after = {"used": 0.0, "reset": None}
        else:
            after = {"used": min(w["used"] or 0.0, 3.0), "reset": w["reset"] + minutes * 60}
        events.append((offset, w["key"], after))
    script = [(0.0, _payload(provider, windows, account))]
    for boundary in sorted({offset for offset, _key, _after in events}):
        current = []
        for w in windows:
            change = next((after for offset, key, after in events if key == w["key"] and offset <= boundary), None)
            current.append({**w, **change} if change else dict(w))
        script.append((boundary, _payload(provider, current, account)))
    return script


def _script(provider, account, base, windows):
    """The provider script of one account, by what its scenario says is wrong with it."""
    rolling = _rolling(provider, account, base, windows)
    code = (account.get("error") or {}).get("code")
    if code == "blocked":
        return [(0.0, ProviderError("blocked", http=403))]
    if code not in ("rate_limited", "outage"):
        return rolling
    recover = OUTAGE_S if code == "outage" else max(30.0, (account.get("paused_until") or base) - base + 30.0)
    current = [payload for offset, payload in rolling if offset <= recover][-1]
    return [(0.0, ProviderError(code, http=429 if code == "rate_limited" else 503)), (recover, current)] + [
        entry for entry in rolling if entry[0] > recover]


class _UnheldLock:
    """The owner lock as seen by a second AccountDeck 2: someone else holds it."""
    held = False


# ---- Linked Macs (SPEC §8.5) ----
STEP_S = 3.0                    # what another Mac or the relay does after a click comes this much later...
SESSION_S = 12.0                # ... and the session that holds up a move ends after this
INVITE = protocol.INVITE_PREFIX + "DEM0" * 12        # made up, so it holds nothing; only an answer ever carries it
FOLDER_INVITE = INVITE[:-6] + "F0LDER"                # one for the shared folder: the join asks where it is here
DAY = 86400.0


class _Linked:
    """What is true of a demo's link, for the Mac the demo shows and the Main Mac beside it alike: a scenario of
    fixtures.py as a world (fixtures.world_of), which clicks change. `later` is what comes of a click by itself."""

    def __init__(self, scenario, clock, base):
        self.lock, self.clock, self.world = threading.RLock(), clock, fixtures.world_of(scenario)
        self.links, self.due = [], []
        self.called = {}                # a Mac -> the name it was given in the demo; the world keeps the first one
        self.known = {}                 # identity -> (app, label in the world) of every Claude Code and Codex account
        if self.world["invite"] is not None and "ends" not in self.world["invite"]:
            self.world["invite"]["ends"] = base + self.world["invite"]["expires_at"]
        for mark in self.world["brought"].values():         # when an account was added stays when it was
            mark["began"] = base - mark.pop("since")

    def change(self, change):
        """Runs `change(world)` on a copy that then takes the world's place: no state is made of half a change."""
        with self.lock:
            world = copy.deepcopy(self.world)
            change(world)
            self.world = world
            for link in self.links:
                link.sync()
        for link in self.links:
            link.engine.bump()

    def later(self, seconds, step):
        with self.lock:
            self.due.append((self.clock() + seconds, step))

    def catch_up(self, now):
        """Takes the steps whose time has come, and ends an invite that nobody used."""
        with self.lock:
            ready, self.due = [step for at, step in self.due if at <= now], [one for one in self.due if one[0] > now]
        for step in ready:
            try:
                step()
            except DeckError as error:  # as a real Mac would tell what it could not do
                self.links[0].engine.notice(str(error), "warning", sticky=False)
        invite = self.world["invite"]
        if invite is not None and invite["state"] in ("waiting", "code_needed") and now >= invite["ends"]:
            self.change(lambda world: world["invite"].update(
                state="expired", text=pairing.EXPIRED.format(main=fixtures.MAIN_MAC)))

    def now(self):
        """The world of this moment, with what the Macs of this demo are signed in to."""
        with self.lock:
            world = copy.deepcopy(self.world)
        for link in self.links:
            link.signed_in(world)
        return world

    def link_of(self, mac):
        return next((link for link in self.links if link.me == mac), None)


class _MainMac(Engine):
    """The Main Mac beside a demo's Linked Mac, in the same process: what changes there is news on the Linked Mac."""
    outer = None

    def bump(self):
        super().bump()
        if self.outer is not None:
            self.outer.bump()


class _DemoLink(LinkService):
    """A demo's link. What each Mac is and has stands in `shared`, shown through the functions that make the made-up
    states of fixtures.py, and is written into the link's tables as a real link would have them, for the code that reads
    them (auto-switch, alerts, limit resets). Nothing is sent, sealed or paired. A Linked Mac has its Main Mac beside it,
    a second engine (`theirs`), which runs what is asked of it as a click there would; while the scenario says that it
    can't be reached it is asked nothing, and its deck is the one last heard."""

    def __init__(self, engine, shared, me, records, theirs=None):
        super().__init__(engine)
        self.ready = True                   # put in place after the engine's start: nothing waits for a keychain
        self.shared, self.me, self.theirs = shared, me, theirs
        self.records = records          # saved id -> the sign-in of an account that is on another Mac, for its return
        self.seen, self.views, self.last = None, {}, None
        shared.links.append(self)
        self.sync()

    def recover(self):
        """A demo keeps nothing in a keychain, and its world is always as the scenario says (§6.11 has nothing to put
        right)."""
        return True

    # ---- the link's tables ----
    def sync(self):
        """Writes what is true now into this Mac's link tables."""
        world, store, main = self.shared.world, self.store, fixtures.MAIN_MAC
        self.role = "standalone" if not world["linked"] else "main" if self.me == main else "linked"
        self._name = self._called(self.me)
        with store.transaction():
            store.forget_link()
            if self.role == "standalone":
                return
            store.set_meta(role=self.role, mac=fixtures.mac_id(self.me), name=self._name, main=fixtures.mac_id(main))
            for mac in world["macs"] if self.role == "main" else [main]:
                store.add_peer(fixtures.mac_id(mac), name=self._called(mac), role="linked" if mac != main else "main",
                               x25519=bytes(32), ed25519=bytes(32), pv_min=protocol.PV_MIN, pv_max=protocol.PV_MAX)
            for identity, (app, label) in self.shared.known.items():
                seat = self._seat(world, label)
                holder, move = seat["holder"], seat.get("move")
                if self.role == "main" and label not in world["seats"] or self.role == "linked" and holder != self.me:
                    continue            # at home, and never lent; or not on this Linked Mac
                status = ("unmerged" if seat.get("own") else "held" if holder == self.me else
                          "signin" if holder is None else "lent")
                store.set_account(app, identity, holder=holder and fixtures.mac_id(holder), epoch=1,
                                  keep=bool(seat.get("kept")), status=status)
                if move and holder == self.me:
                    move_id = secrets.token_hex(16)
                    store.add_move(move_id, kind="lend" if self.role == "main" else "return", provider=app, epoch=2,
                                   identity=identity, giver=fixtures.mac_id(self.me), side="giver", state="freezing",
                                   receiver=fixtures.mac_id(move["to"]))
                    store.set_move(move_id, "sent")

    def _seat(self, world, label):
        return fixtures.seat_of(world, self.me, {"label": label})

    def _called(self, mac):
        return self.shared.called.get(mac, mac)

    def _identity(self, key):
        return next(identity for identity, known in self.shared.known.items() if known == key)

    def _row(self, identity):
        return self.engine.store.find(self.shared.known[identity][0], identity)

    def signed_in(self, world):
        """Puts into `world` which of the accounts this Linked Mac has are in use here."""
        if self.role != "linked":
            return
        for identity, (app, label) in self.shared.known.items():
            seat = world["own"].get(label) if label in world["own"] else world["seats"].get(label)
            if seat is not None and seat.get("holder", self.me) == self.me and not seat.get("move"):
                seat["in_use"] = self.engine.active_identity.get(app) == identity

    def ids(self):
        """{(app, label in the world): id} of the Claude Code and Codex accounts this Mac has rows of."""
        known = self.shared.known
        return {known[row["identity"]]: row["id"] for row in self.engine.store.accounts() if row["identity"] in known}

    def _here(self, world, identity):
        seat = self._seat(world, self.shared.known[identity][1])
        return seat["holder"] == self.me and not seat.get("move")

    def _sayer(self):
        """A function that gives a value the names Macs and accounts were given in the demo: the world goes on with the
        first ones."""
        names = {mac: name for mac, name in self.shared.called.items() if mac != name}
        for engine in filter(None, (self.engine, self.theirs)):        # what the Main Mac calls an account counts
            for row in engine.store.accounts():
                label = self.shared.known.get(row["identity"], (None, row["label"]))[1]
                if row["label"] != label:
                    names[label] = row["label"]
        if not names:
            return lambda value: value
        first = re.compile(r"\b(" + "|".join(map(re.escape, sorted(names, key=len, reverse=True))) + r")\b")

        def said(value):
            if isinstance(value, str):
                return first.sub(lambda match: names[match[0]], value)
            if isinstance(value, dict):
                return {key: said(item) for key, item in value.items()}
            return [said(item) for item in value] if isinstance(value, (list, tuple)) else value
        return said

    # ---- what the engine asks of a link ----
    def macs(self):
        world, found = self.shared.world, {}
        if world["linked"]:
            for mac in (fixtures.MAIN_MAC, *world["macs"]):
                found[fixtures.mac_ref(mac)] = {"name": self._called(mac), "this": mac == self.me,
                                                "role": "main" if mac == fixtures.MAIN_MAC else "linked"}
        elif world["join"] or world["connection"] not in ("off", "copied"):        # it has an id (unlinked_scene)
            found[fixtures.mac_ref(self.me)] = {"name": self._called(self.me), "role": "standalone", "this": True}
        return found

    def login_ends(self, row):
        return login_ends(row["flags"])         # as the Mac that has it would say

    def brought(self):
        """The marks of what a Linked Mac added, as the world has them: on the Main Mac, also once it is on its own."""
        if self.me != fixtures.MAIN_MAC:
            return {}
        world, now, ids = self.shared.now(), self.engine.clock(), self.ids()
        return {ids[(mark["provider"], label)]: fixtures.brought_mark(world, label, now)
                for label, mark in world["brought"].items() if (mark["provider"], label) in ids}

    def waiting(self, provider=None):
        if self.me != fixtures.MAIN_MAC:
            return set()
        waits = fixtures.waiting(self.shared.now())
        return {identity for identity, (app, label) in self.shared.known.items()
                if label in waits and provider in (None, app)}

    def deck_refs(self):
        if self.role != "linked":
            return set()
        there = self.theirs.link.ids()
        return {protocol.account_ref(app, identity) for identity, (app, label) in self.shared.known.items()
                if (app, label) in there}

    def reachable(self, within=protocol.REACHABLE_WITHIN):
        return self.role == "linked" and fixtures.reachable(self.shared.world)

    def swap_needed(self, provider, leave):
        """What came of it is the scenario's to say."""

    def tick(self, now, machine):
        self.shared.catch_up(now)
        if self.theirs is not None and self.theirs.thread is None:     # a demo that ticks by hand ticks both Macs
            self.theirs.tick()

    def rows(self, rows):
        """The first thing a state asks for, so everything it shows is made from what is true at this moment."""
        shared, known = self.shared, self.shared.known
        for row in rows:                # an account added in the demo; on a Linked Mac it is this Mac's own
            if row["provider"] in protocol.LINK_PROVIDERS and row["identity"] not in known:
                with shared.lock:
                    known[row["identity"]] = row["provider"], row["label"]
                    if self.role == "linked":
                        shared.world["own"].setdefault(row["label"], {})
        seen = self.seen = SimpleNamespace(world=shared.now(), raw=None, theirs=None, there={}, banners=[],
                                           said=self._sayer())
        if self.role == "linked":
            if self.last is None or fixtures.reachable(seen.world):
                theirs = self.theirs.snapshot()
                raw = self.theirs.raw
                if not fixtures.reachable(seen.world):      # its last deck: the list as it was when that was sent
                    raw = {**raw, "needs": needs.build(theirs, now=theirs["now"] - seen.world["heard"])}
                self.last = raw, theirs, self.theirs.link.ids()
            seen.raw, seen.theirs, seen.there = self.last
            rows = [row for row in rows if row["identity"] not in known or self._here(seen.world, row["identity"])]
        seen.mine = {known[row["identity"]]: row["id"] for row in rows if row["identity"] in known}
        seen.keys = {identifier: key for ids in (seen.there, seen.mine) for key, identifier in ids.items()}
        seen.by_id = {account["id"]: account for account in seen.theirs["accounts"]} if seen.theirs else {}
        return rows

    def state(self, now, *, main=False):
        seen, prefs = self.seen, self.engine.prefs
        if self.role == "linked":
            held = [seen.there[key] for key in seen.mine if key in seen.there]
            scene = fixtures.linked_scene(seen.world, now, {**seen.there, **seen.mine}, seen.theirs, held)
        elif self.role == "main":
            scene = fixtures.main_scene(seen.world, now, seen.mine)
        else:
            scene = fixtures.unlinked_scene(seen.world, now), []
        block, seen.banners = seen.said(scene)
        # `accept_new` is the Main Mac's own setting: on a Linked Mac the deck's (§8.1).
        main = self.theirs.prefs if self.role == "linked" and self.theirs is not None else prefs
        return {**block, "return_minutes": prefs.get("link_return_minutes"), "auto_borrow": prefs.get("link_auto_borrow"),
                "accept_new": main.get("link_accept_new")}

    def banners(self, now, *, main=False):
        return self.seen.banners

    def with_deck(self, raw, now):
        if self.role != "linked":
            return raw
        seen, deck = self.seen, []
        mine = {account["id"]: account for account in raw["accounts"]}
        for theirs in seen.raw["accounts"]:
            key = seen.keys.get(theirs["id"])
            if key is None:
                continue                # Claude Desktop and Antigravity stay on each Mac
            account = mine.pop(seen.mine.get(key), None)
            if account is None:         # only shown here: never in use here, and nothing to do with it but look
                account = {**theirs, "active": False, "switchable": False}
                if theirs["credential"]["state"] == "live":
                    account["credential"] = {**theirs["credential"], "state": "fresh"}
                if (block := theirs["limit_resets"]["block"]) is not None:
                    blocked = resets_module.FROM_MAIN.format(main=self.main_name()) if block["available"] else None
                    account["limit_resets"] = {**theirs["limit_resets"],
                                               "block": {**block, "can_use": False, "blocked": blocked}}
            deck.append({**account, "label": theirs["label"], "sort_order": theirs["sort_order"]})
        return {**raw, "accounts": deck + list(mine.values())}

    def _fields(self, me, seen, account, now):
        """The link fields of `account`, one of the finished state of the Mac `me`."""
        if account["provider"] not in protocol.LINK_PROVIDERS or not account["saved"]:
            return account_defaults()
        key, theirs = seen.keys.get(account["id"]), seen.by_id.get(account["id"])
        told = {**(theirs or account), "label": key[1] if key else account["label"]}
        return seen.said(fixtures.link_fields(seen.world, me, told, now, minutes=self.engine.prefs.get("link_return_minutes")))

    def decorate(self, accounts, now, *, main=False):
        seen, marks = self.seen, self.brought() if self.role == "standalone" else {}
        for account in accounts:
            if self.role != "standalone":
                account.update(self._fields(self.me, seen, account, now))
            else:                           # what another Mac added goes on waiting here (§0A A21 point 3)
                copied = seen.world["connection"] == "copied" and account["owner"] == "moved"
                account.update({**account_defaults(), "place_text": words.copied(fixtures.PRO) if copied else None,
                                "brought": seen.said(marks.get(account["id"]))})

    def count_needs(self, state, now):
        super().count_needs(state, now)
        if self.role == "linked":       # the Main Mac's count is what its view will show
            main = fixtures.MAIN_MAC
            link = {**state["link"], "view": {"ref": fixtures.mac_ref(main), "name": self._called(main), "this": False,
                                              "role": "main"}}
            entry = next(mac for mac in state["link"]["macs"] if mac["role"] == "main")
            entry["needs"] = needs.join(self.seen.raw["needs"], link, now=now, mine=state["needs"])["count"]
            self.views = {**dict(list(self.views.items())[-3:]), state["rev"]: self.seen}

    def main_view(self, own):
        if self.role != "linked":
            return super().main_view(own)
        seen, now = self.views.get(own["rev"], self.seen), own["now"]
        state, _picks = intel.enrich_state(copy.deepcopy(seen.raw), now=now, settings=own["settings"],
                                           recommender_state=self.theirs.prefs.get("recommender_state"))
        state["needs"] = copy.deepcopy(seen.raw["needs"])
        for account in state["accounts"]:
            account.update(self._fields(fixtures.MAIN_MAC, seen, account, now))
        state["providers"]["claude_cli"]["pool"] = contract.terminal_pool(state["accounts"], now)
        return fixtures.main_view(state, own, {identifier: seen.there.get(key) for key, identifier in seen.mine.items()})

    # ---- what the Main Mac is asked (§5.3) ----
    def deck_account(self, body, *, held=False):
        if self.role != "linked":
            return None
        wanted = {body.get("id"), *(body["ids"] if isinstance(body.get("ids"), list) else ())} - {None}
        world, mine = self.shared.world, self.ids()
        for key, identifier in self.theirs.link.ids().items():
            here = self._here(world, self._identity(key))
            if identifier in wanted and not here or held and here and key[1] not in world["own"] and mine.get(key) in wanted:
                return self._sayer()(key[1])
        return None

    def remote(self, name, body, *, query=False):
        if not self.reachable():
            main = self.main_name()
            raise DeckError(words.setting_waits(main) if name == "settings" else words.unreachable(main), "network")
        return self.theirs.link.serve(name, body, fixtures.mac_id(self.me))

    # ---- a sign-in changes Macs ----
    def _find(self, identifier):
        """(identity, app, label in the world) of the account a state names so, on either Mac."""
        theirs = self.theirs.link.ids() if self.theirs is not None else {}
        for key, one in [*theirs.items(), *self.ids().items()]:
            if one == identifier:
                return self._identity(key), *key
        raise DeckError("That account no longer exists.", "not_found")

    def take(self, identity):
        """The sign-in is on this Mac now. Each Mac of a demo has a row of every account it has had, frozen while the
        sign-in is elsewhere."""
        engine, row = self.engine, self._row(identity)
        if (record := self.records.pop(row["id"], None)) is not None:
            engine.vault.put(row["id"], record)
        engine.store.update(row["id"], owner="v2")
        engine.scheduler.request(row["id"], engine.clock())

    def give(self, identity):
        """The sign-in leaves this Mac; an app signed in to it here is signed out."""
        engine, row = self.engine, self._row(identity)
        if engine.active_identity.get(row["provider"]) == identity:
            self._sign_out(row["provider"])
        if not is_frozen(row):
            self.records[row["id"]] = engine.vault.get(row["id"])
            engine.store.update(row["id"], owner="moved")
            engine.vault.remove(row["id"])
            engine.scheduler.forget(row["id"])

    def lose(self, identity, *, owner="moved"):
        """Nobody has the sign-in any more: the account asks for a new one."""
        engine, row = self.engine, self._row(identity)
        if row is None:
            return
        self.records.pop(row["id"], None)
        engine.vault.remove(row["id"])
        engine.store.update(row["id"], owner=owner, credential_state="reauth_required", error_code="reauth_required",
                            error="Sign in again to use this account.",
                            flags={**row["flags"], "error_since": engine.clock(),
                                   **({"health": "needs_signin"} if row["provider"] == "claude_cli" else {})})

    def _sign_out(self, app):
        paths = self.engine.paths
        if app == "codex":
            (Path(paths.codex_home) / "auth.json").unlink(missing_ok=True)
        else:
            Path(paths.claude_cli_credentials).unlink(missing_ok=True)
            config = object_file(paths.claude_user_config, missing=True)
            config.pop("oauthAccount", None)
            atomic_write(paths.claude_user_config, json_bytes(config))
        self.engine.sense_active()

    def _link_borrow(self, body):
        app, main = body.get("provider"), fixtures.MAIN_MAC
        if app not in protocol.LINK_PROVIDERS:
            raise DeckError("Choose Claude Code or Codex.", "invalid")
        if body.get("again") is True:
            self._works_again(self.me, app)
        state = self.engine.snapshot()
        offer = state["link"]["lend"][app]
        wanted = body.get("account") or offer["pick"]
        account = next((one for one in state["accounts"] if one["id"] == wanted), None)
        if account is None:
            raise DeckError(offer["why"] or "That account no longer exists.", "not_found" if wanted else "invalid")
        if "use_here" not in account["link_actions"]:
            raise DeckError(account["lend_block"] or account["place_text"] or "That account is on this Mac already.")
        identity, _app, label = self._find(account["id"])
        if self._row(identity) is None:
            raise DeckError("This demo lends only the accounts it started with.", "unsupported")
        world = self.shared.now()
        old = self._find(body["swap_for"]) if body.get("swap_for") else next(
            ((self._identity((app, one)), app, one) for one, seat in world["seats"].items()
             if seat["holder"] == self.me and not seat.get("move") and (app, one) in self.ids()), None)
        began = self.engine.clock()
        self.theirs.link.give(identity)
        self.shared.change(lambda world: world["seats"].update({label: {"holder": main, "move": {"to": self.me,
                                                                                                    "began": began}}}))
        self.shared.later(STEP_S, lambda: self._came(identity, app, label, old))
        return {"move": fixtures.move_ref(label, main, self.me)}

    def _came(self, identity, app, label, old):
        """A borrowed sign-in is here: this Mac switches to it, and the one it takes the place of goes back."""
        self.take(identity)
        self.shared.change(lambda world: world["seats"].update({label: {"holder": self.me}}))
        engine, row = self.engine, self._row(identity)
        try:
            plan = engine.action("switch-plan", {"provider": app, "id": row["id"]})["plan"]
            engine.action("switch", {"provider": app, "id": row["id"], "plan_id": plan["plan_id"], "consent": "now"})
        except DeckError as error:
            engine.notice(str(error), "warning", sticky=False)
        engine.store.add_alert(alerts.link_alert("moved_here", engine.clock(), account=row["id"], provider=app,
                                                 me=self.name(), label=row["label"], main=self.main_name(),
                                                 minutes=engine.prefs.get("link_return_minutes")))
        if old is not None:
            self.shared.later(STEP_S, lambda: self._goes_back(*old, instead=label))

    def _goes_back(self, identity, app, label, instead=None):
        began, main = self.engine.clock(), fixtures.MAIN_MAC
        if not self._here(self.shared.world, identity):
            return                      # it went meanwhile
        if self.engine.runner.busy:     # a switch to the one that came is under way: it goes once that has ended
            self.shared.later(1, lambda: self._goes_back(identity, app, label, instead))
            return
        self.shared.change(lambda world: world["seats"].update(
            {label: {"holder": self.me, "move": {"to": main, "began": began}}}))
        self.give(identity)

        def arrive(world):
            world["seats"].pop(label, None)
            world["notices"] = [one for one in world["notices"]
                                if one[0] not in ("recall", "keeping") or one[2]["label"] != label]
            if instead:
                world["notices"] = [one for one in world["notices"] if one[0] != "swap"] + [
                    ("swap", app, {"main": main, "old": label, "new": instead})]

        def back():
            if not self.reachable():
                self.shared.later(STEP_S, back)         # it is sent once the Main Mac can be reached
                return
            self.theirs.link.take(identity)
            self.shared.change(arrive)
        self.shared.later(STEP_S, back)

    def _link_give_back(self, body):
        identity, app, label = self._find(body.get("account"))
        seat, anyway = self._seat(self.shared.now(), label), body.get("anyway") is True
        if seat["holder"] != self.me or seat.get("own") or seat.get("move"):
            raise DeckError(seen_said(self, f"This Mac has no sign-in of {label} to give back."))
        if not self.reachable() and not anyway:
            raise DeckError(words.unreachable(self.main_name()), "confirm_required")
        if seat["in_use"] and not anyway:
            self.shared.later(SESSION_S, lambda: self._goes_back(identity, app, label))
            return {"waiting": seen_said(self, f"A {alerts.APP_NAMES[app]} session on {self.name()} is using {label}. "
                                               "It goes back when that session ends; nothing is interrupted.")}
        self._goes_back(identity, app, label)
        return {"move": fixtures.move_ref(label, self.me, fixtures.MAIN_MAC)}

    def _link_keep(self, body):
        label = self._find(body.get("account"))[2]
        if self._seat(self.shared.world, label)["holder"] != self.me or label not in self.shared.world["seats"]:
            raise DeckError(seen_said(self, f"This Mac has no sign-in of {label} from {fixtures.MAIN_MAC} to keep."))
        self.shared.change(lambda world: world["seats"][label].update(kept=body.get("keep") is True))

    def _link_recall(self, body):
        identity, _app, label = self._find(body.get("account"))
        asked, main = body.get("on") is True, fixtures.MAIN_MAC
        holder = self._seat(self.shared.world, label)["holder"]
        if holder in (None, main):
            raise DeckError(seen_said(self, f"No other Mac has {label}."))
        self.shared.change(lambda world: world["seats"][label].update(recalled=asked))

        def home():
            self.take(identity)
            self.shared.change(lambda world: world["seats"].pop(label, None))

        def leave():                    # the session that used it there has ended
            seat, began = self.shared.world["seats"].get(label, {}), self.engine.clock()
            if seat.get("recalled") and not seat.get("move"):
                self.shared.change(lambda world: world["seats"].update(
                    {label: {"holder": holder, "move": {"to": main, "began": began}}}))
                self.shared.later(STEP_S, home)
        if asked:
            self.shared.later(SESSION_S, leave)

    def _works_again(self, mac, app):
        if app not in protocol.LINK_PROVIDERS:
            raise DeckError("Choose Claude Code or Codex.", "invalid")

        def change(world):
            world["macs"][mac]["unusable"] = tuple(one for one in world["macs"][mac]["unusable"] if one != app)
            world["notices"] = [one for one in world["notices"] if (one[0], one[1]) != ("unusable", app)]
        self.shared.change(change)

    # ---- plans: what the owner confirms (§8.3) ----
    def _plan(self, action, about=None, **fields):
        engine = self.engine
        plan = {"plan_id": f"{contract.PLAN_IDS[action]}_{secrets.token_hex(16)}",
                "expires": engine.clock() + protocol.PLAN_TTL, **fields}
        with engine.lock:
            engine.plans[plan["plan_id"]] = {"purpose": action, "about": about, "expires": plan["expires"]}
        return {"plan": self._sayer()(plan)}

    def _confirmed(self, action, body, about=None):
        """Refuses an action without the plan its owner saw; a plan is good once."""
        engine, plan_id = self.engine, body.get("plan_id")
        if plan_id is None:
            raise DeckError(switching.CONFIRM_MESSAGE, "confirm_required")
        with engine.lock:
            entry = engine.plans.pop(plan_id, None) if isinstance(plan_id, str) else None
        if not entry or engine.clock() >= entry["expires"] or (entry["purpose"], entry.get("about")) != (action, about):
            raise DeckError(switching.STALE_PLAN_MESSAGE, "stale_plan")

    def _told(self, labels):
        ids = self.ids()
        return [{"account": ids.get(key), "label": key[1], "provider": key[0]} for key in self.shared.known.values()
                if key[1] in labels]

    def _with(self, mac):
        """(labels of the accounts `mac` has, refs of the open moves to or from it)."""
        seats = self.shared.world["seats"].items()
        return ([label for label, seat in seats if seat["holder"] == mac and not seat.get("move")],
                [fixtures.move_ref(label, seat["holder"], seat["move"]["to"]) for label, seat in seats
                 if seat.get("move") and mac in (seat["holder"], seat["move"]["to"])])

    def _only_claimed(self, mac):
        """What that Mac only says it has (the notice `claimed`): its Claude Code sign-ins come back here (§6.9)."""
        said = {label for kind, _app, args in self.shared.world["notices"] if kind == "claimed" and args["mac"] == mac
                for label in args["labels"]}
        return [label for app, label in self.shared.known.values() if label in said and app == "claude_cli"]

    def _linked_mac(self, body):
        mac = next((mac for mac in self.shared.world["macs"] if fixtures.mac_ref(mac) == body.get("mac")), None)
        if mac is None:
            raise DeckError(words.GONE, "not_found")
        return mac

    def _added(self, labels):
        """What a Linked Mac added, as Remove This Mac's plan names it: and whether it was accepted (§8.3)."""
        ids, world = self.ids(), self.shared.world
        return [{**one, "accepted": world["brought"][one["label"]]["accepted"]} for one in self._told(labels)
                if one["account"] in ids.values()]

    def _link_remove_plan(self, body):
        mac = self._linked_mac(body)
        (holds, moves), back = self._with(mac), self._only_claimed(mac)
        lately = [label for label in ("Gamma",) if mac == fixtures.PRO and label not in self.shared.world["seats"]]
        added = [label for label, mark in self.shared.world["brought"].items() if mark["mac"] == mac]
        return self._plan("link-remove-plan", mac, mac=fixtures.mac_ref(mac), moves=moves, back=self._told(back),
                          holds=self._told([label for label in holds if label not in back]),
                          lately=[{**one, "until": self.engine.clock() - 2 * DAY} for one in self._told(lately)],
                          brought=self._added(added))

    def _link_remove(self, body):
        mac = self._linked_mac(body)
        self._confirmed("link-remove-plan", body, mac)
        self._leave([mac], self._only_claimed(mac))
        # What it added and nobody accepted goes with it; what was accepted stays (§0A A18 point 1 g).
        gone = [label for label, mark in fixtures.waiting(self.shared.world).items() if mark["mac"] == mac]
        for identity, (_app, label) in self.shared.known.items():
            if label in gone and (row := self._row(identity)) is not None:
                self.engine.vault.remove(row["id"])
                self.engine.store.remove(row["id"])
                self.engine.scheduler.forget(row["id"])
        self.shared.change(lambda world: world.update(brought={
            label: mark for label, mark in world["brought"].items() if label not in gone}))
        self.engine.store.event("link", seen_said(self, f"Removed {mac} from the link."))

    def _leave(self, macs, back=(), *, owner="moved"):
        """`macs` leave the link with what they have, but for `back`, which comes back here."""
        seats = {label for label, seat in self.shared.world["seats"].items()
                 if seat["holder"] in macs or (seat.get("move") or {}).get("to") in macs}
        for identity, (_app, label) in self.shared.known.items():
            if label in seats:
                self.take(identity) if label in back else self.lose(identity, owner=owner)

        def change(world):
            world["seats"] = {label: seat for label, seat in world["seats"].items() if label not in seats} | {
                label: {"holder": None} for label in seats if label not in back}
            world["macs"] = {mac: said for mac, said in world["macs"].items() if mac not in macs}
            world["notices"] = [one for one in world["notices"]
                                if one[2].get("mac") not in macs and one[2].get("to") not in macs]
        self.shared.change(change)

    def _link_stop_plan(self, body):
        world, macs, moves = self.shared.world, [], []
        if world["macs"] and not any(kind == "relay_lost" and args["deleted"] for kind, _app, args in world["notices"]):
            raise DeckError(seen_said(self, "Remove each Linked Mac first. Stop Linking is for a Main Mac on its own."))
        for mac in world["macs"]:
            holds, with_it = self._with(mac)
            macs.append({"mac": fixtures.mac_ref(mac), "holds": self._told(holds)})
            moves += with_it
        # What waits for the owner goes on waiting on this Mac on its own (§0A A21 point 3), by the Mac that added it.
        waits = fixtures.waiting(world)
        waiting = [{**one, "mac": fixtures.mac_ref(waits[one["label"]]["mac"])}
                   for one in self._added(list(waits))]
        return self._plan("link-stop-plan", macs=macs, moves=moves, waiting=waiting)

    def _link_stop(self, body):
        macs = list(self.shared.world["macs"])
        if macs or fixtures.waiting(self.shared.world):     # with accounts that wait, the plan names them (§8.3)
            if body.get("plan_id") is None:
                self._link_stop_plan({})        # says what no plan can help with
            self._confirmed("link-stop-plan", body)
            self._leave(macs, owner="v2")
        for identity, (_app, label) in self.shared.known.items():
            if label in self.shared.world["seats"]:     # nobody has it: it asks for a sign-in here (§6.8 X3)
                self.lose(identity, owner="v2")
        self._alone()

    def _alone(self):
        self.shared.change(lambda world: world.update(
            linked=False, macs={}, seats={}, own={}, connection="off", heard=None, notices=[], requests=[], invite=None,
            join=None, merge=None, unlinking=False, deliveries=[]))

    def _link_accept(self, body):
        """Use It Here on what a Linked Mac added: from now on it is an account like any other; its mark stays. One
        that doesn't wait is no error."""
        provider, ids = body.get("provider"), body.get("ids")
        if provider not in protocol.LINK_PROVIDERS or not isinstance(ids, list) or not ids or not all(
                isinstance(key, str) for key in ids):
            raise DeckError("Choose the accounts to use here.", "invalid")
        mine, world = self.ids(), self.shared.now()
        labels = []
        for key in ids:
            label = next((one for (app, one), identifier in mine.items() if identifier == key and app == provider), None)
            if label is None:
                raise DeckError("That account no longer exists.", "not_found")
            labels.append(label)
        fresh = [label for label in dict.fromkeys(labels) if label in fixtures.waiting(world)]
        self.shared.change(lambda world: [world["brought"][label].update(accepted=True) for label in fresh])
        for label in fresh:
            row = self.engine.store.account(mine[(provider, label)])
            self.engine.store.event("link", seen_said(self, words.accepted(row["email"], world["brought"][label]["mac"])))
        return {}

    def _link_forget_plan(self, body):
        move = next((move for move in self.engine.snapshot()["link"]["moves"]
                     if move["ref"] == body.get("move") and "forget" in move["actions"]), None)
        if move is None:
            raise DeckError("That move can’t be forgotten.", "not_found")
        return self._plan("link-forget-plan", move["ref"], move=move["ref"], account=move["account"], label=move["label"],
                          mac=move["to"], since=move["since"])

    def _link_forget(self, body):
        self._confirmed("link-forget-plan", body, body.get("move"))
        for identity, (_app, label) in self.shared.known.items():
            seat = self.shared.world["seats"].get(label, {})
            if seat.get("move") and fixtures.move_ref(label, seat["holder"], seat["move"]["to"]) == body["move"]:
                self.lose(identity)
                self.shared.change(lambda world, label=label: world["seats"].update({label: {"holder": None}}))

    def _link_merge_plan(self, body):
        merge = self.engine.snapshot()["link"]["merge"]
        if merge is None or merge["state"] != "ready":
            raise DeckError("There is nothing to review on this Mac.", "not_found")
        return self._plan("link-merge-plan", rows=merge["rows"])

    def _link_merge(self, body):
        self._confirmed("link-merge-plan", body)
        outcomes, own = self.shared.world["merge"], self.shared.now()["own"]
        self.shared.change(lambda world: world.update(merge_state="running"))

        def put_away(labels):
            for identity, (app, label) in list(self.shared.known.items()):
                if label in labels:
                    if outcomes.get(label, ("retired", None))[0] == "coming" and app == "claude_cli":
                        self._to_the_main_mac(identity)
                    self.give(identity)

            def change(world):
                world["own"] = {label: one for label, one in world["own"].items() if label not in labels}
                if not world["own"]:
                    world.update(merge=None, join=None, merge_state="ready")
                    world["macs"][self.me]["review"] = False
            self.shared.change(change)
        busy = {label for label, one in own.items() if one.get("in_use")}
        self.shared.later(STEP_S, lambda: put_away(set(own) - busy))
        self.shared.later(SESSION_S, lambda: put_away(busy))        # once the sessions here that use them have ended

    def _to_the_main_mac(self, identity):
        """An account only this Mac had is on the Main Mac's list now."""
        row, main = self._row(identity), self.theirs
        cli, there = self.engine.providers["claude_cli"], main.providers["claude_cli"]
        there.timelines.update(cli.timelines)
        there.ids.update(cli.ids)
        key = main.cli.save(self.engine.vault.get(row["id"]), source="demo")
        main.store.update(key, label=row["label"])

    # ---- linking and leaving ----
    def _link_setup(self, body):
        if self.role != "standalone":
            raise DeckError(pairing.IS_SET_UP if self.role == "main" else pairing.IS_LINKED)
        if self.shared.world["connection"] == "copied":
            raise DeckError(pairing.IS_A_COPY.format(mac=fixtures.PRO))
        carrier = body.get("carrier") if isinstance(body.get("carrier"), dict) else {}
        if carrier.get("kind") == "relay":
            address = crypto.relay_url(carrier.get("url"))
            if address is None:
                raise DeckError(pairing.BAD_RELAY)
            if not str(body.get("setup_token") or "").strip():
                raise DeckError(pairing.NO_TOKEN)
        elif carrier.get("kind") == "folder":
            path = carrier.get("path")
            address = str(Path(path).expanduser()) if isinstance(path, str) and path.strip() else None
            if address is None or not Path(address).is_absolute() or not Path(address).is_dir():
                raise DeckError(pairing.BAD_FOLDER, "not_found")
        else:
            raise DeckError(pairing.BAD_CARRIER)
        if self.me != fixtures.MAIN_MAC:        # it becomes the world's Main Mac, and keeps its name
            self.shared.called[fixtures.MAIN_MAC], self.me = self._called(self.me), fixtures.MAIN_MAC
        self._alone()
        self.shared.change(lambda world: world.update(linked=True, at=self.me, connection="ok", heard=3,
                                                      carrier=carrier["kind"], address=address))

    def _link_relay_again(self, body):
        world = self.shared.world
        if world["carrier"] != "relay":
            raise DeckError(pairing.ONLY_A_RELAY, "unsupported")
        if not str(body.get("setup_token") or "").strip():
            raise DeckError(pairing.NO_TOKEN)
        if any(kind == "relay_lost" and args["deleted"] for kind, _app, args in world["notices"]):
            raise DeckError(pairing.RELAY_DELETED)

        def change(world):
            world["connection"] = "ok"
            world["notices"] = [one for one in world["notices"] if one[0] != "relay_lost"]
            for mac in world["macs"].values():
                mac.update(state="ok", heard=20)
        self.shared.change(change)
        return {"missing": []}

    def _link_invite(self, body):
        if len(self.shared.world["macs"]) >= protocol.MAX_LINKED:
            raise DeckError(pairing.TOO_MANY)
        ends = float(int(self.engine.clock()) + protocol.INVITE_TTL)
        self.shared.change(lambda world: world.update(invite={
            "state": "waiting", "ends": ends, "tries_left": protocol.CODE_TRIES, "joiner": None,
            "text": pairing.INVITE_TEXTS["waiting"]}))

        def answered(world):            # the invite was pasted on another Mac, which shows its code now
            taken = {self._called(mac) for mac in (fixtures.MAIN_MAC, *world["macs"])}
            joiner = next((mac for mac in (fixtures.PRO, fixtures.AIR, fixtures.MINI) if mac not in taken), None)
            if joiner and world["invite"] and world["invite"]["state"] == "waiting":
                world["invite"].update(state="code_needed", joiner=joiner, text=None)
        self.shared.later(2 * STEP_S, lambda: self.shared.change(answered))
        return {"text": INVITE, "expires_at": ends}

    def _link_invite_cancel(self, body):
        self.shared.change(lambda world: world.update(invite=None, join=None))

    def _link_confirm(self, body):
        invite = self.shared.world["invite"]
        if invite is None or invite["state"] != "code_needed":
            raise DeckError(pairing.NO_INVITE if invite is None else
                            pairing.INVITE_TEXTS[invite["state"]].format(main=self._called(fixtures.MAIN_MAC)))
        typed = normalize_code(body.get("code") or "")
        if protocol.CODE.fullmatch(f"{typed[:4]}-{typed[4:]}") is None:
            raise DeckError(pairing.NOT_A_CODE)
        right = typed == normalize_code(fixtures.PAIRING_CODE)
        left = invite["tries_left"] - (not right)

        def change(world):
            if right:
                world["macs"][invite["joiner"]] = copy.deepcopy(fixtures.LINKED_MAC)
                world["invite"] = None
            else:
                world["invite"]["tries_left"] = left
                if not left:
                    world["invite"].update(state="burned", text=pairing.BURNED.format(main=fixtures.MAIN_MAC))
        self.shared.change(change)
        if right:
            self.engine.store.event("link", seen_said(self, f"Linked {invite['joiner']}."))
        return {"ok": right, "tries_left": left}

    def _link_join(self, body):
        invite, world = str(body.get("invite") or "").strip(), self.shared.world
        if self.role != "standalone":
            raise DeckError(pairing.IS_MAIN if self.role == "main" else pairing.IS_LINKED)
        if world["connection"] == "copied":
            still = next((args["signed_in"] for kind, _app, args in world["notices"] if kind == "copied"), [])
            if "codex" in still:
                raise DeckError(pairing.QUIT_CODEX.format(mac=fixtures.PRO), "busy")
            if still:
                raise DeckError(pairing.SIGNING_OUT.format(mac=fixtures.PRO, app=alerts.APP_NAMES[still[0]]), "busy")
        if not invite.startswith(protocol.INVITE_PREFIX):
            raise DeckError(crypto.NOT_AN_INVITE)
        if invite == FOLDER_INVITE and not body.get("folder"):
            raise DeckError(pairing.NEED_FOLDER.format(name="AccountDeck2 Link 3f2a9c1e"), "not_found")
        self.shared.change(lambda world: world.update(join="waiting"))

        def welcomed(world):            # the Main Mac answered: this Mac shows the code to type there
            if world["join"] == "waiting":
                world["join"] = "show_code"
        self.shared.later(STEP_S, lambda: self.shared.change(welcomed))
        return {"state": "waiting"}

    def _link_unlink(self, body):
        if not self.reachable() and body.get("anyway") is not True:
            raise DeckError(words.unreachable(self.main_name()), "confirm_required")
        self.shared.change(lambda world: world.update(unlinking=True))

        def done():
            world, there = self.shared.now(), self.theirs.link
            for identity, (_app, label) in list(self.shared.known.items()):
                row = self._row(identity)
                if row is None or label in world["own"]:
                    continue            # this Mac's own accounts stay
                if not self._here(world, identity):
                    self.engine.store.remove(row["id"])         # the Main Mac's list goes with the link
                elif self.reachable():
                    self.give(identity)
                    there.take(identity)
                    self.engine.store.remove(row["id"])
            self._alone()
        self.shared.later(STEP_S, done)

    def _link_copy_use_plan(self, body):
        if self.shared.world["connection"] != "copied":
            raise DeckError(words.NOT_COPIED)
        off = [(row["provider"], self.shared.known.get(row["identity"], (None, row["label"]))[1])
               for row in self.engine.store.accounts() if is_frozen(row) and row["provider"] in protocol.LINK_PROVIDERS]
        return self._plan("link-copy-use-plan", mac=fixtures.PRO, was_main=True,
                          keeps=self._told([label for app, label in off if app == "claude_cli"]),
                          signin=self._told([label for app, label in off if app == "codex"]))

    def _link_copy_use(self, body):
        self._confirmed("link-copy-use-plan", body)
        for row in self.engine.store.accounts():
            if is_frozen(row) and row["provider"] in protocol.LINK_PROVIDERS:
                self.take(row["identity"]) if row["provider"] == "claude_cli" else self.lose(row["identity"], owner="v2")
        self._alone()

    def _link_rename_mac(self, body):
        name = body.get("name").strip() if isinstance(body.get("name"), str) else ""
        if not 1 <= len(name) <= pairing.NAME_MAX:
            raise DeckError(f"Give this Mac a name of up to {pairing.NAME_MAX} characters.")
        self.shared.called[self.me] = name
        self.shared.change(lambda world: None)

    def _link_lend_again(self, body):
        self._works_again(self._linked_mac(body), body.get("provider"))

    def _link_retry(self, body):
        was = self.shared.world["connection"]
        if was in ("offline", "relay_lost"):    # it asks at once; whoever wasn't there still isn't
            self.shared.change(lambda world: world.update(connection="connecting"))
            self.shared.later(STEP_S, lambda: self.shared.change(lambda world: world.update(connection=was)))

    def _link_dismiss(self, body):
        kind = body.get("kind")
        if kind not in ("swap", "restored", "removed", "claimed") or kind == "claimed" and self.role != "main":
            raise DeckError("That line stays until what it says is settled.")

        def change(world):
            world["notices"] = [one for one in world["notices"] if one[0] != kind]
            if kind == "removed":
                world.update(connection="off", heard=None)
        self.shared.change(change)


def seen_said(link, text):
    """`text` with the names given in the demo."""
    return link._sayer()(text)


# ---- the pending operation and the report ----

class _Showcase(Operation):
    """A switch held in one phase for a screenshot or a walk-through. It touches no file, no process and
    no sign-in; it ends when the user cancels it or the demo stops."""

    def __init__(self, engine, frozen, *, account):
        super().__init__(frozen["kind"], provider=frozen["provider"], account=account, label=frozen["label"],
                         consent=frozen["consent"], steps=[(s["id"], s["label"]) for s in frozen["steps"]],
                         eta_seconds=frozen["eta_seconds"])
        self.engine, self.frozen = engine, frozen

    def run(self):
        frozen = self.frozen
        for step in frozen["steps"]:
            if step["status"] == "pending":
                break
            if step["status"] == "active":
                with self.step(step["id"], phase=frozen["phase"], message=frozen["message"],
                               cancellable=frozen["cancellable"], eta_seconds=frozen["eta_seconds"]):
                    if step["detail"]:
                        self.note(step["detail"])
                    if frozen["phase"] == "waiting_idle":
                        self.set_waiting(self._working())
                    while not self.engine.stopping.is_set():
                        self.sleep(0.25)
                raise OperationCancelled("The demo ended.")
            with self.step(step["id"]):
                if step["detail"] or step["status"] != "done":
                    self.note(step["detail"], status=None if step["status"] == "done" else step["status"])
        if frozen["phase"] == "needs_reconfirm":
            raise DeckError(frozen["message"], "needs_reconfirm", plan=self._plan())

    def _sessions(self):
        return self.engine.snapshot()["providers"]["claude"]["running"]["sessions"]

    def _working(self):
        return [{"pid": s["pid"], "name": s["name"], "status": s["status"]} for s in self._sessions()
                if s["status"] != "idle"]

    def _plan(self):
        """The fresh plan of a switch to this account with one more busy session (the fixture `busy` plan,
        fitted to this demo's accounts and sessions)."""
        state, now = self.engine.snapshot(), self.engine.clock()
        plan = fixtures.example_plan("busy", now)
        accounts = {a["id"]: a for a in state["accounts"]}
        target = accounts.get(self.account)
        current = accounts.get(state["providers"]["claude"]["active"])
        if target is not None:
            plan["target"] = {"id": target["id"], "label": target["label"], "email": target["email"], "plan": target["plan"],
                              "windows": target["windows"], "checked": target["checked"], "age_tier": target["age_tier"],
                              "dormant_days": target["credential"]["dormant_days"]}
        if current is not None:
            plan["current"] = {"id": current["id"], "label": current["label"], "windows": current["windows"]}
        sessions = [{k: s[k] for k in ("pid", "name", "status", "since")} for s in self._sessions()]
        sessions.append({"pid": 5120, "name": "New session", "status": "busy", "since": now - 15})
        busy = [s for s in sessions if s["status"] != "idle"]
        plan["running"].update(sessions=sessions, busy=len(busy))
        plan["process_set"] = [[s["pid"], 133812345678901234 + s["pid"]] for s in sessions]
        plan["signature"] = "sha256:" + hashlib.sha256(json.dumps(sorted(plan["process_set"])).encode()).hexdigest()
        names = ", ".join(f'"{s["name"]}"' for s in busy)
        plan["warnings"][0] = {"code": "busy", "message": f"{len(busy)} Code sessions are working: {names}."}
        return plan


class _Finished(Operation):
    """A switch that already ended, for the `report` and `outage` scenarios: the engine records it like any
    other, so the report card, the event log and "Explain last switch" all have something to show."""
    STEPS = (("prepare", "planning", "Checking the saved sign-in"), ("stop", "stopping", "Closing Claude"),
             ("capture", "saving", "Saving the current sign-in"), ("restore", "restoring", "Restoring the account"),
             ("launch", "launching", "Opening Claude"), ("verify", "verifying", "Checking the sign-in"))

    def __init__(self, engine, report, *, account, swap=None):
        super().__init__("switch", provider="claude", account=account, label=report["label"], consent="now",
                         steps=[(sid, text) for sid, _phase, text in self.STEPS])
        self.engine, self.fixture, self.swap = engine, report, swap

    def run(self):
        for sid, phase, _text in self.STEPS:
            with self.step(sid, phase=phase, message=_text + "…", cancellable=False):
                if sid == "restore" and self.swap is not None:
                    self.swap()         # Claude Desktop is signed in to the other account now: Undo has one to go back to
        fixture = self.fixture
        directory = Path(self.engine.paths.data_dir) / "logs" / "manifests"
        manifest = Manifest.start(self.id, "switch", directory=directory)
        manifest.set("stop.tier", fixture["stop_tier"]).set("stop.ms", fixture["stop_ms"])
        manifest.set("stop.helpers_self_exited", fixture["helpers_self_exited"]).set("verification.result", "unconfirmed")
        manifest.set("verification.reason", fixture["verify_reason"])
        for item in fixture["carried"]:
            manifest.append("carried", {"label": item["label"], "detail": item["detail"]})
        manifest.finish()
        self.report.update({key: fixture[key] for key in ("verified", "verified_at", "verify_reason", "stop_tier", "stop_ms",
                                                          "helpers_self_exited", "stragglers", "summary", "carried",
                                                          "account_bound")}, manifest=self.id)


# ---- the builder ----

class _Builder:
    """Builds one Mac of a demo. A Linked Mac's scenario has two: the Mac it shows, and its Main Mac (`main_of` is the
    builder of the first), which shares its clock, its link (`_Linked`) and the identities of its accounts."""

    def __init__(self, root, scenario, now, *, start, inline, main_of=None):
        self.scenario, self.start, self.inline, self.main_of = scenario, start, inline, main_of
        self.name = scenario.partition("/")[0]          # an account has one identity on every Mac of the scenario
        self.root, self.clock = Path(root), main_of.clock if main_of else DemoClock(now)
        self.base = main_of.base if main_of else self.clock()
        self.shared = main_of.shared if main_of else _Linked(self.name, self.clock, self.base)
        self.records = {}                               # saved id -> the sign-in of an account that is on another Mac
        self.paths = Paths.synthetic(self.root)
        self.spec = fixtures.example_state(scenario, self.base)
        self.accounts = self.spec["accounts"]
        for a in self.accounts:
            a["served"] = scenario in SERVED
        self.ids = {a["id"]: self._uuid(a["id"]) for a in self.accounts}      # spec id -> the account's identity
        self.reset_raw = fixtures.reset_specs(scenario, self.base)             # what the providers say about resets
        for a in self.accounts:
            a["_resets_raw"] = self.reset_raw.get(a["id"])
        self.ledger = ResetLedger(self.clock)
        self.keys = {}                                                         # spec id -> the saved account's id
        self.agy_spec = self.spec["providers"]["antigravity"]
        self.agy = FakeAntigravity(self.paths, installed=self.agy_spec["installed"], clock=self.clock)
        self.agy_records = {a["email"]: agy_record(a["email"], plan=a["plan"] or "", now=self.base,
                                                   tier=fixtures.AGY_TIERS.get(a["plan"], "free-tier"))
                            for a in self.agy_spec["accounts"]}
        self.agy_added = 0
        self.engine = None

    # -- identities --
    def _uuid(self, name):
        return str(uuid.uuid5(NAMESPACE, f"{self.name}/{fixtures.there(name)}"))

    def _org(self, identity):
        return str(uuid.uuid5(NAMESPACE, identity + "/org"))

    def _active(self, provider):
        return next((a for a in self.accounts if a["provider"] == provider and a["active"]), None)

    def _home(self, claude=None, codex=None):
        claude = claude or self._uuid("spare-claude")
        codex = codex or self._uuid("spare-codex")
        return build_fake_home(self.paths, claude_identity=claude, claude_org=self._org(claude), codex_identity=codex,
                               now=self.base, codex_exp_offset=9 * 86400)

    # -- the world --
    def build(self):
        world, theirs = self.shared.world, None
        if self.main_of is None:
            diagnostics.setup(self.paths)
            if world["linked"] and world["at"] != fixtures.MAIN_MAC:
                theirs = _Builder(self.root / "main-mac", f"{self.name}/main", None, start=self.start,
                                  inline=self.inline, main_of=self).build()
        signed_in = {p: (self.ids[a["id"]] if (a := self._active(p)) else None) for p in fixtures.PROVIDERS}
        if any(signed_in.values()):
            self._home(signed_in["claude"], signed_in["codex"])
        if self.scenario == "first-run":
            self._sign_out(signed_in)          # nothing is seeded, so sign out what the scenario has no account for
        self.gate = None if self.inline or self.scenario != "loading" else _Gate(self.clock, self.base + LOADING_S)
        claude, codex, cli = self._providers()
        self.procs = self._machine()
        if self._active("claude_cli"):
            self._cli_live(self._active("claude_cli"))
        # `read-only`: another AccountDeck 2 holds the owner lock, so this one only shows usage.
        owner_lock = _UnheldLock() if self.scenario == "read-only" else None
        engine = (_MainMac if self.main_of else Engine)(self.paths, owner_lock=owner_lock,
                        providers={"claude": claude, "codex": codex, "claude_cli": cli}, procs=self.procs,
                        vault=Vault(self.paths.data_dir / "vault", protect=test_cipher),
                        status_sources=self._status_sources(), clock=self.clock, start=False, inline=self.inline,
                        mode="demo", update_fetch=self._update_fetch(), antigravity=self.agy)
        self.engine = engine
        if theirs is not None:
            theirs.outer = engine
            engine.closers.append(theirs.stop)
        if self.gate is not None:
            self.gate.engine = engine
        try:
            if self.scenario != "first-run":
                self._seed(engine, signed_in)
                self._seed_resets(engine)
                self._seed_agy(engine)
                self._seed_recovery(engine)
            else:            # the engine saved the signed-in terminal login by itself (CLIAccounts.mirror)
                a = self._active("claude_cli")
                key = engine.store.find("claude_cli", self.ids[a["id"]])["id"]
                self.keys[a["id"]] = key
                self._state(engine, key, a)
            for a in self.accounts:
                if a["provider"] in protocol.LINK_PROVIDERS and a.get("saved", True):
                    self.shared.known[self.ids[a["id"]]] = a["provider"], a["label"]
            self._settings(engine)              # before the link: on a Linked Mac it would ask the Main Mac
            me = fixtures.MAIN_MAC if self.main_of else world["at"]
            engine.link = _DemoLink(engine, self.shared, me, self.records, theirs)
            self._extras(engine)
            engine.sense_active()
            engine.bump()
            if self.start:
                engine.start()
        except BaseException:
            engine.stop()
            raise
        return engine

    # -- providers and scripts --
    def _providers(self):
        claude_scripts, codex_scripts, identities, cli_scripts = {}, {}, {}, {}
        for a in self.accounts:
            identity, provider = self.ids[a["id"]], a["provider"]
            windows = _windows(a, provider, self.base)
            script = _script(provider, a, self.base, windows)
            if provider == "claude_cli":
                if a["id"] == "cli_alpha" and self.scenario == "typical":
                    more = [dict(w) for w in windows]
                    more[0]["used"] = 95
                    script.append((600, _claude_payload(more)))
                    script.sort(key=lambda entry: entry[0])
                cli_scripts[a["id"]] = script
                continue
            (claude_scripts if provider == "claude" else codex_scripts)[identity] = script
            if provider == "claude":
                identities[identity] = {"email": a["email"], "plan": a["plan"] or "max", "org": self._org(identity)}
        claude = DemoClaude(self.paths, scripts=claude_scripts, identities=identities, now=self.clock, ledger=self.ledger)
        codex = DemoCodex(self.paths, scripts=codex_scripts, now=self.clock, ledger=self.ledger)
        codex.activity = {self.ids[a["id"]]: {"summary": a.get("tokens"), "workspaceName": a.get("workspace")}
                          for a in self.accounts if a["provider"] == "codex"}
        claude.gate = codex.gate = self.gate
        return claude, codex, DemoCLI(self.paths, cli_scripts, self.clock, self.ids, ledger=self.ledger)

    def _cli_profile(self, account):
        key = account["id"]
        tier = PLAN_DATA.get(account["plan"])       # the plan as a real login carries it, so the real read path labels it
        credentials = {"claudeAiOauth": {"accessToken": "demo-access-" + key,
            "refreshToken": "demo-refresh-" + key, "expiresAt": (self.base + 8 * 3600) * 1000,
            "subscriptionType": "max", "scopes": ["user:profile"], **({"rateLimitTier": tier} if tier else {})},
            "trustedDeviceToken": "demo-device-" + key}
        return cli_profile(credentials, {"accountUuid": self.ids[key], "emailAddress": account["email"],
                           "organizationUuid": self._org(self.ids[key]),
                           **({"planDisplayName": account["plan"], "organizationRateLimitTier": tier,
                               "organizationType": "claude_max"} if tier else {})}, self.base)

    def _cli_live(self, account):
        saved = self._cli_profile(account)
        atomic_write(self.paths.claude_cli_credentials, json_bytes({**saved["credentials"],
                     "mcpOAuth": {"demo": "demo-mcp-shared"}, "pluginSecrets": {"demo": "demo-plugin-shared"}}))
        current = object_file(self.paths.claude_user_config, missing=True)
        current["oauthAccount"] = saved["oauthAccount"]
        atomic_write(self.paths.claude_user_config, json_bytes(current))

    def _update_fetch(self):
        """`update-available`: GitHub's answer stood in for (never the network), naming the next minor release."""
        if self.scenario != "update-available":
            return None
        return updates.stand_in(fixtures.next_release(__version__))

    def _status_sources(self):
        if self.scenario != "outage":
            return {}
        status = self.spec["providers"]["claude"]["status"]
        incident = {"level": "outage", "incident": status["incident"], "since": status["since"]}
        return {"claude": FakeStatusSource([(0, incident), (OUTAGE_S, "ok")], now=self.clock, url=status["url"])}

    # -- the machine --
    def _machine(self):
        # The quit request is SIGTERM, which Claude (Electron) answers with its own quit (PLAN §1.3).
        procs = DemoProcesses(self.paths)
        running = self.spec["providers"]["claude"]["running"]
        if running["desktop"]:
            main = procs.add_claude_desktop(helpers=max(0, running["desktop_pids"] - 1))
            for s in running["sessions"]:
                procs.add_session(s["name"], s["status"], since=s["since"], cwd_name=s["cwd_short"] or "project",
                                  parent=main.pid)
        for _ in range(running["foreign_claude"]):
            procs.add_foreign_claude()
        codex = self.spec["providers"]["codex"]["running"]
        if codex["daemon"]:
            procs.add_codex("codex_daemon")
        kinds = {"tui": "codex_tui", "app_server_child": "codex_app_server_child", "desktop": "codex_desktop"}
        for c in codex["consumers"]:
            name = c["parent"] or "Terminal"
            parent = procs.add_row(name, path=f"/System/Applications/Utilities/{name}.app/Contents/MacOS/{name}")
            row = procs.add_codex(kinds[c["kind"]], parent=parent.pid)
            procs.age(row.pid, c["started"])
        procs.clock = self.clock
        for c in self.agy_spec["running"]["consumers"]:
            name = c["parent"] or "Terminal"
            parent = procs.add_row(name, path=f"/System/Applications/Utilities/{name}.app/Contents/MacOS/{name}")
            row = procs.add_agy(parent=parent.pid)
            procs.age(row.pid, c["started"])
            procs.ends_at(row.pid, self.base + AGY_EXIT_S)
        procs.agy_answer = self._agy_answer        # agy's usage command and its sign-in window, in the demo
        procs.on_agy_signin = self._agy_signin
        return procs

    # -- Antigravity --
    def _seed_agy(self, engine):
        """Saves the scenario's Antigravity accounts through the real AgyService (Save, as the user would after
        signing agy in to each), then signs agy in as the scenario shows and gives each row its reading and error;
        a switch the scenario shows as unfinished leaves its `agy-transaction-` record as AgySwitch would."""
        spec, agy, fake, store = self.agy_spec, engine.agy, self.agy, engine.store
        if spec["t3_code"]:         # T3 Code's own Antigravity folder, which the state only checks exists
            Path(self.paths.t3_antigravity).mkdir(parents=True, exist_ok=True)
        if not spec["installed"]:
            return
        keys = {}
        for a in spec["accounts"]:
            if not a["saved"]:
                continue
            fake.sign_in(self.agy_records[a["email"]])
            agy.sense(force=True)           # at once, as an action of the user's would
            agy.capture(a["label"])
            keys[a["email"]] = key = store.agy_find(a["email"])["id"]
            if a["usage"] is not None:
                store.agy_record_usage(key, a["usage"], at=a["usage"]["at"])
            if a["error"] is not None:
                store.agy_record_error(key, a["error"]["message"], a["error"]["code"])
                store.agy_update(key, flags={**store.agy_account(key)["flags"], "error_since": a["error"]["since"]})
        store.agy_reorder([keys[a["email"]] for a in spec["accounts"] if a["saved"]])
        active = next((a for a in spec["accounts"] if a["active"]), None)
        if active is None:
            fake.sign_out()
        else:
            fake.sign_in(self.agy_records[active["email"]])
        agy.sense(force=True)
        if active is not None and not active["saved"]:
            with agy.lock:
                agy.unsaved_usage = {"email": active["email"], "reading": active["usage"], "error": active["error"]}
        with agy.lock:
            agy.last_try = spec["refresh"]["last_try"]
        if spec["notice_seen"]:
            agy.accept_notice()
        if spec["recovery"] is not None:
            r = spec["recovery"]
            engine.vault.put(agy_transaction_key(), {
                "v": 1, "status": "conflict", "at": r["started"], "account": keys.get(r["after"]),
                "before": self.agy_records.get(r["before"]), "before_email": r["before"],
                "after": self.agy_records.get(r["after"]), "after_email": r["after"]})
            agy.scan_transactions()

    def _agy_answer(self):
        """agy's usage answer in the demo: the signed-in account's limits as its scenario reading shows them (a
        limit whose reset has passed since then is full again), else the real sample's."""
        found, now = self.agy.read(), self.clock()
        row = next((a for a in self.agy_spec["accounts"] if a["email"] == found.email), None)
        buckets = {}
        for group in ((row or {}).get("usage") or {}).get("groups", ()):
            for bucket in group["buckets"]:
                if bucket["remaining"] is not None:
                    passed = bucket["resets_at"] is not None and bucket["resets_at"] <= now
                    buckets[bucket["id"]] = 1.0 if passed else bucket["remaining"]
        return agy_usage_output(now, buckets)

    def _agy_signin(self, window):
        """The demo's Terminal window for an Add (`window`: its agy's row): a new account signs in there a little
        later (virtual time) unless the Add is ending by then (a Cancel), and the window's agy closes by itself a
        little after that, as a user would close it."""
        self.agy_added += 1
        email, now, engine = f"added{self.agy_added}.gemini@example.test", self.clock(), self.engine
        self.procs.ends_at(window.pid, now + AGY_WINDOW_S)
        self.agy.sign_in_at(agy_record(email, now=now), now + AGY_SIGNIN_S,
                            unless=lambda: engine is not None and engine.agy.restoring)

    # -- seeding the saved accounts --
    def _seed(self, engine, signed_in):
        saved = [a for a in self.accounts if a.get("saved", True)]
        for a in sorted(saved, key=lambda a: a["active"]):          # the signed-in accounts last: their files stay in place
            provider = a["provider"]
            if provider == "claude_cli":
                profile = self._cli_profile(a)
                profile.update(health=a.get("health", "ok"), excluded=a.get("excluded", False),
                               verified=profile["fingerprint"])     # synthetic: the demo knows each owner
                self.keys[a["id"]] = engine.cli.save(profile, source="demo")
                continue
            if a["active"]:
                self._home(signed_in["claude"], signed_in["codex"])
            else:
                self._home(self.ids[a["id"]] if provider == "claude" else None,
                           self.ids[a["id"]] if provider == "codex" else None)
            self.keys[a["id"]] = engine.accounts.capture(provider, label=a["label"], claude_running=False)
        if any(signed_in.values()):
            self._home(signed_in["claude"], signed_in["codex"])
        self._sign_out(signed_in)
        if self._active("claude_cli"):
            self._cli_live(self._active("claude_cli"))
        store = engine.store
        store.reorder([self.keys[a["id"]] for a in saved])
        for a in saved:
            self._state(engine, self.keys[a["id"]], a)
        engine.sense_active()

    def _sign_out(self, signed_in):
        """A provider with no signed-in account in the scenario has nobody signed in on the machine either."""
        if any(signed_in.values()):
            if signed_in["claude"] is None:
                (Path(self.paths.claude_profile) / "config.json").unlink(missing_ok=True)
            if signed_in["codex"] is None:
                (Path(self.paths.codex_home) / "auth.json").unlink(missing_ok=True)

    def _state(self, engine, key, a):
        """Gives a saved account the reading, history, credential and error its scenario shows."""
        store, provider, base = engine.store, a["provider"], self.base
        if provider == "claude_cli" and self.scenario != "first-run":
            store.update(key, label=a["label"])
        windows = _windows(a, provider, base)
        at = a["last_good_at"]
        flags = dict(store.account(key)["flags"])
        if at is not None:
            self._history(store, key, provider, a, windows, at)
            payload = _payload(provider, windows, a)
            usage = (codex_usage(payload, {"summary": a.get("tokens"), "workspaceName": a.get("workspace")}, now=at)
                     if provider == "codex"
                     else claude_usage(payload, now=at))
            store.observe(key, usage, at=at)
        credential = a["credential"]
        if a["checked"] is not None:
            flags["checked"] = a["checked"]
        if provider == "claude_cli" and a.get("login_ends_at") is not None:
            flags["login_ends_at"] = a["login_ends_at"]     # when its login ends, as the scenario has it (Renew)
        if credential["dormant_days"] is not None:
            flags["last_active_at"] = base - credential["dormant_days"] * 86400
        if credential["session_expires_in_days"] is not None:
            flags["session_expires_at"] = base + credential["session_expires_in_days"] * 86400
        if credential["revoked_hint"]:
            flags["revoked_hint"] = True
        expires_at = None if credential["expires_in"] is None else base + credential["expires_in"]
        if expires_at is None and provider == "codex":      # as a read records it: the saved login's own expiry
            expires_at = token_state(engine.vault.get(key), base).exp
        fields = {"email": a["email"], "plan": a["plan"], "credential_state": credential["state"],
                  "last_outcome": credential["last_outcome"], "flags": flags, "expires_at": expires_at,
                  "paused_until": a["paused_until"]}
        if a["imported_from"]:
            fields.update(imported_from=a["imported_from"], owner=a["owner"])
        # Link scenarios: another Mac holds its sign-in, so here it is frozen without one, never read or used; and so
        # is what came with a copy of another Mac.
        elsewhere = a["place"] not in (None, "here") or a["owner"] == "moved"
        if elsewhere:
            fields["owner"] = "moved"
        if a["error"]:
            flags["error_since"] = a["error"]["since"]
            fields.update(error=a["error"]["message"], error_code=a["error"]["code"])
        store.update(key, **fields)
        if provider == "codex" and (a["error"] or {}).get("code") == "reauth_required" and not elsewhere:
            self._refuse(engine, key, a)
        if elsewhere:
            self.records[key] = engine.vault.get(key)   # for when the sign-in comes back here
            engine.vault.remove(key)
        for window in a["windows"]:
            if window["refilled"]:
                refill = window["refilled"]
                store.record_refill(key, window["id"], reset_at=refill["at"], confirmed_at=refill["confirmed"],
                                    previous_used=refill["from"])
        if a["last_good_at"] is not None:        # an account with no reading yet is read at once
            engine.scheduler.defer(key, base + self._quiet(a))

    def _refuse(self, engine, key, a):
        """The demo's Codex refuses the logins of a Codex account its scenario shows as signed out (DemoCodex.usage):
        the saved one and, while Codex uses the account, the one in Codex's own files."""
        logins = [engine.vault.get(key)]
        if a["active"]:
            logins.append(read_json(Path(self.paths.codex_home) / "auth.json"))
        tokens = [(login.get("tokens") or {}).get("refresh_token") for login in logins]
        codex = engine.providers["codex"]
        codex.refused = {**(codex.refused or {}), **{token: (a["error"]["message"], a["error"]["code"])
                                                     for token in tokens if token}}

    def _seed_recovery(self, engine):
        """A Claude Desktop switch the scenario shows as cut short leaves its `transaction-` record as the switch
        would, before it changed a file (switch_claude, `_new_transaction`): it waits for Recover, which puts the
        account it left back."""
        cut = self.spec["recovery"]
        if not cut["pending"] or cut["provider"] != "claude":
            return
        keys = {a["label"]: self.keys.get(a["id"]) for a in self.accounts if a["provider"] == "claude"}
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(at=self.base - 120, provider="claude", purpose="switch", outgoing_id=keys.get(cut["from"]),
                      target_id=keys.get(cut["to"]))
        tx.save()
        engine.recovery = engine._scan_recovery()

    def _seed_resets(self, engine):
        """The providers' limit resets (the ledger) and what AccountDeck last read of them (resets.MEMORY): Claude's
        blocks as a resets read left them, and an open Codex use whose answer was lost, as the scenario says."""
        memory = engine.resets
        for a in self.accounts:
            raw, key = a.get("_resets_raw"), self.keys.get(a["id"])
            if raw is None or key is None:
                continue
            identity = self.ids[a["id"]]
            if raw["unknown"]:
                self.ledger.scripts[identity] = ["timeout"]
            with memory.lock:
                entry = memory._entry(key)
                if raw["claude"] is not None:
                    self.ledger.claude[identity] = copy.deepcopy(raw["claude"])
                    checked = (a.get("resets") or {}).get("checked") or self.base - 300
                    entry["claude"] = {"checked": checked, "tried": checked, "failures": 0,
                                       "block": claude_reset_block(raw["claude"])}
                if raw["codex"] is not None:
                    self.ledger.codex[identity] = copy.deepcopy(raw["codex"])
                    row = engine.store.account(key)
                    rows = resets_module.codex_rows(key, row["last_good_usage"], row["plan"])
                    credit = next(iter(raw["codex"]["credits"]), None)
                    if raw["doubt"] is not None and rows and credit is not None:
                        entry["pending"] = {"key": str(uuid.uuid5(NAMESPACE, f"{self.scenario}/{a['id']}/key")),
                                            "provider": "codex", "row": rows[0]["key"], "target": credit["id"],
                                            "made": raw["doubt"], "until": raw["doubt"] + resets_module.KEY_TTL["codex"],
                                            "before": raw["codex"]["availableCount"], "sent": True, "since": raw["doubt"]}
                memory._save()

    def _quiet(self, a):
        """How long the engine leaves an account's seeded state alone: a stale or broken account keeps
        showing what the scenario is about; the others follow their normal cadence."""
        if a["age_tier"] != "fresh" or (a["error"] and a["error"]["code"] not in ("rate_limited", "outage", "blocked")):
            return FROZEN
        return max(30.0, (a["next_check"] or self.base) - self.base)

    def _history(self, store, key, provider, a, windows, at):
        """Earlier readings of the same epoch, growing linearly to the shown one, for pace and trend."""
        for when in sorted(at - offset for offset in HISTORY_OFFSETS):
            chosen = []
            for w in windows:
                minutes = _minutes(w["key"])
                if minutes is None or w["reset"] is None or not w["used"]:
                    continue
                epoch = w["reset"] - minutes * 60
                if epoch <= when < at:
                    chosen.append({**w, "used": round(w["used"] * (when - epoch) / (at - epoch), 1)})
            if chosen:
                usage = (codex_usage if provider == "codex" else claude_usage)(_payload(provider, chosen), now=when)
                store.observe(key, usage, at=when)

    # -- settings, alerts, notices, events, the pending operation and the report --
    def _settings(self, engine):
        patch = self.spec["settings"]
        wanted = {key: value for key, value in patch.items()
                  if value != fixtures.DEFAULT_SETTINGS.get(key) and key != "cwd"}
        if wanted:
            engine.update_settings(wanted)

    def _extras(self, engine):
        spec, keys = self.spec, self.keys
        shape = spec["providers"]["claude_cli"].get("usage_shape")
        if shape:
            engine.store.set_setting("usage_shapes", {"claude_cli": {"changed": shape}})
        if self.scenario in ("terminal", "resets-soon"):
            alpha = next(a for a in self.accounts if a["id"] == "cli_alpha")
            self._cli_live(alpha)
            engine.sense_active()
            engine.submit(CLISwitch(engine, keys["cli_beta"], kind="threshold",
                reason=fixtures.AUTO_REASON))
            engine.runner.wait(10)
            engine.runner.dismiss_report()
        if self.scenario != "first-run":
            for event in reversed(spec["events"]):
                engine.store.event(event["kind"], event["message"])
            for notice in spec["notices"]:
                engine.notice(notice["message"], notice["level"], sticky=notice["sticky"])
        for alert in reversed(spec["alerts"]):
            if alert["kind"] == "link" and alert["window"] in ("copied", "added"):
                continue        # the alert engine raises these itself, from the state (alerts.py, `_Run.afar`)
            engine.store.add_alert({**{k: alert[k] for k in ("kind", "level", "title", "message", "at", "window")},
                                    "account": keys.get(alert["account"]), "snoozed_until": alert["snoozed_until"]})
        if spec["pending"] is not None:
            frozen = spec["pending"]
            account = keys.get(frozen["account"])
            engine.submit(_Showcase(engine, frozen, account=account))
            self._settle(engine, frozen["phase"])
        if spec["report"] is not None:
            report, undo = spec["report"], (spec["report"].get("undo") or {}).get("account")
            if undo in self.ids:        # the switch really leaves that account, so Undo has one to go back to
                self._desktop(undo)
            engine.submit(_Finished(engine, report, account=keys.get(report["account"]),
                                    swap=lambda: self._desktop(report["account"])))
            engine.runner.wait(30)
        if self.scenario == "update-available":       # the real check, on the stand-in answer
            engine.action("check-update", {})

    def _desktop(self, aid):
        """Claude Desktop signed in to the account `aid` of the scenario, as a switch to it leaves the machine."""
        codex = self._active("codex")
        self._home(self.ids[aid], self.ids[codex["id"]] if codex else None)
        if codex is None:
            (Path(self.paths.codex_home) / "auth.json").unlink(missing_ok=True)
        self.engine.sense_active()

    @staticmethod
    def _settle(engine, phase):
        """Waits (a few seconds at most) until the showcase operation has reached its phase."""
        for _ in range(200):
            pending = engine.runner.pending()
            if pending is not None and pending["phase"] == phase:
                return
            time.sleep(0.025)

def build_demo(root, scenario, now=None, *, start=True, inline=False):
    """The engine of demo `scenario` (one of `SCENARIOS`) on synthetic data under `root`, started.
    `now` is the virtual clock's start (Unix seconds; default: the real time). `start=False` leaves the
    tick thread off and `inline=True` reads on the caller's thread, for tests that tick by hand; move the
    virtual clock with `engine.clock.advance(seconds)`."""
    if scenario not in fixtures.SCENARIOS:
        raise DeckError(f"Unknown demo scenario {scenario!r}. Choose one of: {', '.join(SCENARIOS)}.", "invalid")
    return _Builder(root, scenario, now, start=start, inline=inline).build()
