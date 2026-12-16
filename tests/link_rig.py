"""Two or three made-up Macs, linked, and a check that no two of them ever hold a usable copy of one sign-in (SPEC §6).

    rig = Rig(seed=7)
    main, laptop = rig.mac("Main"), rig.mac("Laptop")
    work = main.add("claude_cli", "work@example.test")
    rig.link(main, laptop)

Each Mac is the real engine on a synthetic home: the real database, vault, vault cipher, switch, renewal and Claude Code
adapter. Only the ends are made up: the providers (one TokenAuthority for all Macs, providers/fake.py), the login
keychain (`Keychains`: what `security` would answer, in memory), the process table, the person, and time, which moves
only when the test says so.

Everything that lasts on a Mac is a step: a file, a vault record, a commit, a keychain item, a renewal, a note. Steps
have names (`Mac.step`; `rig.steps` keeps them all), and at any of them a test can do something (`Mac.at`) or end
AccountDeck as a crash would (`Mac.crash`, `crash_everywhere`).

`rig.check()` walks every place of §6.12 on every Mac: no sign-in usable on two, and none lost that §6.13 doesn't allow
to be. It runs after every turn and every tick, costs well under a millisecond a Mac, and fails with the account, the
places and the last steps. What the real code catches and swallows is kept (`TokenAuthority.faults`) and comes up there,
and once more at `rig.close()`.

`rig.link` joins the Macs by the real pairing. Their notes go through `rig.hub`, whose faults a test switches on, or
through a shared folder; they travel when the test lets them (`rig.run`, `rig.live`). `Rig(moves=Moves)` gives each Mac
its moves; `RigLink` stands in for LinkService until P4's is there (`Rig(service=…)`). The names they use are SPEC
§11's "Agreed names".

A run is the same again with the same seed, its ids included.
"""
from __future__ import annotations

from tests.helpers import CLAUDE_USAGE, FAST            # first: it turns safe mode on

import base64
from contextlib import contextmanager
import copy
from dataclasses import dataclass
import errno
import fcntl
import fnmatch
import hashlib
import inspect
import itertools
import json
import os
from pathlib import Path
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.test_antigravity_store import FakeSecurity, _split

from accountdeck import __version__, cli_accounts, core, procs, switch_codex
from accountdeck import engine as engine_module
from accountdeck.config import Paths
from accountdeck.core import DB_FILE, UNFINISHED, VAULT_SUFFIX, DeckError, Vault, is_frozen, json_bytes, read_json
from accountdeck.engine import Engine
from accountdeck.link import crypto, protocol
from accountdeck.link.carrier import CarrierError, FolderCarrier, MemoryCarrier, MemoryHub
from accountdeck.link.fake_relay import FakeRelay
from accountdeck.link.keyring import Keyring, NoteCounter
from accountdeck.link.moves import Moves
from accountdeck.link.pairing import Pairing
from accountdeck.link.relay import RelayCarrier
from accountdeck.link import service as service_module
from accountdeck.link.service import LinkService
from accountdeck.platform import credstore
from accountdeck.platform.keychain import VAULT_SERVICE, KeychainError, VaultCipher, vault_account
from accountdeck.platform.procs_mac import MacProcessController
from accountdeck.procs import SCRIPT_RUNTIMES, FakeProcessController
from accountdeck.providers.claude_cli import ClaudeCLI, profile as cli_profile
from accountdeck.providers.fake import AuthorityCodex, FakeAntigravity, FakeClaude, NoLogin, TokenAuthority

START = 1_800_000_000.0         # when every rig begins, so that a run repeats exactly
USER = "casey"                  # the login name Claude Code files its keychain item under
WAL = DB_FILE + "-wal"
GIVEN = ("sent", "took", "forgotten")       # a giver's move in one of these: its copy is gone for good
PACE = 10.0                     # seconds between two ticks of `Rig.live`
RELAY, SETUP_TOKEN = "https://relay.example.test", "made-up-setup-token"
CARRIERS = ("memory", "folder", "relay")
# What the rig does itself until the code does it: the engine calls the link's `recover`, `tick` and `woke` (SPEC
# §6.11), the keyring is told the Mac's hardware (§3.4 `hw`), and `check` asks which holding a sign-in is from.
ENGINE_KNOWS_THE_LINK = hasattr(Engine, "_finish_start")
ENGINE_HAS_THE_THIRD_CLOCK = "real_uptime" in inspect.signature(Engine).parameters
KEYRING_KNOWS_THE_HARDWARE = "hw" in inspect.signature(Keyring).parameters
CHECK_ASKS_FOR_EPOCHS = len(inspect.signature(Keyring.check).parameters) > 2
BARRIER = "link-sync"           # the file the disk is flushed by before a note leaves (§6.1)
# The records of F3's and F4's switches on a copied Mac (link/copied.py, TAKE_OUT): fixed names, `link_move` "copied".
COPIED_SWITCHES = ("transaction-copy-out-claude", "transaction-copy-out-codex")
# How many ticks such a record that isn't over may hold up the look for a ghost in Claude Code. A start or the next pass
# rolls it back, so it is gone within one in the ordinary way; one that stays (its roll back fails at every pass) leaves
# the copied login in the app for good (REVIEW-CODE-2 R2-2).
COPY_OUT_TICKS = 3
# A sweep plays one scene again and again, each time with something at another of its moments: at its first, and from
# there at one in so many, a number of its own (`crash_everywhere` 4, the scenarios 3) unless ACCOUNTDECK_RIG_EVERY
# gives one for all of them. ACCOUNTDECK_RIG_EVERY=1 plays every moment, much longer: so it runs before a release, and
# after a change in moves.py (CONTRIBUTING).
RIG_EVERY = os.environ.get("ACCOUNTDECK_RIG_EVERY")


def sweep_stride(default):
    """One moment in how many a sweep plays: ACCOUNTDECK_RIG_EVERY when it is set (1: every one), else the sweep's own
    `default`."""
    return max(1, int(RIG_EVERY)) if RIG_EVERY else default


RENEWAL_NOTES = ("vault:cli-stash-", "vault:codex-stash-")      # the step that writes down that a renewal asks


def _asks(row):
    """Whether an account's row asks for a new sign-in."""
    return not is_frozen(row) and (row["credential_state"] == "reauth_required"
                                   or row["flags"].get("health") == "needs_signin")


def _stamp(path):
    """What changes whenever a file does; None when there is none."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return info.st_mtime_ns, info.st_size, info.st_ino


class Crash(BaseException):
    """AccountDeck ended here: nothing after this step happened. Not an Exception, as nothing may handle it; what still
    runs while the code unwinds meets another one at its next step."""


class Clock:
    """The time every Mac of a rig shares."""

    def __init__(self, at=START):
        self.at = at

    def __call__(self):
        return self.at


@dataclass(frozen=True)
class Copy:
    """One copy of a login. `usable`: that Mac could get a new access token with it (SPEC §6.12's table), provided the
    provider still takes it (`works`). `judged`: False while nobody can blame the Mac for having it (`Mac.copies`)."""
    mac: str
    place: str
    kind: str               # one of KINDS
    sign_in: object         # providers.fake.SignIn
    login: int              # its number: the newest one works
    usable: bool
    judged: bool = True
    row: tuple | None = None            # (provider, identity) of the account whose saved record this is
    given_up: bool = False              # AccountDeck asks for a new sign-in rather than try it (`Mac._cut_short`)
    replaced: bool = False              # a new sign-in took its place on this Mac: nobody's for good (§0A A56 point 1)
    KINDS = {
        "record": "an account's saved record",
        "older": "an older generation of one",
        "waiting": "the record of an account that came with a copied Mac, until its owner decides (§6.11)",
        "transaction": "the record of a switch",
        "stash": "a renewal on its way into the record, or a record nobody told the rig about",
        "transit": "link-out and link-in",
        "put away": "link-retired: it comes back when nobody else has one that works (§6.14)",
        "quarantine": "bytes AccountDeck couldn't read, kept for a person",
        "login": "the live login of Claude Code or Codex",
        "sign-in": "a sign-in folder, with its keychain item",
        "memory": "what a running session remembers",
    }

    @property
    def works(self):
        return self.sign_in.works(self.login)

    @property
    def kept(self):
        """AccountDeck still has the account by this copy: it comes to it by itself, or when its owner decides. Not by
        a login that a new sign-in took the place of (`replaced`): nothing brings that one back, sends it or saves it
        again, so an account that has only it left has lost its sign-in."""
        return self.works and not self.given_up and not self.replaced and (
            self.kind in ("transit", "put away", "waiting") or self.usable and self.kind not in ("older", "memory"))

    def __str__(self):
        state = "" if self.works else ", used up" if self.login < self.sign_in.newest else ", over"
        state += ", given up after a renewal that was cut short" if self.given_up else ""
        state += ", replaced by a new sign-in" if self.replaced else ""
        return f"{self.mac}: {self.place} (login {self.login}{state})"


@dataclass(frozen=True)
class Death:
    """With `reuse="end"`: somebody tried a used-up login again, and that ended the whole sign-in (`Rig.deaths`). Its
    account has to sign in again wherever it was in use."""
    sign_in: object         # providers.fake.SignIn
    login: int              # the one that was tried again ...
    by: str                 # ... by "AccountDeck" or a session ...
    mac: str                # ... on this Mac
    places: tuple           # [Copy]: what worked until then

    @property
    def on(self):
        """The Macs it died on: those that had the login that worked."""
        return sorted({one.mac for one in self.places})

    def __str__(self):
        return (f"{self.sign_in} died on {' and '.join(self.on) or 'no Mac'}, because {self.by} on {self.mac} used "
                f"login {self.login} again")


# ---- the login keychains ----

class Keychains(FakeSecurity):
    """Every made-up Mac's login keychain: what /usr/bin/security answers, in memory, for the keychain file it names.
    An add or a delete is a step of that Mac."""

    def __init__(self, rig):
        super().__init__()
        self.rig, self.locked = rig, set()          # the files of the keychains that are locked

    def run(self, args, stdin, *, value=None):
        words = _split(stdin.decode("ascii")[:-1]) if args == ["-i"] else args
        file, command = words[-1], words[0]
        mac = self.rig.mac_at(file)
        if command == "find-generic-password":
            # The attributes answer on a locked keychain too; only the value needs it open.
            return self._refused() if file in self.locked and "-w" in words else super().run(args, stdin, value=value)
        mac.alive()
        if file in self.locked:
            return self._refused()
        key = file, words[words.index("-s") + 1], words[words.index("-a") + 1]
        label = f"keychain:{key[1]}" + (" deleted" if command == "delete-generic-password" else "")
        if mac.fails(label):
            return 1, b"", b"security: The user name or passphrase you entered is not correct.\n"
        before = self.items.get(key)
        mac.step(label, done=False)
        answer = super().run(args, stdin, value=value)
        if answer[0] == 0:
            if before is not None and key in self.items and key[1].startswith(credstore.SERVICE):
                self.rig.authority.overwrite(f"{label} on {mac.name}", before, self.items[key])
            mac.step(label)
        return answer

    @staticmethod
    def _refused():
        return 36, b"", b"security: SecKeychainItemCopyContent: User interaction is not allowed.\n"

    def of(self, file):
        """{(service, account): value} of one keychain."""
        return {key[1:]: value for key, value in self.items.items() if key[0] == file}

    def replace(self, file, items):
        for key in [key for key in self.items if key[0] == file]:
            del self.items[key]
        for (service, account), value in items.items():
            self.put_item(file, service, account, value)

    def put_item(self, file, service, account, value):
        """What another program stores there (Claude Code, a restore): no step of AccountDeck's."""
        self.clock += 1
        self.items[file, service, account], self.changed[file, service, account] = value, self.clock


# ---- what makes a Mac's steps visible ----

class _Database:
    """The engine's connection. A commit that changed something is a step named after its tables, such as
    "db:accounts+link_moves"."""
    _WRITE = re.compile(r"\s*(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+(\w+)", re.I)

    def __init__(self, db, mac):
        self._db, self._mac, self._tables = db, mac, set()

    def execute(self, sql, *params):
        return self._ran(sql, self._db.execute(sql, *params))

    def executemany(self, sql, rows):
        return self._ran(sql, self._db.executemany(sql, rows))

    def _ran(self, sql, cursor):
        table = self._WRITE.match(sql)
        if table and cursor.rowcount:
            self._tables.add(table[1].lower())
        return cursor

    def commit(self):
        self._mac.alive()
        tables, self._tables = "+".join(sorted(self._tables)), set()
        if tables:
            if self._mac.fails("db:" + tables):
                raise sqlite3.OperationalError("database or disk is full")
            self._mac.step("db:" + tables, done=False)
        self._db.commit()
        if tables:
            self._mac.commits += 1
            self._mac.step("db:" + tables)

    def rollback(self):
        self._tables = set()
        self._db.rollback()

    def __getattr__(self, name):
        return getattr(self._db, name)


class _Vault(Vault):
    """The real vault. Its files are written by `atomic_write`, which the rig watches; here are the deletions."""

    def __init__(self, mac):
        super().__init__(mac.paths.data_dir / "vault", VaultCipher(mac.paths.data_dir, keychain=mac.keychain))
        self._mac = mac

    def remove(self, key):
        with self.lock:
            for name in (key, *(key + suffix for suffix in (".g1", ".g2", ".prev", ".restore"))):    # in Vault's order
                path = self.root / (name + VAULT_SUFFIX)
                if path.exists():
                    self._mac.step(f"vault:{name} deleted", done=False)
                    path.unlink()
                    self._mac.step(f"vault:{name} deleted")
            super().remove(key)


class _Processes(FakeProcessController):
    """A made-up process table that shows what the live one would (MacProcessController.snapshot): other programs are
    not in it, nor is a script that isn't Claude Code."""

    def snapshot(self):
        return [row for row in super().snapshot() if MacProcessController._relevant(self, row.name, row.path)
                and not (row.kind == "other" and row.name.lower() in SCRIPT_RUNTIMES)]

    def launch_claude_cli(self, claude_exe, config_dir, cwd):
        process = super().launch_claude_cli(claude_exe, config_dir, cwd)
        process["window"] = str(config_dir)
        return process

    def cli_enrollment_exited(self, process):
        """A sign-in window is known again after AccountDeck started anew, as a real Mac knows it by its pid: the record
        AccountDeck kept is from when it was open. One that came with a copy of another Mac never ran here."""
        if "window" not in process:
            return super().cli_enrollment_exited(process)
        return all(call[2]["exited"] for call in self.calls
                   if call[0] == "launch_claude_cli" and call[2]["window"] == process["window"])


class _SignInPage:
    """The helper of a Codex Add (providers.codex.RPC): it shows the page to sign in on. What the person does there is
    `Mac.sign_in`'s."""

    def __init__(self, _command, _home, **_options):
        pass

    def call(self, _method, _params):
        return {"authUrl": "https://auth.example.test/"}

    def close(self):
        pass


@dataclass
class _Hook:
    """Something to do at a step (`Mac.at`)."""
    pattern: object
    done: bool
    nth: int | None                     # None: every one
    when: object
    do: object
    seen: int = 0
    fired: str | None = None            # the step it was done at, the last time

    def due(self, label, done):
        if done != self.done or self.fired and self.nth is not None:
            return False
        if self.pattern is not None and not (self.pattern(label) if callable(self.pattern)
                                             else fnmatch.fnmatchcase(label, self.pattern)):
            return False
        if self.when is not None and not self.when():
            return False
        self.seen += 1
        return self.nth in (None, self.seen)


# ---- one Mac ----

class Mac:
    """One made-up Mac: its disk, keychain, processes and sessions, and the AccountDeck that runs on it (`engine`, None
    while it does not). `rig.mac(name)` makes one and starts AccountDeck on it."""

    def __init__(self, rig, name):
        self.rig, self.name = rig, name
        self.paths = Paths.synthetic(rig.folder / re.sub(r"[^a-z0-9]+", "-", name.lower()))
        self.root = self.paths.temp_root
        self.keychain = str(self.root / "made-up.keychain-db")
        self.processes = _Processes(self.paths, timings=FAST)
        self.hardware = hashlib.sha256(name.encode()).hexdigest()   # tells a copied Mac from its original (SPEC §3.4)
        self.sessions = []
        self.skew, self.awake, self.asleep = 0.0, 0.0, False
        self.speaks = None              # (lowest, highest) protocol version its notes know, instead of this build's own
        self.engine, self._id = None, None
        self.last, self.commits = None, 0           # its last step
        self.restored = False           # its data folder was put back, and AccountDeck has not started on it since
        self.forgetful = False          # ... or was at any time: its database may miss what it once decided
        self.unlinked_since = False     # ... and its link has ended since that copy was made
        self.unheard = False            # all of it was put back, and it has not heard from its peers since
        self.unseen = False             # all of it came from another Mac, and AccountDeck has never started on it
        self.original = None            # ... and that Mac's name
        self._dead = None               # (disk, keychain) at the crash, until `_bury`
        self._power = None              # the same as of the last flush, while a power cut is being waited for
        self._ticked = 0.0              # `awake` at its last tick, or when AccountDeck started
        self._hooks, self._failing, self._stores = [], set(), []
        self._seen, self._rows, self._cipher, self._ghosts = {}, None, None, {}
        self._copy_out = 0              # ticks in a row with F3's or F4's own record not over (COPY_OUT_TICKS)

    def __repr__(self):
        return f"Mac({self.name!r})"

    # ---- time ----
    def clock(self):
        return self.rig.clock() + self.skew

    def monotonic(self):
        """Seconds this Mac was awake: time.monotonic() stands still while a Mac sleeps."""
        return self.awake

    def uptime(self):
        """Seconds that went on in its sleep too: time.clock_gettime(time.CLOCK_MONOTONIC)."""
        return self.rig.clock() - START

    # ---- AccountDeck starts and stops ----
    def start(self):
        """AccountDeck starts on what is on the disk and in the keychain."""
        if self.engine is not None:
            raise AssertionError(f"AccountDeck already runs on {self.name}")
        authority, clock = self.rig.authority, self.clock
        store = credstore.KeychainCredStore(self.paths, keychain=self.keychain, accounts=(USER,))
        engine = Engine(
            self.paths, procs=self.processes, vault=_Vault(self), antigravity=FakeAntigravity(self.paths), clock=clock,
            providers={"claude": FakeClaude(self.paths, [(0, CLAUDE_USAGE)], now=clock),
                       "claude_cli": ClaudeCLI(self.paths, authority.http(self.name), clock=clock, store=store),
                       "codex": AuthorityCodex(self.paths, authority, self.name, now=clock, timings=FAST)},
            real_time=clock, real_monotonic=self.monotonic, status_sources={}, timings=FAST, start=False, inline=True,
            **({"real_uptime": self.uptime} if ENGINE_HAS_THE_THIRD_CLOCK else {}))
        engine._doctor_due = float("inf")           # it looks at this computer's own folders
        engine.cli.sleep = self.rig.pass_time       # between two tries of a move (SPEC §6.1), once P3 waits by it
        engine.prefs.set_internal("cli_autoswitch", self.rig.autoswitch)
        self.engine, self.restored, self.unseen, self._ticked = engine, False, False, self.awake
        self.unheard = self.unheard and bool(self.link.store.peers())
        self.rig.note(f"{self.name}: AccountDeck started")
        self.rig.check()
        self.unlinked_since = False
        return engine

    def stop(self):
        """AccountDeck quits."""
        engine, self.engine = self.engine, None
        if engine is not None:
            engine.stop()
            self._stores.clear()
            self.rig.note(f"{self.name}: AccountDeck quit")

    def restart(self):
        self.stop()
        return self.start()

    def gone(self):
        """This Mac is gone for good, with all that is on it: lost, wiped or broken. (One that is only off still has
        what it has.) What nobody else has is not AccountDeck's loss."""
        self.stop()
        self.rig.check()
        self.sessions.clear()
        self.rig.macs.remove(self)
        self.rig.note(f"{self.name}: gone for good")
        self.rig.take_stock()

    def tick(self):
        """One engine tick, with everything in it. False when no AccountDeck runs here or the Mac sleeps."""
        if self.engine is None or self.asleep or self._dead:
            return False
        self._awake_since_the_last_tick()
        with self._speaking():
            self.engine.tick()
            self._let_jobs_end()
            if not ENGINE_KNOWS_THE_LINK:
                self.link.tick(self.clock(), self.engine._machine)
                self._let_jobs_end()
        self._look_for_ghosts()
        self.rig.check()
        return True

    def _let_jobs_end(self):
        """A switch or a repair that a tick or a note began runs on a thread of its own. Nothing else happens until it
        is over, or waits for a session that still runs: otherwise the same seed would not be the same run."""
        runner, until = self.engine.runner, time.monotonic() + 30
        while runner.busy and not self._dead:
            job = runner.pending() or {}
            if job.get("phase") == "waiting_idle" and {one["pid"] for one in job["waiting_on"]} & {
                    row.pid for row in self.processes.snapshot()}:
                return
            if time.monotonic() > until:
                raise AssertionError(f"a job on {self.name} does not end: {job.get('message')}")
            runner.wait(0.005)
        self.alive()                            # the crash may have been on that thread

    def _awake_since_the_last_tick(self):
        """The engine ticks every few seconds, and takes a longer gap for a sleep, after which it reads no account for
        half a minute (`Engine._check_resume`). In a test the last tick may be an hour ago: what this Mac was awake for
        is no gap, so that its reads and renewals go on. A sleep and a clock that jumped stay as they are."""
        awake, self._ticked = self.awake - self._ticked - self.engine.tick_seconds, self.awake
        if awake > 0:
            self.engine._wall += awake
            self.engine._mono += awake

    def _look_for_ghosts(self):
        """A login is in Claude Code that has no business there: a session wrote back one of an account this Mac gave
        away, or it is one that rests here (`_resting`), which may be in Codex too. AccountDeck has two ticks to take it
        out (SPEC §6.1, rule 3; §0A A12, point 1); then this fails. An unfinished switch, a locked keychain,
        `rig.excused` and, for Codex, a running one hold that up. The switch of F3 or F4 on a copied Mac holds it up for
        COPY_OUT_TICKS ticks at most (REVIEW-CODE-2 R2-2)."""
        copies, given = self.copies(), {sign_in for sign_in, _move in self.rig._given(self)}
        resting = self._resting(copies)
        switches = self._switches()
        self._copy_out = self._copy_out + 1 if any(switches.values()) else 0
        waits = self.keychain in self.rig.keychains.locked or not all(switches.values()) or (
            self._copy_out and self._copy_out <= COPY_OUT_TICKS)
        for app, provider, ghosts, held in (
                ("Claude Code", "claude_cli", given | resting, waits),
                ("Codex", "codex", resting, any(session.provider == "codex" for session in self.sessions))):
            now = next((found for found in self.rig.authority.found(self.live_login(provider) or "")
                        if found[0] in ghosts - self.rig.excused), None)
            before, ticks = self._ghosts.get(provider, (None, 0))
            ticks = 0 if now is None or held else ticks + 1 if now == before else 1
            self._ghosts[provider] = now, ticks
            if ticks > 2:
                line, login = now
                why = f"{self.name} gave away" if line not in resting else (
                    f"came with a copy of {self.original}" if self.original else f"{self.name} put away")
                self.rig._fail(f"{app} on {self.name} has login {login} of {line}, which {why}, and AccountDeck left "
                               "it there", [one for one in copies if one.sign_in is line])

    def _resting(self, copies):
        """{SignIn}: what AccountDeck has here and doesn't use: put away (§6.14), or come with a copied Mac and not
        decided yet. Nothing has used its login up, so a session that knows it goes on with it and can write it back.
        One that is in use here again doesn't rest."""
        put_away = {found[0] for move in self.tables().moves if move["state"] == "retired"
                    and (found := self.rig.authority.by_fingerprint(move["fingerprint"]))}
        return (put_away | {one.sign_in for one in copies if one.kind in ("waiting", "put away")}) - {
            one.sign_in for one in copies if one.kind == "record" and one.usable}

    def _switches(self):
        """{key: own} of the switch records here that hold a login and are not over (`copies`' usable "transaction"
        ones): `own` for F3's and F4's while the Mac is still a copied Mac (§0A A32 point 1)."""
        found, copied = {}, None
        for path in sorted(self.paths.data_dir.glob("vault/transaction-*" + VAULT_SUFFIX)):
            logins, status = self._logins(path, record=True)
            if logins and status in UNFINISHED:
                key = path.name.removesuffix(VAULT_SUFFIX).partition(".")[0]
                if copied is None:
                    copied = "copied" in self.tables().meta
                found[key] = key in COPIED_SWITCHES and copied
        return found

    def turn(self):
        """One turn of its link thread: what is due goes out, what came is taken. True when there was something."""
        if self.engine is None or self.asleep or self._dead:
            return False
        with self._speaking():
            moved = self.link.turn()
            self._let_jobs_end()
        self.unheard = self.unheard and not all(            # the last note of a Mac that left counts, fresh or not
            self.link.fresh(peer["mac"]) or "goodbye" in peer["info"] for peer in self.link.store.peers())
        self.rig.check()
        return moved

    def _speaking(self):
        low, high = self.speaks or (protocol.PV_MIN, protocol.PV_MAX)
        return mock.patch.multiple(protocol, PV_MIN=low, PV_MAX=high)

    def sleep(self):
        self.asleep = True
        self.rig.note(f"{self.name}: asleep")

    def wake(self):
        self.asleep = False
        self.rig.note(f"{self.name}: awake")
        if self.engine is not None and not ENGINE_KNOWS_THE_LINK:
            self.link.woke()

    # ---- steps ----
    def alive(self):
        if self._dead:
            raise Crash(f"AccountDeck on {self.name} has crashed")

    def step(self, label, *, done=True):
        """Something that lasts has happened on this Mac, or (`done` False) is about to. The labels: "vault:<record>",
        "vault:<record> deleted", "file:<path on the Mac>", "db:<table>+<table>", "keychain:<service>",
        "keychain:<service> deleted", "provider:ask", "provider:answer" and "note:<slot>"."""
        with self.rig.lock:
            self.alive()
            if done:
                self.last = label
                self.rig.note(f"{self.name}: {label}")
            due = [hook for hook in self._hooks if hook.due(label, done)]
        for hook in due:                # outside the lock: it may wait for another thread's steps
            hook.fired = label
            hook.do()

    def fail(self, label, on=True):
        """From now on every step of that name (a pattern, as for `at`) fails and changes nothing: a file or a commit as
        on a full disk, a keychain item as when `security` is refused. `on=False` ends that."""
        (self._failing.add if on else self._failing.discard)(label)

    def fails(self, label):
        return any(fnmatch.fnmatchcase(label, pattern) for pattern in self._failing)

    def at(self, after=None, do=None, *, before=None, nth=1, when=None):
        """Calls `do()` at the `nth` step named `after` (a pattern: "vault:link-out-*"), or just `before` one, or with
        `nth=None` at every such step. With `when`, only steps at which that is true count:
        `mac.at(do=…, when=lambda: mac.move_state() == "sent")`. Answers the hook: `fired` is the step it was at."""
        if (after is not None) and (before is not None):
            raise ValueError("after one step or before one, not both")
        hook = _Hook(after if before is None else before, before is None, nth, when, do)
        self._hooks.append(hook)
        return hook

    def changed_silently(self):
        """A `when` for `at` and `crash`: true when the disk is not as the last step left it."""
        left = {"shape": self._shape()}
        self.at(do=lambda: left.update(shape=self._shape()), nth=None)
        return lambda: self._shape() != left["shape"]

    def _shape(self):
        return {path: _stamp(path) for folder, _folders, files in os.walk(self.root)
                for path in (folder, *(os.path.join(folder, name) for name in files
                                       if not name.startswith(DB_FILE) and name != BARRIER))}

    @contextmanager
    def crash(self, after=None, *, before=None, nth=1, when=None, must=True, power=False):
        """AccountDeck on this Mac ends at that step (`at` says how to name one), in the middle of whatever runs in the
        `with` block. After the block it does not run, and the disk and the keychain are as they were at that step;
        `start()` starts it again. Sessions live on. Fails when the step never came, unless `must` is False.

        With `power` the power goes: what nothing has flushed to the disk itself is lost as well. An F_FULLFSYNC on any
        file of this Mac, and so core.atomic_write too, flushes everything written until then; a commit, a deletion
        and a keychain item alone don't."""
        hook = self.at(after, self._die, before=before, nth=nth, when=when)
        first = len(self.rig.steps)
        self._power = self._now() if power else None
        try:
            yield hook
        except BaseException:
            if not self._dead:
                raise                   # nothing to do with the crash
        finally:
            self._hooks.remove(hook)
            self._power = None
            if self._dead:
                self._bury()
        if must and not hook.fired:
            raise AssertionError(f"{self.name} never came to that step. The steps were:\n  "
                                 + "\n  ".join(self.rig.steps[first:]))

    def kill(self):
        """AccountDeck ends now, between two steps."""
        with self.crash(when=lambda: False, must=False):
            self._die()

    def flushed(self):
        """Everything on this Mac is on its disk for good."""
        if self._power:
            self._power = self._now()

    def _now(self):
        return self._disk(), self.rig.keychains.of(self.keychain)

    def _die(self):
        if self.last == "provider:answer":              # what it was told a moment ago is nowhere yet (SPEC §6.13)
            line = next(use["sign_in"] for use in reversed(self.rig.authority.uses)
                        if (use["mac"], use["by"]) == (self.name, "AccountDeck"))
            line.stray = line.newest
        elif self.last == "provider:ask" or self.last.startswith(RENEWAL_NOTES):
            self._cut_short()
        self._dead = self._power or self._now()
        self.rig.note(f"{self.name}: CRASH")
        raise Crash(f"AccountDeck on {self.name} crashes here")

    def _cut_short(self):
        """AccountDeck ends between the note that it renews a saved login and the answer on the disk. Once it runs again
        it can't tell whether the provider got the request, so whether that login is used up, and it asks for a new
        sign-in rather than try it again (`CLIAccounts._adopt`, `AccountService.settle_renewal`: the rule since 2.2,
        which `RenewingTests` plays step by step). Where no request left, the login still works: the check takes it for
        given up on this Mac for as long as the account asks here (`_in_the_vault`), so that a Mac which asks for a
        sign-in that works is caught everywhere else. Only the login that the note names (`before`), while the account's
        record still is that one: a note that a later sign-in has made meaningless marks nothing."""
        rows = self.tables().accounts
        for path in sorted(self.paths.data_dir.glob("vault/*-stash-*" + VAULT_SUFFIX)):
            try:
                note = json.loads(self.opened(path.read_bytes()) or b"{}")
            except ValueError:
                continue
            key = path.name.removesuffix(VAULT_SUFFIX).rpartition("-")[2]
            if not isinstance(note, dict) or note.get("result") or note.get("spent") or key not in rows:
                continue
            about = self.rig.authority.by_fingerprint(note.get("before"))
            for line, login in self._logins(self.paths.data_dir / "vault" / (key + VAULT_SUFFIX), record=True)[0]:
                if (line, login) == about:
                    self.rig._cut[line] = self.name, login
                    self.rig._cut_asked.discard(line)
                    self.rig.note(f"{self.name}: the renewal of {line} is cut short before its answer")

    def _bury(self):
        engine, self.engine = self.engine, None
        if engine is not None:
            try:
                engine.stop()
            except BaseException:       # whatever it still wanted to do is not done
                pass
        for store in self._stores:
            store.db.close()
        self._stores.clear()
        (disk, keychain), self._dead = self._dead, None
        self._lay_down(disk, keychain)
        long_ago = time.time() - 3600           # its locks on Claude Code's login: a later start takes them at once
        for lock in (self.paths.claude_cli_refresh_lock, self.paths.claude_cli_legacy_lock,
                     self.paths.claude_cli_config_lock, self.paths.claude_cli_home / ".storage-write.lock"):
            if lock.is_dir():
                os.utime(lock, (long_ago, long_ago))

    # ---- the disk and the keychain, kept and put back ----
    def _disk(self, below=None):
        """{path: (bytes, time changed), or None for a folder} of everything on this Mac, or in the folder `below`."""
        kept = {}
        for folder, folders, files in os.walk(below or self.root):
            for name in folders:
                kept[os.path.join(folder, name)] = None
            for name in files:
                if not name.endswith("-shm"):           # SQLite makes it anew from the WAL
                    path = os.path.join(folder, name)
                    with open(path, "rb") as stream:
                        kept[path] = stream.read(), os.fstat(stream.fileno()).st_mtime_ns
        return kept

    def _lay_down(self, disk, keychain=None, below=None):
        """Makes the Mac (or `below`) hold exactly what `_disk` read."""
        shutil.rmtree(below or self.root)
        Path(below or self.root).mkdir()
        for path, kept in disk.items():
            if kept is None:
                os.makedirs(path, exist_ok=True)
        for path, kept in disk.items():
            if kept is not None:
                with open(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600), "wb") as stream:
                    stream.write(kept[0])
                os.utime(path, ns=(kept[1], kept[1]))
        if keychain is not None:
            self.rig.keychains.replace(self.keychain, keychain)
        self._seen.clear()
        self.commits += 1

    def copy(self):
        """A copy of this Mac as it is now, as Time Machine makes one: `put_back` puts all of it or a part back."""
        return SimpleNamespace(mac=self, disk=self._disk(), keychain=self.rig.keychains.of(self.keychain))

    def put_back(self, saved, what="data"):
        """Puts `saved` back (AccountDeck must not run): "data" is AccountDeck's data folder alone, the keychain stays;
        "database" only the database in it; "whole" the Mac, with its keychain and Claude Code's and Codex's logins.

        `check` passes over a data folder put back until AccountDeck has started on it: that start has to put it right.
        It passes over a whole Mac until that has heard from its peers: nothing on it can know before (SPEC §6.12). What
        the copy itself doesn't have any more is nobody's loss; what that start throws away is.

        `saved` may be another Mac's: its folder, put here by hand, or the whole of it, as Migration Assistant or a new
        logic board does it (`rig.mac(name, copy_of=saved)`). AccountDeck's first start has to notice either (SPEC
        §6.11), and until then `check` passes over it."""
        if self.engine is not None:
            raise AssertionError("Quit AccountDeck first")
        self.rig.check()                        # what was lost until now is not the copy's doing
        data, foreign = str(self.paths.data_dir), saved.mac is not self
        disk, keychain = self._as_mine(saved) if foreign else (saved.disk, saved.keychain)
        if what == "whole":
            self._lay_down(disk, keychain)
            self.unheard, self.unseen = not foreign, foreign
        elif what == "data":
            self._lay_down({path: value for path, value in disk.items() if path.startswith(data + os.sep)}, below=data)
        elif what == "database":
            for name in (DB_FILE, WAL, DB_FILE + "-shm"):
                path = os.path.join(data, name)
                Path(path).unlink(missing_ok=True)
                if path in disk:
                    Path(path).write_bytes(disk[path][0])
            self.commits += 1
        else:
            raise ValueError("data, database or whole")
        if foreign:
            self.original = saved.mac.name
            self._rename_paths(saved.mac)
        self.restored = self.forgetful = True
        self.unlinked_since = what == "data" and not foreign and self._link_has_ended()
        self.rig.note(f"{self.name}: " + (f"set up from a copy of {self.original}" if foreign and what == "whole" else
                                          f"put back from a copy{' of ' + self.original if foreign else ''} ({what})"))
        self.rig.take_stock()

    def keyring(self):
        """This Mac's keyring, as AccountDeck opens it."""
        return Keyring(self.paths.data_dir, **self.own_keys())

    def own_keys(self):
        """What a Keyring would ask the system for: the keychain, and whose hardware this is."""
        return {"keychain": self.keychain, **({"hw": self.hardware} if KEYRING_KNOWS_THE_HARDWARE else {})}

    def _link_has_ended(self):
        """What the ledger item says, which outlives the link (SPEC §3.4)."""
        try:
            known = self.keyring().load_ledger()
        except KeychainError:
            return False
        return known is not None and known.main is None

    def _as_mine(self, saved):
        """The disk and the keychain in `saved`, another Mac's copy, with this Mac's paths. Two real Macs of one person
        have the same, and keychain items are named after them; made-up Macs have a home each."""
        old = saved.mac
        mine = {path: f"{self.root}{path.removeprefix(str(old.root))}" for path in saved.disk}
        names = {vault_account(old.paths.data_dir): vault_account(self.paths.data_dir),
                 **{credstore.service_name(path): credstore.service_name(mine[path]) for path in saved.disk
                    if os.path.dirname(path) == str(old.paths.cli_enroll)}}             # an open sign-in window's
        return ({mine[path]: kept for path, kept in saved.disk.items()},
                {tuple(names.get(name, name) for name in item): value for item, value in saved.keychain.items()})

    def _rename_paths(self, old):
        """The same inside the vault, which keeps full paths of an open sign-in window's folder and of the files a Codex
        switch replaced: on this Mac AccountDeck must not reach for the other one's."""
        for path in self.paths.data_dir.glob("vault/*" + VAULT_SUFFIX):
            text, changed = self.opened(path.read_bytes()) or b"", path.stat().st_mtime_ns
            if f"{old.root}{os.sep}".encode() in text:
                text = text.replace(f"{old.root}{os.sep}".encode(), f"{self.root}{os.sep}".encode())
                path.write_bytes(self._cipher[1](text))
                os.utime(path, ns=(changed, changed))

    def damage_database(self):
        """The database becomes unreadable: the next start puts the newest of its own backups back
        (`engine.store.backup()` makes one)."""
        if self.engine is not None:
            raise AssertionError("Quit AccountDeck first")
        (self.paths.data_dir / WAL).unlink(missing_ok=True)
        (self.paths.data_dir / DB_FILE).write_bytes(b"SQLite format 3\0" + b"\xff" * 8192)
        self.restored = self.forgetful = True
        self.commits += 1
        self.rig.note(f"{self.name}: its database is damaged")

    # ---- the keychain ----
    def lock(self):
        """Locks the login keychain. A running AccountDeck keeps the vault key it has read; any other item is
        refused."""
        self.rig.keychains.locked.add(self.keychain)

    def unlock(self):
        self.rig.keychains.locked.discard(self.keychain)

    def item(self, service=credstore.SERVICE):
        """What Claude Code's keychain item (or another) holds, or None."""
        value = self.rig.keychains.items.get((self.keychain, service, USER))
        return None if value is None else json.loads(value)

    # ---- where the logins are (SPEC §6.12) ----
    def tables(self):
        """What the disk says now, whatever AccountDeck is doing: `accounts` {id: row}, `moves` [row, the oldest first]
        and `linked`, the link's account rows, `meta` its link_meta; `read` False while the database is missing or
        damaged, so that its empty tables say nothing."""
        path = self.paths.data_dir / DB_FILE
        stamp = self.commits, _stamp(path), _stamp(path.with_name(WAL))
        if self._rows is None or self._rows.stamp != stamp:
            found = SimpleNamespace(stamp=stamp, accounts={}, moves=[], linked=[], meta={}, looked=False, read=False)
            if stamp[1]:
                db = core._read_only(path, immutable=not (stamp[2] and stamp[2][1]))
                db.row_factory = sqlite3.Row
                try:
                    for row in db.execute("SELECT * FROM accounts"):
                        found.accounts[row["id"]] = {**dict(row), "flags": json.loads(row["flags"] or "{}")}
                    found.moves = [dict(row) for row in db.execute("SELECT * FROM link_moves ORDER BY created, rowid")]
                    found.linked = [dict(row) for row in db.execute("SELECT * FROM link_accounts")]
                    found.meta = {row["k"]: json.loads(row["v"]) for row in db.execute("SELECT k, v FROM link_meta")}
                    found.read = True
                except sqlite3.DatabaseError:
                    pass                    # damaged: no row says anything
                finally:
                    db.close()
            self._rows = found
        return self._rows

    def opened(self, blob):
        """A vault record's bytes in clear, read past AccountDeck: also while the keychain is locked. None when it is
        not one of this Mac's."""
        key = self.rig.keychains.items.get((self.keychain, VAULT_SERVICE, vault_account(self.paths.data_dir)))
        if key is None:
            return None
        if self._cipher is None or self._cipher[0] != key:
            cipher = VaultCipher(self.paths.data_dir, keychain=self.keychain)
            cipher._key = base64.urlsafe_b64decode(key + b"=" * (-len(key) % 4))
            self._cipher = key, cipher
        try:
            return self._cipher[1](blob, decrypt=True)
        except DeckError:
            return None

    def _logins(self, path, *, record=False):
        """([(SignIn, login)] in the file, its "status" when it is a record that has one); read again only when the file
        changed. `_replaced` says whether that record has the mark `replaced`."""
        stamp = _stamp(path)
        if stamp is None:
            return (), None
        known = self._seen.get(str(path))
        if known is None or known[0] != stamp:
            data, status, replaced = Path(path).read_bytes(), None, False
            if record:
                data = self.opened(data) or b""
                if b'"status"' in data:
                    status = json.loads(data).get("status")
                replaced = b'"replaced"' in data and json.loads(data).get("replaced") is True
            known = self._seen[str(path)] = stamp, tuple(self.rig.authority.found(data)), status, replaced
        return known[1:3]

    def _replaced(self, path):
        """Whether the record just read (`_logins`) is a put-away login that a new sign-in replaced (§0A A56)."""
        known = self._seen.get(str(path))
        return known is not None and known[3]

    def copies(self):
        """[Copy]: every login on this Mac, wherever it is. Not `judged` yet: the data folder while it is a copy just
        put back (`restored`), and everything while the whole Mac is (`unheard`, `unseen`). And of a sign-in that rests
        here (`_resting`), what Claude Code and Codex have of it: the live login is `_look_for_ghosts`' to judge, and
        what a session remembers nobody can take from it."""
        found, judged = [], not (self.restored or self.unheard or self.unseen)

        def add(place, kind, usable, logins, row=None, passed_over=(), given_up=False, replaced=()):
            found.extend(Copy(self.name, place, kind, line, login, usable, judged and line not in passed_over, row,
                              given_up and self.rig._cut.get(line) == (self.name, login), (line, login) in replaced)
                         for line, login in logins)
        self._in_the_vault(add)
        # The login a new sign-in replaced is never saved again either (`AccountService.left`), for as long as Codex
        # has exactly the one that was put away. One that Codex has renewed since is its own again.
        nobodys = {(one.sign_in, one.login) for one in found if one.replaced}
        for pattern, place, kind in (("work/login-*/auth.json", "a Codex sign-in folder", "sign-in"),
                                     ("work/probe-*/auth.json", "a Codex helper's folder", "stash"),
                                     ("cli-enroll/*/.credentials.json", "a sign-in folder", "sign-in")):
            for path in sorted(self.paths.data_dir.glob(pattern)):
                add(place, kind, True, self._logins(path)[0])
        judged, resting = not (self.unheard or self.unseen), self._resting(found)
        for (service, _account), value in self.rig.keychains.of(self.keychain).items():
            if service == credstore.SERVICE:
                add("Claude Code's keychain item", "login", True, self.rig.authority.found(value), None, resting)
            elif service.startswith(credstore.SERVICE):
                add("a sign-in's own keychain item", "sign-in", True, self.rig.authority.found(value))
        add("Claude Code's .credentials.json", "login", True, self._logins(self.paths.claude_cli_credentials)[0], None,
            resting)
        add("Codex's auth.json", "login", True, self._logins(self.paths.codex_home / "auth.json")[0], None, resting,
            replaced=nobodys)
        for session in self.sessions:
            if session.login is not None:
                logins = self.rig.authority.found(session.login)
                add(f"the memory of {session}", "memory", True, logins, None,
                    {line for line, _login in logins} if session.copied else resting)
        return found

    def _in_the_vault(self, add):
        """The records. A saved one counts as usable unless its row is frozen: one without a row too, as a start can
        make an account of it. So does any record nobody told the rig about: better a question than a blind spot."""
        rows = self.tables().accounts
        for path in sorted(self.paths.data_dir.glob("vault/*" + VAULT_SUFFIX)):
            logins, status = self._logins(path, record=True)
            if not logins:
                continue
            name = path.name.removesuffix(VAULT_SUFFIX)
            key, _, older = name.partition(".")
            if re.fullmatch(r"[0-9a-f]{32}", key):
                row = rows.get(key)
                whose = f"{row['label']}'s saved record" if row else "a saved record without an account"
                kind, state = "older" if older else "record", f", {row['owner']}" if row else ""
                if is_frozen(row) and "copied" in row["flags"]:
                    kind, state = "waiting", ", which came with a copied Mac"
                add(f"{whose}{' (' + older + ')' if older else ''}{state}", kind, not is_frozen(row), logins,
                    row and (row["provider"], row["identity"]), given_up=bool(row) and _asks(row))
            elif key.startswith("transaction-"):
                # §0A A32 point 1: F3's and F4's own switch holds the copied login it takes out of the app, until it is
                # over; a start rolls it back into the app. The same login on the same Mac, while it is still a copy.
                own = key in COPIED_SWITCHES and status in UNFINISHED and "copied" in self.tables().meta
                add(f"the record of a switch ({status})", "transaction", status in UNFINISHED, logins, None,
                    {line for line, _login in logins} if own else ())
            elif key.startswith(("link-out-", "link-in-")):
                add(f"the record {key[:key.rindex('-') + 7]}", "transit", False, logins)
            elif key.startswith("link-retired-"):
                add(f"the record {key[:20]}", "put away", False, logins,
                    replaced=logins if self._replaced(path) else ())
            elif key.startswith("quarantine-"):
                add(f"the record {key[:20]}", "quarantine", False, logins)
            else:
                add(f"the record {key[:20]}", "stash", True, logins)

    # ---- the link ----
    @property
    def link(self):
        """The engine's LinkService (or RigLink)."""
        return self.engine.link

    @property
    def id(self):
        """Its id in the link, also while AccountDeck doesn't run; None before it has one."""
        if self.engine is not None:
            self._id = self.link.store.meta("mac")
        return self._id

    def move_state(self, who=None):
        """The state of the newest move on this Mac (of that account), as the disk has it; None without one."""
        states = [move["state"] for move in self.tables().moves if who is None or move["identity"] == who.identity]
        return states[-1] if states else None

    def asks(self):
        """{(provider, identity)}: the accounts for which this Mac asks for a new sign-in, as the disk has it."""
        rows = self.tables()
        return {(row["provider"], row["identity"]) for row in rows.accounts.values() if _asks(row)
                } | {(row["provider"], row["identity"]) for row in rows.linked if row["status"] == "signin"}

    # ---- the accounts ----
    def account(self, who, provider=None):
        """AccountDeck's row of an account, named by its email or a SignIn; None when it has none."""
        email, provider = (who, provider) if isinstance(who, str) else (who.email, who.provider)
        found = [row for row in self.engine.store.accounts()
                 if row["email"] == email and provider in (None, row["provider"])]
        if len(found) > 1:
            raise AssertionError(f"{email} has accounts with several apps: name one")
        return found[0] if found else None

    def record(self, who, provider=None):
        """The account's saved record, or None."""
        row = self.account(who, provider)
        return self.engine.vault.get(row["id"]) if row and self.engine.vault.path(row["id"]).exists() else None

    def add(self, provider, email, *, live=False, **how):
        """A sign-in made in the browser and saved here, as Add ends (`sign_in` runs the whole Add). With `live` it is
        also the login Claude Code or Codex uses here. Answers its SignIn.

        On a Mac where Claude Code was never signed in there is no keychain item: AccountDeck then writes its login to
        .credentials.json, and Claude Code's own first write moves it into the keychain. `live` makes the item."""
        sign_in, login = self.rig.authority.sign_in(provider, email, **how)
        if live:
            self.store_login(provider, *((login,) if provider == "codex" else login))
        if provider == "codex":
            adapter = self.engine.providers["codex"]
            self.engine.accounts.save("codex", login, adapter.identity(login), source="login")
        else:
            record = cli_profile(*login, self.clock())
            record["verified"] = record["fingerprint"]
            self.engine.cli.save(record, source="enrollment")
        self.rig.check()
        return sign_in

    def sign_in(self, email, *, provider="claude_cli", **how):
        """Add as a person does it. Claude Code: the window opens, they sign in, they close it, and the next ticks take
        the login, whose ends Claude Code stamped by this Mac's clock (`own_ends`). Codex: they sign in on the page and
        choose Save Sign-In. Answers its SignIn."""
        if provider == "codex":
            self.confirm("add", provider="codex")
            sign_in, login = self.rig.authority.sign_in(provider, email, **how)
            (self.engine.login["_flow"].home / "auth.json").write_bytes(json_bytes(login))
            self.rig.stored(login)
            self.confirm("finish-login", provider="codex")
            self.rig.check()
            return sign_in
        self.engine.cli.begin_enrollment()
        _name, folder, process = next(call for call in reversed(self.processes.calls) if call[0] == "launch_claude_cli")
        sign_in, (credentials, account) = self.rig.authority.sign_in("claude_cli", email, **how)
        credentials = self.own_ends(credentials)
        self.rig.keychains.put_item(self.keychain, credstore.service_name(folder), USER,
                                    credstore.encode(credentials).encode("ascii"))
        Path(folder, ".claude.json").write_bytes(json_bytes({"oauthAccount": account}))
        process["exited"] = True
        self.rig.stored(credentials)
        return sign_in

    def type_login(self, provider, email, **how):
        """A sign-in typed in a terminal (`/login`, `codex login`): it is the live login at once, and AccountDeck has
        not been asked. Claude Code stamps its ends by this Mac's clock (`own_ends`). Answers its SignIn."""
        sign_in, login = self.rig.authority.sign_in(provider, email, **how)
        self.store_login(provider, *((login,) if provider == "codex" else (self.own_ends(login[0]), login[1])))
        self.rig.note(f"{self.name}: {email} signed in by hand")
        return sign_in

    def renew(self, who, provider=None):
        """AccountDeck renews the account's saved login now, as it renews the one a switch goes to, and also one that it
        renewed a moment ago, which a switch leaves alone (SPEC §6.3 R7)."""
        row = self.account(who, provider)
        if row["provider"] == "codex":
            self.engine.accounts.renew_codex(row, self.engine.vault.get(row["id"]))
        else:
            with mock.patch.object(cli_accounts, "PROVEN_FOR", 0.0, create=True):
                self.engine.cli.refresh(row["id"], for_switch=True)
        self.rig.check()

    def own_ends(self, credentials, fresh=("expiresAt", "refreshTokenExpiresAt")):
        """Claude Code's `credentials` as Claude Code keeps a login it got itself: it stamps each end the answer just
        gave (`fresh`: the access token's and, at a sign-in, the sign-in's) from this Mac's clock and the answer's
        `expires_in`, as AccountDeck's renewals do, so a clock a day ahead writes ends a day late (SPEC §0A A44 point
        1). The made-up provider's own ends are by the true clock. Anything else (Codex's auth.json) is as it was."""
        fields = credentials.get("claudeAiOauth") if isinstance(credentials, dict) else None
        if not isinstance(fields, dict) or not self.skew:
            return credentials
        shift = int(self.skew * 1000)
        return {**credentials, "claudeAiOauth": {**fields, **{key: fields[key] + shift for key in fresh
                                                              if isinstance(fields.get(key), int)}}}

    def confirm(self, name, *, consent="now", **body):
        """What a person does in AccountDeck that shows a plan first ("switch", "add", "recover"...): the plan, then
        yes, then it runs to its end. Answers its report. With consent="idle" a Codex switch waits for the sessions that
        run, and this comes back meanwhile."""
        plan = self.engine.action("switch-plan", body if name == "switch" else {**body, "purpose": name})["plan"]
        said = {} if plan["provider"] == "claude_cli" else {"consent": consent}
        self.engine.action(name, {**body, "plan_id": plan["plan_id"], **said})
        self._let_jobs_end()
        return self.engine.runner.report() or {}

    def use(self, who, provider=None):
        """The person switches to the account in AccountDeck."""
        row = self.account(who, provider)
        report = self.confirm("switch", id=row["id"])
        if self.live(row["provider"]) != row["identity"]:
            raise AssertionError(f"{self.name} did not switch to {row['label']}: {report.get('message')}")
        self.rig.check()

    def plant(self, key, record):
        """Puts a record into the vault behind AccountDeck's back, and the rig's: for what must never happen."""
        path = self.paths.data_dir / "vault" / (key + VAULT_SUFFIX)
        path.write_bytes(self.engine.vault.protect(json_bytes(record)))

    # ---- the live logins ----
    def live_login(self, provider="claude_cli"):
        """The login Claude Code (its keychain item, else its file) or Codex would start with now; None without one,
        also when what is stored has none in it: a move took it out (§6.4 B3), or Claude Code cleared it."""
        path = self.paths.codex_home / "auth.json" if provider == "codex" else self.paths.claude_cli_credentials
        stored = self.item() if provider == "claude_cli" else None
        if stored is None and path.exists():
            stored = read_json(path)
        return stored if _refresh_token(stored) else None

    def live(self, provider="claude_cli"):
        """The identity of the live login's account, as the provider knows it; None without a login."""
        found = self.rig.authority.found(self.live_login(provider) or "")
        return found[0][0].identity if found else None

    def store_login(self, provider, login, account=None):
        """Claude Code or Codex itself stores `login` as the live one: no step of AccountDeck's. Claude Code moves its
        login into the keychain with its own first write; `account` is its name in ~/.claude.json."""
        before = self.live_login(provider)
        if provider == "codex":
            (self.paths.codex_home / "auth.json").write_bytes(json_bytes(login))
        else:
            self.rig.keychains.put_item(self.keychain, credstore.SERVICE, USER, credstore.encode(login).encode("ascii"))
            self.paths.claude_cli_credentials.unlink(missing_ok=True)
        if account is not None:
            path = self.paths.claude_user_config
            path.write_bytes(json_bytes({**(read_json(path) if path.exists() else {}), "oauthAccount": account}))
        self.rig.stored(login, instead_of=before)

    # ---- sessions ----
    def session(self, kind="terminal", *, registry=True):
        """Starts a session (`Session.KINDS`). One on the terminals' login, or on Codex's, remembers the login it finds.
        Without `registry` it leaves no row in Claude Code's register."""
        session = Session(self, kind, registry=registry)
        self.sessions.append(session)
        self.rig.note(f"{self.name}: {session} started")
        return session


# ---- what runs on a Mac beside AccountDeck ----

class Session:
    """A running Claude Code or Codex: its process, its row in Claude Code's register, and `login`, the login it read
    when it started and goes on with until it looks again. AccountDeck can't see what is in there."""
    KINDS = {
        "terminal": "Claude Code in a terminal, from its own installer",
        "npm": "Claude Code in a terminal, from npm: a `node` process",
        "sdk": "a program on the Agent SDK: a `node` process",
        "vscode": "Claude Code in VS Code",
        "unknown": "a `claude` macOS will say nothing about",
        "desktop": "a Code tab of Claude Desktop, which is not on the terminals' login",
        "codex": "Codex in a terminal",
        "codex-daemon": "Codex's background service",
        "codex-server": "an app-server another program started",
        "codex-app": "the Codex app",
    }
    ENTRYPOINTS = {"terminal": "cli", "npm": "cli", "sdk": "sdk-ts", "vscode": "claude-vscode"}
    CODEX = {"codex": "codex_tui", "codex-daemon": "codex_daemon", "codex-server": "codex_app_server_child",
             "codex-app": "codex_desktop"}
    FINAL = ("refused", "on_hold", "ended", "used up")      # the provider's `invalid_grant`

    def __init__(self, mac, kind, *, registry):
        self.mac, self.kind, self.provider = mac, kind, "codex" if kind in self.CODEX else "claude_cli"
        self.process = self._start(mac.processes, mac.paths.home)
        self.account = None                 # what ~/.claude.json called the account
        self.login, self.copied = None, False       # `copied`: it came with a copied Mac
        if registry and kind in self.ENTRYPOINTS:
            mac.processes._write_session(self.process.pid, {
                "pid": self.process.pid, "cwd": str(mac.paths.home), "procStart": str(self.process.ctime),
                "version": FakeProcessController.CLAUDE_CODE_VERSION, "kind": "interactive", "name": "session",
                "entrypoint": self.ENTRYPOINTS[kind], "status": "busy", "updatedAt": int(time.time() * 1000)})
        self.look()

    def __str__(self):
        return f"a {self.kind} session (pid {self.process.pid})"

    def _start(self, table, home):
        if self.kind in self.CODEX:
            return table.add_codex(self.CODEX[self.kind])
        if self.kind == "terminal":
            return table.add_foreign_claude()
        if self.kind in ("npm", "sdk"):
            package = {"npm": "claude-code", "sdk": "claude-agent-sdk"}[self.kind]
            return table.add_row("node", path="/opt/homebrew/Cellar/node/24.4.1/bin/node",
                                 cmdline=f"node {home}/lib/node_modules/@anthropic-ai/{package}/cli.js")
        if self.kind == "vscode":
            extension = home / ".vscode/extensions/anthropic.claude-code"
            return table.add_row("claude", path=extension / "resources/native/claude")
        if self.kind == "unknown":
            return table.add_row("claude", family="?")
        if self.kind == "desktop":
            if not table.claude_desktop():
                table.add_claude_desktop()
            return table.add_code_session()
        raise ValueError(f"Unknown kind of session {self.kind!r}")

    # ---- what it does, whenever the test says so ----
    def look(self):
        """It reads the stored login again, as a session does when it finds that it changed."""
        if self.kind == "desktop":
            return
        self.login = copy.deepcopy(self.mac.live_login(self.provider))
        self.copied = self.mac.unseen or self.mac.original is not None and not self.mac._resting(
            self.mac.copies()).isdisjoint(line for line, _login in self.mac.rig.authority.found(self.login or ""))
        path = self.mac.paths.claude_user_config
        self.account = read_json(path).get("oauthAccount") if self.provider == "claude_cli" and path.exists() else None

    def renew(self):
        """It renews the login it remembers and saves the new one as Claude Code and Codex do, only over the login it
        renewed; Claude Code stamps its ends by the Mac's clock (`Mac.own_ends`). "saved"; "kept": something else is
        stored by now, so the new login is in its memory alone; "refused": it got none, and Claude Code clears a stored
        login that the provider refuses (`clear`); "busy": AccountDeck holds Claude Code's locks, so it goes on with
        what it has; "signed out": it has no login."""
        self._awake()
        if self.login is None:
            return "signed out"
        if self._locked():
            return "busy"
        before = self.login
        try:
            self.login = self.mac.own_ends(self.mac.rig.authority.renewed(self.mac.name, before, by=str(self)),
                                           fresh=("expiresAt",))           # a renewal answers no new sign-in end
        except NoLogin as error:
            if error.step in self.FINAL and self.provider == "claude_cli" and (
                    _refresh_token(self.mac.live_login()) == _refresh_token(before)):
                self.clear()
            return "refused"
        (line, login), = self.mac.rig.authority.found(self.login)
        if self.copied:
            line.untold = login - 1
        stored = self.mac.live_login(self.provider)
        saved = stored is not None and _refresh_token(stored) == _refresh_token(before)
        if saved:
            self.mac.store_login(self.provider, {**stored, **self.login})
        else:
            line.stray = login
        self.mac.rig.note(f"{self.mac.name}: {self} renewed its login"
                          + (" and saved it" if saved else ", and nobody else has the new one"))
        return "saved" if saved else "kept"

    def clear(self):
        """Claude Code takes the stored login for dead and clears it: both tokens go, the rest of its item and
        ~/.claude.json stay (docs/mac/PROVIDERS-MAC.md, "a blank stub"; CLIAccounts.mirror). `renew` does it to the
        login that was refused. Nobody knows whether a real session looks first whose login is stored by then: a test
        that calls this plays the one that doesn't."""
        self._awake()
        self.mac.store_login("claude_cli", {**(self.mac.item() or {}),
                                            "claudeAiOauth": {"accessToken": "", "refreshToken": ""}})
        self.mac.rig.note(f"{self.mac.name}: {self} cleared the stored login")

    def write_back(self, *, name=True):
        """It stores the login it remembers over whatever is there now. A real session writes the login alone
        (`name=False`), so ~/.claude.json goes on naming the account in use now; with `name` its own account's name
        goes there too. A rule about such a login has to hold both ways: try it with both."""
        self._awake()
        if self.login is None:
            raise AssertionError(f"{self} has no login to write back")
        self.mac.store_login(self.provider, copy.deepcopy(self.login), copy.deepcopy(self.account) if name else None)
        self.mac.rig.note(f"{self.mac.name}: {self} wrote its login back" + ("" if name else ", without its name"))

    def end(self, *, clean=True):
        """It exits. Unless `clean`, its row stays in Claude Code's register, as after a crash."""
        row = self.mac.paths.claude_sessions / f"{self.process.pid}.json"
        left = None if clean or not row.exists() else row.read_bytes()
        self.mac.processes.exit_process(self.process.pid)
        if left is not None:
            row.write_bytes(left)
        self.mac.sessions.remove(self)
        self.login = None
        self.mac.rig.note(f"{self.mac.name}: {self} ended")

    def _awake(self):
        if self.mac.asleep or self not in self.mac.sessions:
            raise AssertionError(f"{self} does not run now")

    def _locked(self):
        paths = self.mac.paths
        held = [_stamp(lock) for lock in (paths.claude_cli_refresh_lock, paths.claude_cli_legacy_lock)]
        return self.provider == "claude_cli" and any(one and time.time() - one[0] / 1e9 < 60 for one in held)


def _refresh_token(stored):
    """The refresh token in what Claude Code or Codex has stored; None when there is no login in it."""
    fields = (stored or {}).get("claudeAiOauth") or (stored or {}).get("tokens") or {}
    return fields.get("refreshToken") or fields.get("refresh_token") or None


# ---- the link, until P3's Moves and P4's LinkService are there ----

class NoMoves(Moves):
    """The moves of a Mac that neither gives nor takes: all that linking two Macs asks for."""

    def __init__(self, service):
        super().__init__(service)
        name, _private, public = crypto.new_otk()
        self._key = {"id": name, "pub": base64.b64encode(public).decode()}

    def receive_key(self):
        return self._key

    def _nothing(self, *_args, **_named):
        return []
    recover = finish_leaving = tick = on_moves = on_answers = on_holdings = on_accounts = on_recall = _nothing
    offered = answers = holdings = accounts_for = recalls = left = _nothing
    freeze_copy = copy_away = copy_gone = end_rows = set_epoch = keep_deliveries = _nothing     # what a join asks for


class RigLink(LinkService):
    """LinkService as far as pairing and the moves need one: the real keyring, pairing, note numbers and sealed notes,
    and what SPEC §4.3 and §6.11 say of a ctl. It has no thread: `turn` is one turn of `ad2-link`. In it a ctl goes
    out when something asked for one (`send_soon`), when a peer started anew, or when HEARTBEAT is over.

    The deck has what the moves and the merge read of it (§5.1): the accounts, each with its `link`, its `health` and
    its `credential`, and the Macs. It is not kept over a restart. A reading says when the access token of an account
    ends that a Linked Mac has, and nothing else.

    So a pass on RigLink is no pass on LinkService: test_link_scenarios plays the real one (`ScenarioTestCase`). What
    RigLink does or answers differently, as of `ced1dd5`, one line each:
    - `recover`: no `readopt_restored`, `restored` notice, `_brought_again`, J3 (`copy_gone`), `_still_a_copy`,
      `keys_missing`, NewerItem or SafetyViolation, and no deletion of the item a cut-short set-up left; it finishes
      leaving also on a copy whose Use Them Here isn't decided.
    - A locked keychain holds nothing up (no reading held, no action refused `busy`): `tick` only tries `recover` again.
    - `tick`: `Moves.tick` only: no `merge.step` on a Linked Mac (the rig confirms a plan itself), no `mac_quiet`,
      `link_down`, `version_gap` or `swapped` alert; whatever `Moves.tick` raises reaches the caller at once (the real
      one logs it and goes on, and raises only an AssertionError, after the other parts, in safe mode).
    - `turn`: no back-off and no connection state (`connecting`, `relay_lost`, `offline`): after three failures in a
      row it only answers False.
    - `dead`: no `recordless` row (P8-14), and on a frozen row the holder's holdings count, also when no give went to
      it (any member's when nobody holds it), not only the `speaker`'s (§0A A35 point 6, A38 point 3).
    - `reading`: the holder's newest reading whoever the holder is, not only the speaker's, and kept for every account
      a Mac names, not only for those the link rows say it holds (`_keep_readings`).
    - `there`: by `heard`, with neither the backlog rule after a gap (`present`) nor a carrier failing meanwhile.
    - `deck_is_current`: False on the Main Mac (the real one says True); a Linked Mac that asks it in vain watches until
      its next ctl goes, not for WATCH_HOLD.
    - `alert`: writes down what it was called with; nothing reaches the alert store or AlertEngine.tell.
    - `frozen_live`: adopts a login made by hand also on a copy and on a Mac on its own (the real one judges it by its
      fingerprint on a copy, `turned_up`, and leaves it alone on a Mac on its own).
    - `woke`: listens anew but keeps its carrier (the real one closes it and opens a new one).
    - A ctl: presence `idle_s` and `kind` None; a reading without usage, error or `last_outcome`; no `needs`, `review`,
      `requests` or `results`; a recordless row's holding isn't made `needs_signin` (`_holdings`).
    - The deck: its own, not `deck.build_deck`: health and credential from the holdings and readings above; no
      `returns_at`, `lend_block`, settings, needs, alerts, events or lend picks; `in_use` always the Main Mac; the Macs
      without kind, app, heard or holds; due when it changed (looked at every DECK_GAP) or is a HEARTBEAT old, with no
      DECK_GAP_HOT for a watching Mac and no AWAKE_FOR.
    - A note taken: no check that its slot is the item's, no `believable` (a number beyond reason is taken), no
      `_take_deck` (a deck from any member is kept; none is saved, and no shared setting is taken from it), no
      `numbered` name or rename line, no `_peer_info`, presence, watchers or `owed`, no `_version_of` checks; a removed
      Mac's name and versions are taken too, and `was_removed` runs after the accounts and recalls (in the real one
      first).
    - No remote actions (`requests`, `results`, `_lent`, `_removed`) and no state (`snapshot()["link"]`)."""

    def __init__(self, engine):
        super().__init__(engine)
        self.mac = Rig._open.mac_at(engine.paths.data_dir)
        self.keyring = self.mac.keyring()
        self.counter, self.hello = NoteCounter(self.keyring, self.store), os.urandom(16).hex()
        # Since this start: each peer's newest hello, who echoed mine, when a fresh ctl came from it, and when each of
        # mine went out. Times are `uptime`.
        self.hellos, self.greeted, self.heard, self.ctls = {}, set(), {}, {}
        self.listening, self.failing = self.uptime(), None          # since when without a gap (§5.4)
        self.unsent, self.sent, self.failed = True, 0.0, 0
        # On a Linked Mac the last deck accepted, its number, and that of the newest one sent here. On the Main Mac, of
        # each Linked Mac: the deck it was sent last (what it said, its number, when), and its newest fresh holdings.
        self.deck = self.deck_number = self.deck_seq = None
        self.decks, self.said, self.readings, self.looked = {}, {}, {}, 0.0
        self.first = {}                                 # the number of each peer's first fresh ctl (§4.3, step 7)
        self.unlinked = False                           # the last ctl of an Unlink has to say so (§6.8 U5)
        self.watching = False                           # the next one asks for an answer at once (§5.4)
        self.ready = self.copied = False
        self.alerts, self.dropped = [], []              # what `alert` was called with; why notes were dropped
        self.pairing, self.moves = Pairing(self), self.mac.rig.moves(self)
        engine.closers.append(self.stop)

    # ---- a start and an end ----
    def recover(self):
        try:
            standing = self.standing()
            if standing.keys == "copied":               # another Mac's data: nothing of the link runs here
                self.moves.freeze_copy(standing)
                self.ready = self.copied = True
                return True
            if standing.data == "restored":
                self.told = self.moves.restore(standing)       # as the service keeps it: Engine._finish_start reads it
            elif standing.data == "ahead":         # as the service: the item, then the barrier (§0A A27 point 2)
                self.raise_ledger()
            self.role = self.store.role()
            if standing.data != "none":
                leaving = self.store.meta("status") == "leaving"
                self.moves.finish_leaving() if leaving else self.moves.recover()
            if standing.keys == "ok" and self.store.role() != "standalone":
                doc = self.keyring.load()
                self.connect(self.open_carrier(doc.carrier, group=doc.group, member=doc.mac, token=doc.relay_token))
        except KeychainError:
            return False
        self.ready = True
        return True

    def standing(self):
        return self.keyring.check(self.store, *([self.epoch_of] if CHECK_ASKS_FOR_EPOCHS else []))

    def epoch_of(self, account):
        """The epoch kept beside an account's saved sign-in, or None (§3.3). `account`: its row or its id."""
        key, vault = account if isinstance(account, str) else account["id"], self.engine.vault
        for name, field in ((key, "link_epoch"), ("link-epoch-" + key, "epoch")):
            if vault.path(name).exists() and field in (record := vault.get(name)):
                return record[field]
        return None

    def stop(self):
        if self.carrier is not None:
            self.carrier.close()

    def tick(self, now, machine):
        """After a link's end too, while a login waits to go back into its app (§6.11, C5)."""
        if (self.ready or self.recover()) and (self.copied or self.store.role() != "standalone"
                                               or self.store.all_meta().get("resume")):
            self.moves.tick(now, machine)

    def woke(self):
        self.listening = self.uptime()

    def uptime(self):
        return self.mac.uptime()

    # ---- for pairing.py and moves.py ----
    def identity(self):
        doc = self.keyring.load()
        return doc and doc.identity

    def next_seq(self):
        return self.counter.next()

    def connect(self, carrier):
        old, self.carrier = self.carrier, carrier
        if old is not None and old is not carrier:
            old.close()
        # A copied Mac's database names the old link until a join is through, and nobody speaks in that one (§6.11).
        self.copied = self.copied and self.standing().keys == "copied"
        self.role, self.unsent = "standalone" if self.copied else self.store.role(), True

    def raise_ledger(self):
        if self.keyring.settled(self.store):
            self.store.bump_ledger()
        self.keyring.record(self.store)
        self.barrier()

    def barrier(self):
        """The disk has everything before a note tells of it (§6.1), and `link-sync` the database's `ledger`, as the
        service's barrier writes it once it passes that number (core.full_sync; §0A A27)."""
        core.full_sync(self.engine.paths.data_dir, self.store.ledger())

    def send_soon(self):
        self.unsent = True

    def fresh(self, mac):
        return mac in self.greeted

    def recent(self, mac):
        sent = self.ctls.get((mac, self.store.peer(mac)["seq_echo"])) if self.fresh(mac) else None
        limit = 600 if isinstance(self.carrier, FolderCarrier) else 60                  # §0A A11, point 14
        return sent is not None and self.uptime() - sent <= limit

    def there(self, mac):
        since = self.uptime() - protocol.OFFLINE_AFTER
        if self.heard.get(mac, since) > since:
            return True
        return False if self.listening <= since else None

    def deck_is_current(self):
        """A Linked Mac whose moves ask this in vain counts as watching (§5.4): the Main Mac answers its next ctl at
        once, so it is true a few rounds later (with a deck that got lost, after the next heartbeat)."""
        current = self.deck is not None and self.deck_number == self.deck_seq and self.recent(self.store.meta("main"))
        if not current and self.role == "linked":
            self.watching = self.unsent = True
        return current

    def dead(self, ref):
        """Main Mac: the Mac that has the account says itself that its own sign-in no longer works (§5.1)."""
        for row in self.engine.store.accounts():
            who = row["provider"], row["identity"]
            if protocol.account_ref(*who) == ref:
                if not is_frozen(row):
                    return row["credential_state"] == "reauth_required" or row["flags"].get("health") == "needs_signin"
                holder = (self.store.account(*who) or {}).get("holder")
                return any(one["health"] == "needs_signin" for mac, said in self.said.items() if holder in (None, mac)
                           and self.store.peer(mac)["removed"] is None for one in said
                           if (one["provider"], one["identity"]) == who)
        return False

    def reading(self, main_id):
        """Main Mac: the last reading of an account by the Mac that has it, or None (§4.5 `readings`)."""
        return self.readings.get(((self.store.account_by_main_id(main_id) or {}).get("holder"), main_id))

    def alert(self, window, *, account=None, **args):
        self.alerts.append((window, account, args))

    # ---- what the rest of the app asks ----
    def deliver(self, provider, record, *, discard):
        return self.moves.deliver(provider, record, discard=discard)

    def frozen_live(self, live):
        if not self.moves.ghost(live):
            self.moves.adopt("claude_cli", live)

    def pending(self):
        return any(move["state"] in ("freezing", "taking") for move in self.store.moves(open_only=True))

    def reachable(self, within=protocol.REACHABLE_WITHIN):
        main = self.store.peer(self.store.meta("main") or "")
        return main is not None and main["heard"] is not None and self.engine.clock() - main["heard"] <= within

    # ---- one turn of the link thread ----
    def turn(self, wait=0.0):
        """Sends what is due, takes what came. True when something came or went, or still has to go. After three
        failures in a row it only says False: the real one waits longer and longer then."""
        if self.carrier is None:
            return False
        try:
            sent = self._send()
            items = self.carrier.fetch(wait)
        except (CarrierError, KeychainError) as error:
            if isinstance(error, CarrierError):
                self.pairing.carrier_failed(error)
            self.failed += 1
            self.failing = self.uptime() if self.failing is None else self.failing
            return self.failed < 3
        if self.failing is not None and self.uptime() - self.failing >= protocol.OFFLINE_HOT:
            self.listening = self.uptime()
        self.failed, self.failing = 0, None
        for item in sorted(items, key=lambda item: item.slot == "deck"):            # a ctl goes first (§4.3)
            try:
                self._take(item)
            except (crypto.LinkCryptoError, protocol.ProtocolError) as error:
                self.dropped.append(getattr(error, "reason", error.code))
                if error.code == "payload":             # dropped without a word, and that is always the sender's fault
                    raise AssertionError(self.mac.rig._told(
                        f"{self.mac.name} got a {item.slot} that doesn't follow its shape ({error})", [])) from error
        self.pairing.tick(self.engine.clock())
        return bool(items) or sent or self.unsent and self.role != "standalone"

    def _send(self):
        now = self.engine.clock()
        if self.role == "standalone":
            return False
        if not self.keyring.settled(self.store):        # the keychain was locked, say: tried until it works, and
            self.raise_ledger()                         # nothing leaves this Mac before, nor before the barrier (§3.4,
            self.unsent = True                          # §0A A27): unsettled, it records and flushes, and bumps nothing
        if self.role == "main" and not self.unsent and now - self.looked >= protocol.DECK_GAP:
            self.looked = now                           # a deck that says something new goes out by itself (§5.1)
            self.unsent = any(self.decks.get(peer["mac"], ("",))[0] != json.dumps(self._deck(peer))
                              for peer in self.store.peers())
        if not self.unsent and now - self.sent < protocol.HEARTBEAT:
            return False
        self.unsent = False                             # first: what is asked for on the way goes out next time
        try:
            for peer in self.store.peers(removed=True):
                if "gone" not in peer["info"]:
                    mac, number = peer["mac"], self.next_seq()
                    deck = self._new_deck(peer) if self.role == "main" and peer["removed"] is None else None
                    self.ctls[mac, number] = self.uptime()
                    self._put(peer, "ctl", number, self._ctl(peer))
                    if deck is not None:
                        self._put(peer, "deck", self.decks[mac][1], deck)
        except BaseException:
            self.unsent = True
            self.decks.clear()
            raise
        self.sent, self.watching = now, False
        return True

    def _put(self, peer, slot, number, payload):
        identity, group = self.identity(), self.store.meta("group")
        key = crypto.direction_key(identity, peer["x25519"], group=group, sender=identity.mac, recipient=peer["mac"])
        mine = protocol.PV_MIN, protocol.PV_MAX
        base = protocol.base(mac=identity.mac, name=self.name(), app=__version__,
                             pv=protocol.common_version(mine, (peer["pv_min"], peer["pv_max"])) or protocol.PV_MAX)
        self.carrier.put(peer["mac"], slot, crypto.seal_note(
            identity, key, group=group, recipient=peer["mac"], slot=protocol.SLOT_NUMBERS[slot], seq=number,
            payload={**base, **payload}))

    def _ctl(self, peer):
        store, moves, mac = self.store, self.moves, peer["mac"]
        payload = {
            "pv_range": [protocol.PV_MIN, protocol.PV_MAX], "hello": self.hello, "hello_echo": self.hellos.get(mac),
            "floor": store.epoch_floor(), "echo": {slot: peer["seq_in"].get(slot, 0) for slot in ("ctl", "deck")},
            "otk": moves.receive_key(), "presence": {"watching": self.watching, "idle_s": None}, "kind": None,
            "moves": moves.offered(mac), "answers": moves.answers(mac), "holdings": []}
        if self.role == "main":
            payload.update(accounts=moves.accounts_for(mac), recall=moves.recalls(mac),
                           removed=peer["removed"] is not None, deck_seq=self.decks.get(mac, (None, 0))[1])
        else:
            payload.update(holdings=moves.holdings(), unlinked=self.unlinked, readings=[
                {"main_id": known["main_id"], "at": self.engine.clock(), "usage": None, "error": None,
                 "credential": self._credential(row)} for row in self.engine.store.accounts() if not is_frozen(row)
                and row["provider"] in protocol.LINK_PROVIDERS and (
                    known := store.account(row["provider"], row["identity"])) and known["main_id"]])
        return payload

    @staticmethod
    def _credential(row):
        return {"state": row["credential_state"], "expires_at": row["expires_at"]}

    def _deck(self, peer):
        """What the deck for that Mac says: its `accounts` and its `macs`."""
        store, me, accounts = self.store, self.store.meta("mac"), []
        moving = {(move["provider"], move["identity"]) for move in store.moves(open_only=True)
                  if move["kind"] != "retire"}
        for row in self.engine.store.accounts():
            who, gone = (row["provider"], row["identity"]), is_frozen(row)
            if row["provider"] not in protocol.LINK_PROVIDERS:
                continue
            link = store.account(*who) or {"holder": None if gone else me, "status": "signin" if gone else "held",
                                           "epoch": 0, "keep": False, "recall": None}
            holder, ref = link["holder"], protocol.account_ref(*who)
            said = next((one for one in self.said.get(holder, ()) if (one["provider"], one["identity"]) == who), {})
            reading = self.reading(row["id"]) or {"credential": {"state": row["credential_state"], "expires_at": None}}
            accounts.append({
                "id": row["id"], "provider": row["provider"], "label": row["label"],
                "health": said.get("health") or row["flags"].get("health", "ok"),
                "credential": reading["credential"] if gone else self._credential(row),
                "link": {"ref": ref, "holder": holder, "status": "moving" if who in moving else link["status"],
                         "epoch": link["epoch"], "keep": bool(link["keep"]), "recall": link["recall"],
                         "dead": self.dead(ref), "sure": None if who in moving else self._sure(holder, peer),
                         "returns_at": None, "lend_block": None}})
        mac = {"kind": None, "app": None, "heard": None, "holds": []}
        return accounts, [{**mac, "mac": me, "name": self.name(), "role": "main", "there": True}, *(
            {**mac, "mac": one["mac"], "name": one["name"], "role": "linked", "there": self.there(one["mac"])}
            for one in store.peers())]

    def _new_deck(self, peer):
        """The whole deck for that Mac when it says something new, or the last one is a HEARTBEAT old; else None."""
        (accounts, macs), now, me = self._deck(peer), self.engine.clock(), self.store.meta("mac")
        before, what = self.decks.get(peer["mac"]), json.dumps([accounts, macs])
        if before is not None and before[0] == what and now - before[2] < protocol.HEARTBEAT:
            return None
        self.decks[peer["mac"]] = what, self.next_seq(), now
        return {"rev": 1, "at": now, "main": {"mac": me, "name": self.name(), "kind": None}, "ready": True,
                "settings": {}, "accounts": accounts, "macs": macs, "in_use": me, "pending": None, "report": None,
                "providers": {app: {} for app in ("claude", "claude_cli", "codex", "antigravity")}, "recovery": {},
                "needs": {"count": 0, "items": []}, "alerts": [], "events": [], "banners": [], "recommender": {},
                "lend": {app: {"pick": None, "why": None} for app in protocol.LINK_PROVIDERS}}

    def _sure(self, holder, peer):
        """`link.sure` (§7.4): whether the Mac that has the account has answered since `peer` was added."""
        if holder in (None, self.store.meta("mac")):
            return True if holder else None
        if self.store.peer(holder)["seq_echo"] > peer["info"].get("since", 0):
            return True
        return False if self.there(holder) is False else None

    def _take(self, item):
        """A fetched note, by the steps of §4.3 and in their order. A LinkCryptoError or ProtocolError drops it."""
        header = crypto.read_header(item.note)
        if item.slot in ("join", "welcome"):
            self.pairing.receive(header, item.note)
            return
        store, identity, sender = self.store, self.identity(), header.sender
        peer = store.peer(sender)
        if identity is None or (header.group, header.recipient) != (store.meta("group"), identity.mac) or (
                peer is None or "gone" in peer["info"]):
            raise protocol.ProtocolError("not from a Mac of this link", code="sender")
        key = crypto.direction_key(identity, peer["x25519"], group=header.group, sender=sender, recipient=identity.mac)
        header, note = crypto.open_note(item.note, key=key, verify_key=peer["ed25519"])
        try:
            protocol.check(protocol.SLOT_NAMES[header.slot], note)
        except protocol.ProtocolError as error:
            if error.code == "version" and "pv_range" in note:
                store.update_peer(sender, pv_min=note["pv_range"][0], pv_max=note["pv_range"][1], app=note["app"])
            raise
        if header.slot == protocol.SLOT_NUMBERS["deck"]:
            if not store.accept_seq(sender, "deck", header.seq):
                raise protocol.ProtocolError("an old note", code="seq")
            if header.seq > self.first.get(sender, protocol.SEQ_MAX):
                self.deck, self.deck_number = note, header.seq
            return
        self.counter.jump(max(note["echo"].values()))
        if note.get("unlinked") and self.role == "main":    # the last word of that Mac, fresh or not (§6.8)
            with store.transaction():
                store.accept_seq(sender, "ctl", header.seq)
                if peer["removed"] is None:
                    store.update_peer(sender, info={**store.peer(sender)["info"], "goodbye": {
                        name: note[name] for name in ("answers", "holdings")}})
            self.moves.left(sender, note["holdings"], note["answers"])
            return
        fresh = note["hello_echo"] == self.hello
        with store.transaction():
            if not store.accept_seq(sender, "ctl", header.seq):
                raise protocol.ProtocolError("an old note", code="seq")
            store.update_peer(sender, name=note["name"], app=note["app"], pv_min=note["pv_range"][0],
                              pv_max=note["pv_range"][1], seq_echo=max(peer["seq_echo"], note["echo"]["ctl"]))
            if fresh:
                store.raise_epoch_floor(note["floor"])
                store.update_peer(sender, otk=note["otk"], heard=self.engine.clock())
        self.pairing.on_note(header, note)
        if self.hellos.get(sender) != note["hello"]:
            self.hellos[sender], self.unsent = note["hello"], True      # a peer that started anew is answered at once
            self.decks.pop(sender, None)                                # ... and gets a new deck
        if not fresh:
            return
        self.first.setdefault(sender, header.seq)
        self.deck_seq = note.get("deck_seq")
        self.greeted.add(sender)
        self.heard[sender] = self.uptime()
        self.unsent = self.unsent or note["presence"]["watching"]           # the sender waits for an answer (§5.4)
        if peer["removed"] is not None:
            self.moves.on_moves(sender, note["moves"])                  # only to be answered (§0A A10, point 2)
            return
        self.moves.on_answers(sender, note["answers"])
        self.moves.on_moves(sender, note["moves"])
        if self.role == "main":
            self.said[sender] = note["holdings"]
            self.readings.update({(sender, one["main_id"]): one for one in note.get("readings", [])})
            self.moves.on_holdings(sender, note["holdings"])
        else:
            self.moves.on_accounts(note.get("accounts", []))
            self.moves.on_recall(note.get("recall", []))
            if note.get("removed"):
                self.moves.was_removed()


# ---- the rig ----

class Rig:
    """The Macs, what joins them, and the check. One at a time: `close()` it (RigTestCase does).

    `seed` decides every fault of the hub, every id, and `rig.random`, the test's own choices: a run that fails is the
    same run again with the same seed. `reuse`: what a login used twice does (TokenAuthority). With "end" the check
    fails at every sign-in that dies of it and says where it died; `deaths` lists them all, also those of an account the
    test gave up before (`may_lose`), so that a scenario can tell what such a provider costs. `autoswitch`: whether
    AccountDeck switches terminals by itself, which would disturb most tests. `moves` and `service`: the classes that
    stand for link.moves.Moves and link.service.LinkService.

    `hub` keeps the notes of the "memory" and "relay" carriers; its faults are MemoryHub's: drop, duplicate, reorder,
    fail_next, and `partition` here. `notes` has every note that was sent, for `replay`."""
    LAST = 14               # how many of the last steps a failure shows
    _open = None            # the rig that is in use: what it patches is the whole process's

    def __init__(self, *, seed=0, reuse="refuse", autoswitch=False, moves=NoMoves, service=RigLink):
        if Rig._open is not None:
            raise AssertionError("close the other rig first")
        self.seed, self.random, self.autoswitch = seed, random.Random(seed), autoswitch
        self.moves, self.service = moves, service
        self.clock, self.lock = Clock(), threading.RLock()
        self.macs, self.steps, self.notes = [], [], []
        self.hub, self.carrier, self.shared, self.relay = MemoryHub(seed=seed), None, None, None
        self._cuts = {}                 # {the two Macs: the ids they were cut off from each other by}, for `partition`
        self.limits = []                # what `nothing_lost(left_alone=True)` let pass as a limit of 2.4, in its words
        self.authority = TokenAuthority(self.clock, reuse=reuse)
        self.authority.copies = lambda sign_in: [
            one for one in self.copies() if one.judged and one.sign_in is sign_in and sign_in not in self.excused]
        self.authority.point = lambda mac, label: self[mac].step(label)
        self.authority.wait = self.pass_time
        self.authority.excused = lambda mac, by: self[mac].unheard or any(
            session.copied for session in self[mac].sessions if str(session) == by)
        # A renewal inside a move waits longer than any other (SPEC §6.1).
        self.authority.hurried = lambda mac, sign_in, waited: waited < protocol.MOVE_TIMEOUT and any(
            move["state"] in ("freezing", "taking") and (move["provider"], move["identity"]) == sign_in.account
            for move in self[mac].tables().moves)
        self.authority.over = self._died
        self.keychains = Keychains(self)
        self._temp = tempfile.TemporaryDirectory(prefix="ad2-rig-")
        self.folder = Path(self._temp.name).resolve()
        self.deaths = []                        # [Death], with `reuse="end"`
        self._checked = self._mourned = 0       # the faults and deaths a test has already seen
        self._kept, self._may_go = {}, set()    # SignIn -> where AccountDeck had it at the last look; `may_lose`
        self._cut = {}                          # SignIn -> (the Mac, the login) of a renewal cut short there
        self._cut_asked = set()                 # those of them whose Mac has asked for a new sign-in since
        self._agreed = set()                    # the ids of the moves both Macs say were taken
        self.excused = set()                    # SignIns that two Macs had before they were linked, until that is over
        self._patches, self._luck = self._patched(), random.getstate()
        for patch in self._patches:
            patch.start()
        random.seed(f"luck {seed}")             # when AccountDeck reads an account is spread by it (scheduler.JITTER)
        Rig._open = self

    def close(self):
        """Ends every Mac. Fails when something went wrong that no check has shown yet."""
        if Rig._open is not self:
            return
        try:
            for mac in self.macs:
                mac.stop()
            if self.relay is not None:
                self.relay.stop()
        finally:
            for patch in reversed(self._patches):
                patch.stop()
            random.setstate(self._luck)
            Rig._open = None
            self._temp.cleanup()
        self._raise_faults()

    def mac(self, name, *, copy_of=None, start=True):
        """A new Mac, AccountDeck running on it unless `start` is False. With `copy_of`, a `Mac.copy()` of another one,
        it was set up from that: the same disk and keychain, other hardware."""
        mac = Mac(self, name)
        self.macs.append(mac)
        if copy_of is not None:
            mac.put_back(copy_of, "whole")
        if start:
            mac.start()
        return mac

    def __getitem__(self, name):
        return next(mac for mac in self.macs if mac.name == name)

    def mac_at(self, path):
        """The Mac a file belongs to, or None."""
        path = os.fspath(path)
        return next((mac for mac in self.macs if path.startswith(f"{mac.root}{os.sep}")), None)

    def note(self, what):
        """Adds a line to the steps a failure shows."""
        self.steps.append(what)

    def pass_time(self, seconds):
        """Time passes, and nothing happens meanwhile. A sleeping Mac was not awake for it."""
        self.clock.at += seconds
        for mac in self.macs:
            if not mac.asleep:
                mac.awake += seconds

    # ---- the link between the Macs ----
    def link(self, main, *others, carrier="memory", review=False):
        """Links the Macs as their owner does, by the real pairing: sets linking up on `main` the first time, then an
        invite, a join and the code for each of the others, until each Mac has heard the other one's first notes. Then
        the owner confirms the merge plan on each new Mac, as shown there once it has the Main Mac's first deck, and the
        notes that follow travel (§7.4 K1 to K3). Until then its ctl says `review`, and the Main Mac lends it nothing.

        `carrier`: "memory"; "folder", the folder `rig.shared`; "relay", a FakeRelay on this computer, over HTTP.
        `review`: True leaves each plan waiting for the owner, for tests of the review itself."""
        from accountdeck.link import merge                  # here, not at the top: only `link` confirms a plan
        pairing = main.link.pairing
        if main.link.store.role() == "standalone":
            self._open_link(carrier)
            pairing.setup({"kind": "folder", "path": str(self.shared)} if carrier == "folder" else
                          {"kind": "relay", "url": RELAY}, SETUP_TOKEN)
        for mac in others:
            mac.link.pairing.join(pairing.invite()["text"], folder=self.shared and str(self.shared))
            self.run()
            answer = pairing.confirm(mac.link.pairing.view(mac.clock())["join"]["code"])
            self.run()
            if not (answer["ok"] and main.link.fresh(mac.id) and mac.link.fresh(main.id)):
                raise AssertionError(self._told(f"{main.name} and {mac.name} did not link", []))
            if not review:
                if not isinstance(mac.link.deck, dict):
                    raise AssertionError(self._told(f"{mac.name} has no deck from {main.name} to show its plan", []))
                merge.confirm(mac.link, merge.rows(mac.link, mac.link.deck))
                self.run()

    def _open_link(self, carrier):
        if carrier not in CARRIERS:
            raise ValueError(f"carrier is one of {CARRIERS}")
        self.carrier = carrier
        if carrier == "folder":
            self.shared = self.folder / "shared"
            self.shared.mkdir()
        elif carrier == "relay":
            self.relay = FakeRelay(setup_token=SETUP_TOKEN, clock=self.clock)
            self.relay.hub = self.hub
            self._relay_url = self.relay.start()

    def open_carrier(self, mac, settings, *, group, member, token):
        """LinkService.open_carrier on that Mac. Each note it sends is a step, "note:<slot>", and is kept in `notes`."""
        if settings["kind"] == "folder":
            carrier = FolderCarrier(Path(settings["path"]), group, member)
        elif self.carrier == "relay":
            carrier = RelayCarrier(self._relay_url, group, member, token)
        else:
            carrier = MemoryCarrier(self.hub, group, member)
        put = carrier.put

        def put_and_tell(recipient, slot, note):
            mac.step(f"note:{slot}", done=False)
            put(recipient, slot, note)
            self.notes.append(SimpleNamespace(at=self.clock(), mac=mac.name, group=group, sender=member,
                                              recipient=recipient, slot=slot, data=bytes(note)))
            mac.step(f"note:{slot}")
        carrier.put = put_and_tell
        return carrier

    @property
    def main(self):
        """The Main Mac of the link."""
        return next(mac for mac in self.macs if mac.engine is not None and mac.link.role == "main")

    def partition(self, one, other, on=True):
        """No note gets from one of the two Macs to the other any more; `on=False` lets the latest ones through, also
        when one of them has left the link since the cut (its `id` is None then): the ids the cut was made by count."""
        pairs, two = {(one.id, other.id)}, frozenset((one, other))
        if on:
            self._cuts[two] = (one.id, other.id)
        elif two in self._cuts:
            pairs.add(self._cuts.pop(two))
        for ids in pairs:
            self.hub.partition(*ids, on)

    def replay(self, note):
        """A note of `notes` comes once more, as if it had just been sent."""
        if self.carrier == "folder":
            FolderCarrier(self.shared, note.group, note.sender).put(note.recipient, note.slot, note.data)
        else:
            self.hub.put(note.group, note.sender, note.recipient, note.slot, note.data, now=self.clock())

    def run(self, *, limit=200):
        """The Macs take turns, a second each round, until none of them has anything more to send or to read. Nothing
        else happens meanwhile: no tick. Fails when they never come to rest."""
        for _ in range(limit):
            if not any([mac.turn() for mac in self.macs]):
                return
            self.pass_time(1)
        raise AssertionError(self._told("the Macs never come to rest", []))

    def live(self, seconds, *, step=PACE):
        """Time passes as it does on real Macs: every PACE seconds a tick and a turn on each that is awake.

        For hours and days give a longer `step`. Its last minute goes at the same pace, as much of what AccountDeck does
        takes a few ticks and notes in a row. Before that nothing happens but that the Macs go on hearing from each
        other, else each would take the others for silent. Idle minutes don't count there: a tick adds PACE seconds to
        them at most (protocol.IDLE_STEP_MAX)."""
        until = self.clock() + seconds
        while self.clock() < until:
            left = min(step, until - self.clock())
            ticks = [PACE] * min(6, int(left // PACE)) if left > PACE else [left]
            quiet = left - sum(ticks)
            for part in (max(quiet - protocol.HEARTBEAT, 0.0), min(quiet, protocol.HEARTBEAT)) if quiet else ():
                self.pass_time(part)
                for mac in self.macs * 2:
                    mac.turn()
            for moment in ticks:
                self.pass_time(moment)
                for mac in self.macs:
                    mac.tick()
                    mac.turn()

    def lend(self, who, to):
        """The Main Mac lends the account to Mac `to`, as a Switch there asks for (Moves.lend, and its answer). The
        notes still have to travel: `run`."""
        main = self.main
        return main.link.moves.lend(to.id, {"provider": who.provider, "account": main.account(who)["id"]})

    def give_back(self, who, *, reason="manual"):
        """The Linked Mac that has the account gives it back (Moves.give_back, and its answer)."""
        holder, = self.where(who)["on"]
        return self[holder].link.moves.give_back(who.provider, who.identity, reason=reason)

    # ---- what is replaced while a rig is open ----
    def _patched(self):
        real_write, real_fcntl, rig = core.atomic_write, fcntl.fcntl, self

        def write(path, data):
            mac = rig.mac_at(path)
            return real_write(path, data) if mac is None else rig._write(mac, Path(path), data)

        def control(file, command, *value):
            """fcntl.fcntl, but for F_FULLFSYNC on a Mac's file: that flushes its disk, and nothing is waited for."""
            mac = command == fcntl.F_FULLFSYNC and rig.mac_at(
                os.fsdecode(real_fcntl(file, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0")))
            if not mac:
                return real_fcntl(file, command, *value)
            mac.flushed()
            return 0

        class Store(core.Store):
            """The real one. Its commits are steps, and none waits for the disk."""

            def __init__(self, root, **options):
                super().__init__(root, **options)
                mac = rig.mac_at(root)
                if mac is not None:
                    self.db = _Database(self.db, mac)
                    mac._stores.append(self)

            def _migrate(self):             # what __init__ does first with the open database
                self.db.execute("PRAGMA synchronous=OFF")
                super()._migrate()

        class Ring(Keyring):
            """The one that link/service.py makes, with this Mac's keychain and hardware."""

            def __init__(self, data_dir, **_options):
                super().__init__(data_dir, **rig.mac_at(data_dir).own_keys())

        class Link(self.service):
            """The service, with what is this Mac's own: its name, and a carrier of the rig's."""

            def __init__(self, engine):
                super().__init__(engine)
                self._name = rig.mac_at(engine.paths.data_dir).name

            def open_carrier(self, settings, *, group, member, token):
                return rig.open_carrier(rig.mac_at(self.engine.paths.data_dir), settings, group=group, member=member,
                                        token=token)

        threads, reconcile, ids = threading.excepthook, Engine._reconcile_restored, random.Random(f"ids {self.seed}")
        names = tempfile._RandomNameSequence()              # the folders of Codex helpers are named by it
        names._rng, names._rng_pid = random.Random(f"names {self.seed}"), os.getpid()

        def recover_first(engine):
            engine.link.recover()
            return reconcile(engine)
        writers = [module for name, module in list(sys.modules.items())         # each has its own name for it
                   if name.startswith("accountdeck.") and getattr(module, "atomic_write", None) is real_write]
        return [mock.patch.object(threading, "excepthook", lambda told: told.exc_type is Crash or threads(told)),
                mock.patch.object(os, "urandom", ids.randbytes),                # uuid4 asks it...
                mock.patch.object(random, "_urandom", ids.randbytes),           # ... and `secrets` this
                mock.patch.object(tempfile, "_name_sequence", names),
                mock.patch.object(fcntl, "fcntl", control),
                mock.patch.object(procs, "_popen", self.keychains.popen),
                mock.patch.object(procs, "_test_roots", list(procs._test_roots)),       # the Macs' homes go with them
                mock.patch.object(switch_codex, "RPC", _SignInPage),
                mock.patch.object(engine_module, "Store", Store),
                mock.patch.object(engine_module, "LinkService", Link),
                mock.patch.object(service_module, "Keyring", Ring, create=True),
                mock.patch.object(service_module, "Moves", self.moves, create=True),
                *([] if ENGINE_KNOWS_THE_LINK else [mock.patch.object(Engine, "_reconcile_restored", recover_first)]),
                *(mock.patch.object(module, "atomic_write", write) for module in writers)]

    def _write(self, mac, path, data):
        """core.atomic_write on a Mac: a step, and checked for an older login that replaces a newer one. The disk is not
        waited for."""
        name = path.relative_to(mac.root).as_posix()
        in_vault = path.parent == mac.paths.data_dir / "vault"
        label = "vault:" + path.name.removesuffix(VAULT_SUFFIX) if in_vault else "file:" + name
        if mac.fails(label):
            raise OSError(errno.ENOSPC, "No space left on device")
        mac.step(label, done=False)
        if path.exists() and (in_vault and not path.name.startswith(("transaction-", "quarantine-"))
                              or path.name in (".credentials.json", "auth.json")):
            before = path.read_bytes()
            before, after = (mac.opened(before) or b"", mac.opened(data) or b"") if in_vault else (before, data)
            self.authority.overwrite(f"{label} on {mac.name}", before, after)
        path.parent.mkdir(parents=True, exist_ok=True)
        new = path.with_name(f".write-{len(self.steps)}-{threading.get_ident()}")
        with open(os.open(new, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "wb") as stream:
            stream.write(data)
        os.replace(new, path)
        mac.flushed()
        mac.step(label)

    # ---- the check ----
    def copies(self):
        """[Copy]: every login on every Mac (`Mac.copies`)."""
        return [one for mac in self.macs for one in mac.copies()]

    def check(self):
        """Fails when
        - the authority found a fault, whoever caught its exception;
        - with `reuse="end"`, a used-up login was tried again: says which account died where (`deaths`);
        - a sign-in that works is usable on two Macs;
        - a Mac that gave a sign-in away can still use it, before the other Mac has it;
        - a Mac has an account in use with a login that is used up, while another Mac has the one that works (unless a
          session on a copied Mac used it up);
        - an account's saved record has another account's login;
        - a Mac takes a sign-in it gave for taken, and deletes its copy, though the other Mac never took it;
        - an account is lost: AccountDeck had a login of it that works, and has none any more (`_look_for_losses`).
        Names the account, the places and the last steps. But for a loss it passes over the sign-ins in `excused`."""
        self._raise_faults()
        everything, found = self.copies(), {}
        self._look_for_losses(everything)
        for one in everything:
            if one.judged and one.sign_in not in self.excused:
                found.setdefault(one.sign_in, []).append(one)
        for sign_in, copies in found.items():
            holders = {one.mac for one in copies if one.usable and one.works}
            if len(holders) > 1:
                self._fail(f"{sign_in} can be used on two Macs", copies)
            behind = {one.mac for one in copies if one.usable and one.kind == "record"
                      and one.login > sign_in.untold} - holders
            if holders and behind:
                self._fail(f"{behind.pop()} goes on with a used-up login of {sign_in}, which {holders.pop()} has now",
                           copies)
            for one in copies:
                if one.kind == "record" and one.row not in (None, sign_in.account):
                    self._fail(f"a login of {sign_in} is filed under another account", [one])
        for mac in self.macs:
            for sign_in, move in self._given(mac):
                if any(one.usable and one.works and one.mac == mac.name for one in found.get(sign_in, ())):
                    self._fail(f"{mac.name} gave {sign_in} away (its move is {move['state']}) and can still use it",
                               found[sign_in])
            self._look_for_a_false_took(mac, everything)

    def _look_for_a_false_took(self, giver, copies):
        """A giver deletes its copy on the word "took", which only the receiver can say (SPEC §6.2). Whether the account
        has another sign-in elsewhere, so that it isn't lost, doesn't matter. A Mac whose database was put back may have
        forgotten what it took."""
        rows = giver.tables()
        for move in () if rows.looked else rows.moves:
            if (move["side"], move["state"]) != ("giver", "took") or move["id"] in self._agreed:
                continue
            others = [mac for mac in self.macs if mac is not giver and mac.id == move["receiver"]]
            if others and not any(mac.forgetful or mac.unseen or any(
                    (one["id"], one["state"]) == (move["id"], "took") for one in mac.tables().moves) for mac in others):
                known = self.authority.by_fingerprint(move["fingerprint"])
                self._fail(f"{giver.name} takes {known[0] if known else 'a sign-in'} for taken, and {others[0].name} "
                           "never took it", [one for one in copies if known and one.sign_in is known[0]])
            self._agreed.add(move["id"])
        rows.looked = True

    def _look_for_losses(self, copies):
        """Fails when an account had a login that works at the last look and has none now: it asks for a new sign-in,
        which SPEC §6.13 allows in a few cases only. Those that no AccountDeck brought about excuse themselves: the
        provider ended the sign-in, its answer reached nobody, AccountDeck crashed on that answer or just before it
        (`Mac._cut_short`), a session keeps the new login to itself, the test put back a folder without it, or one
        from before the link's end, in which it `_was_on_its_way`. For the others, what an owner's click gives up
        (Forget This Move, Unlink Anyway...), the test says `may_lose` first.

        A renewal cut short excuses only this: the Mac it was cut short on still has that login in the account's record
        and asks for a new sign-in (`Copy.given_up`). Once that Mac no longer asks, the excuse is over for good."""
        before, self._kept = self._kept, self._places(copies)
        accounts = {sign_in.account for sign_in in self._kept}
        gave_up = {one.sign_in for one in copies if one.given_up}
        self._cut_asked |= gave_up
        for sign_in in [one for one in self._cut if one in self._cut_asked and one not in gave_up]:
            del self._cut[sign_in]
            self._cut_asked.discard(sign_in)
        for sign_in, places in before.items():
            if sign_in.account not in accounts and sign_in.works(sign_in.newest) and not (
                    sign_in in self._may_go or sign_in.stray == sign_in.newest or self._was_on_its_way(places)
                    or sign_in in gave_up):
                self._fail(f"{sign_in} is lost. It was still in: {'; '.join(map(str, places))}",
                           [one for one in copies if one.sign_in.account == sign_in.account])

    def _was_on_its_way(self, places):
        """A folder was put back after the end of its link, and records of a move in it are all there is of an account
        it has no row for. Another Mac may have kept that sign-in at the link's end, so nothing takes it up again, and
        the account is added anew (SPEC §6.13)."""
        return all(one.kind == "transit" and (mac := self[one.mac]).unlinked_since and one.sign_in.account not in {
            (row["provider"], row["identity"]) for row in mac.tables().accounts.values()} for one in places)

    @staticmethod
    def _places(copies):
        """{SignIn: [Copy]}: where AccountDeck has a login of it that works."""
        places = {}
        for one in copies:
            if one.kept:
                places.setdefault(one.sign_in, []).append(one)
        return places

    def may_lose(self, *sign_ins):
        """From now on these may get lost: the test does what SPEC §6.13 lists, or tries what it has to cost."""
        self._may_go.update(sign_ins)

    def take_stock(self):
        """What AccountDeck has now is what `check` asks for from here on: whatever went before was the test's doing."""
        self._kept = self._places(self.copies())

    def stored(self, login, *, instead_of=None):
        """A person or a program stored `login` on a Mac: now AccountDeck can lose it. What was there before and is
        nowhere else is not AccountDeck's loss."""
        places = self._places(self.copies())
        for sign_in, _number in self.authority.found(instead_of or ""):
            if sign_in not in places:
                self._kept.pop(sign_in, None)
        for sign_in, number in self.authority.found(login):
            if sign_in in places:
                self._kept[sign_in] = places[sign_in]
                if sign_in.stray == number:
                    sign_in.stray = None

    def _given(self, mac):
        """[(SignIn, move)]: the sign-ins this Mac gave away for good, by its own last word on each account. What it
        only put away may come back (§6.14), and `retired` stays the last word of that move."""
        last = {}
        for move in mac.tables().moves:
            if move["kind"] == "retire":
                continue
            known = last.get((move["provider"], move["identity"]))
            if known is None or move["epoch"] >= known["epoch"]:
                last[move["provider"], move["identity"]] = move
        for move in last.values():
            if move["side"] == "giver" and move["state"] in GIVEN and not (mac.restored or mac.unheard or mac.unseen):
                found = self.authority.by_fingerprint(move["fingerprint"])
                if found:
                    yield found[0], move

    def where(self, sign_in):
        """Where the logins of a sign-in that work are now: {"on": [the Macs that can use one], "under way": [places,
        when no Mac can], "put away": [places], "lost": there is none}."""
        working = [one for one in self.copies() if one.sign_in is sign_in and one.works]
        on = sorted({one.mac for one in working if one.usable})
        under_way = [str(one) for one in working if one.kind == "transit" and not on]
        put_away = [str(one) for one in working if one.kind in ("put away", "waiting")]
        return {"on": on, "under way": under_way, "put away": put_away, "lost": not (on or under_way or put_away)}

    def left_alone(self, sign_in):
        """[places]: the logins of a sign-in that work and lie put away on a Mac that has no link, as its disk says.
        In 2.4 nothing reads them there and nothing deletes them (SPEC §0A A40 point 3). A Mac on its way out of a link
        (`unlinking`, `leaving`) still has one, and so has a Main Mac whose Linked Macs have all gone."""
        unlinked = self._unlinked()
        return [str(one) for one in self.copies()
                if one.sign_in is sign_in and one.works and one.kind == "put away" and one.mac in unlinked]

    def _unlinked(self):
        """{the names of the Macs that have no link}, as their disks say: no role in the link's tables. A Mac whose
        database is missing or damaged is not one of them: its tables say nothing."""
        return {mac.name for mac in self.macs if (rows := mac.tables()).read and not rows.meta.get("role")}

    def nothing_lost(self, *but, left_alone=False):
        """For the end of a scenario. Fails when the owner of an account would have to sign in again, however it came to
        that: AccountDeck has no login of it that works; it has one, and no Mac can use it, as every copy is put away;
        or one of the Macs asks for a new sign-in all the same. `but`: SignIns of accounts that may end so.

        `left_alone=True`: an account whose logins that work all lie put away on Macs that have no link (`left_alone`)
        passes, as the limit of SPEC §0A A40 point 3: the owner signs in once. It is told in the steps and in `limits`.
        It still fails once that record is gone, and while a Mac it lies on is in a link."""
        copies, accounts = self.copies(), {}
        for line in self.authority.sign_ins:
            accounts.setdefault(line.account, []).append(line)
        kept, used = {}, set()
        for one in copies:
            if one.kept:
                kept[one.sign_in.account] = one.sign_in
                if one.kind not in ("put away", "waiting"):
                    used.add(one.sign_in.account)
        asking = {account: mac.name for mac in self.macs for account in mac.asks()}
        for account, lines in accounts.items():
            what = (f"no login of {lines[-1]} works any more" + (f": {lines[-1].ended}" if lines[-1].ended else "")
                    if account not in kept else
                    f"{kept[account]} works, and no Mac can use it" if account not in used else
                    f"{asking[account]} asks for a new sign-in of {lines[-1]}" if account in asking else None)
            if what and not any(line in but for line in lines):
                alone = left_alone and account in kept and account not in used and self._left_alone(copies, lines)
                if alone:
                    told = (f"{kept[account]} works, left alone: put away on a Mac that has no link, "
                            f"{'; '.join(alone)} (SPEC §0A A40 point 3)")
                    self.limits.append(told)
                    self.note(told)
                    continue
                self._fail(what, [one for one in copies if one.sign_in in lines])

    def _left_alone(self, copies, lines):
        """[places] of an account's logins that work (of its SignIns `lines`), when every one of them lies put away on a
        Mac that has no link (`left_alone`); else []."""
        working, unlinked = [one for one in copies if one.kept and one.sign_in in lines], self._unlinked()
        if working and all(one.kind == "put away" and one.mac in unlinked for one in working):
            return [str(one) for one in working]
        return []

    def _raise_faults(self):
        fresh = self.authority.faults[self._checked:]
        self._checked = len(self.authority.faults)
        if fresh:
            raise AssertionError(self._told(str(fresh[0]), [])) from fresh[0]
        dead = [one for one in self.deaths[self._mourned:] if one.sign_in not in self._may_go]
        self._mourned = len(self.deaths)
        if dead:
            self._fail(str(dead[0]), dead[0].places)

    def _died(self, use):
        line = use["sign_in"]
        death = Death(line, use["login"], use["by"], use["mac"], tuple(
            one for one in self.copies() if one.sign_in is line and one.login == line.newest))
        self.deaths.append(death)
        self.note(str(death))

    def _fail(self, what, copies):
        raise AssertionError(self._told(what, copies))

    def _told(self, what, copies):
        copies = sorted(copies, key=lambda one: not one.usable)
        lines = [f"{what} (seed {self.seed})", *(f"    {one}" for one in copies),
                 "  the last steps:", *(f"    {step}" for step in self.steps[-self.LAST:])]
        return re.sub(r"([0-9a-f]{6})[0-9a-f]{26}", r"\1…", "\n".join(lines))       # an id's first digits are enough


def crash_everywhere(make, act, then, *, on="Main", meanwhile=(False, True), power=False, between=None):
    """Plays one scene over and over, each time with a crash of Mac `on` at another moment of `act`: after a step, or
    before a step that finds the disk changed without one (a plain unlink). It crashes it at the first moment, and from
    there at one in 4 (`sweep_stride`; ACCOUNTDECK_RIG_EVERY=1: at every one) until the scene has no moment left; where
    that leaves three crashes or fewer (12 moments at most), at every moment of so short a scene. Each crash is played
    twice: the Mac starts again at once, and only after the others went on without it (`meanwhile`), as a new note of
    its own replaces one they have not read.

        make()            a Rig in which everything is set up
        act(rig)          what is cut short: a move, a tick, or the start of a Mac whose folder was put back
        then(rig, last)   what has to hold once AccountDeck has started again and the Macs have come to rest; `last` is
                          the last step before the crash
        between(mac)      what else happens to the Mac before it starts again: `Mac.damage_database`, after which
                          AccountDeck puts back a backup of its own, or a `put_back` of the database or the folder

    With `power` the power goes each time, and takes along what nothing had flushed to the disk (`Mac.crash`). The check
    runs all along. A failure says where the crash was, and how to have it crashed at every moment. Answers how many
    moments there were, played or not, once for each way they were played (after a step or before one, `meanwhile`)."""
    stride = sweep_stride(4)

    def crash_at(nth, done, others, said=""):
        """The scene with the crash at its `nth` moment. Answers None when it came there, else how many it had."""
        rig = make()
        try:
            mac = rig[on]
            where = {} if done else {"before": "*", "when": mac.changed_silently()}
            with mac.crash(nth=nth, must=False, power=power, **where) as crash:
                act(rig)
            if not crash.fired:
                return crash.seen
            last = mac.last
            try:
                if between is not None:
                    between(mac)
                if others:
                    rig.run()
                mac.start()
                rig.run()
                then(rig, last)
                rig.check()
            except Exception as error:
                error.add_note(f"{on} crashed {'after' if done else 'before'} the step {crash.fired!r} and started "
                               f"again {'when the others had gone on' if others else 'at once'}.{said}")
                raise
            return None
        finally:
            rig.close()

    moments = 0
    for done, others in itertools.product((True,) if power else (True, False), meanwhile):
        crashes = 0
        for nth in itertools.count(1, stride):
            said = (f" It was moment {nth}: the sweep crashed it at the first and at one in {stride} from there, and "
                    f"ACCOUNTDECK_RIG_EVERY=1 crashes it at every one.") if stride > 1 else ""
            seen = crash_at(nth, done, others, said)
            if seen is not None:
                break
            crashes += 1
        seen = max(seen, 1 + (crashes - 1) * stride if crashes else 0)
        if crashes <= 3:                # so short a scene costs little: every moment of it
            for nth in range(1, seen + 1):
                if (nth - 1) % stride and crash_at(nth, done, others) is not None:
                    break
        moments += seen
    return moments


class RigTestCase(unittest.TestCase):
    """`self.rig(…)` makes the test's rig. It is closed, and asked a last time for faults, when the test makes another
    one or ends. `service`: what its Macs have for LinkService unless a test names one, so that a subclass plays the
    same tests on another."""
    service = RigLink

    def rig(self, **options):
        self._close()
        self.addCleanup(self._close)
        return Rig(**{"service": self.service, **options})

    @staticmethod
    def _close():
        if Rig._open is not None:
            Rig._open.close()

    def caught(self, words, play, *args, **options):
        """`play(…)`, which makes a rig, has to fail with an AssertionError that says `words` (a pattern). What was
        caught is not told again."""
        with self.assertRaisesRegex(AssertionError, words) as caught:
            play(*args, **options)
        if Rig._open is not None:
            Rig._open.authority.faults.clear()
        return caught.exception
