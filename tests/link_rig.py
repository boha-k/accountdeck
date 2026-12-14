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

`rig.check()` walks every place of §6.12 on every Mac. It runs after every turn and every tick, costs well under a
millisecond a Mac, and fails with the account, the places and the last steps. What the real code catches and swallows is
kept (`TokenAuthority.faults`) and comes up there, and once more at `rig.close()`.

The moves and the service: `Rig(moves=…)` gives each Mac a Moves; `RigLink` stands in for LinkService until P4's is
there. The names both use are SPEC §11's "Agreed names".
"""
from __future__ import annotations

from tests.helpers import CLAUDE_USAGE, FAST            # first: it turns safe mode on

import base64
from contextlib import contextmanager
import copy
from dataclasses import dataclass
import fnmatch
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

from accountdeck import core, procs
from accountdeck import engine as engine_module
from accountdeck.config import Paths
from accountdeck.core import DB_FILE, UNFINISHED, VAULT_SUFFIX, DeckError, Vault, is_frozen, json_bytes, read_json
from accountdeck.engine import Engine
from accountdeck.platform import credstore
from accountdeck.platform.keychain import VAULT_SERVICE, VaultCipher, vault_account
from accountdeck.platform.procs_mac import MacProcessController
from accountdeck.procs import FakeProcessController
from accountdeck.providers.claude_cli import ClaudeCLI, profile as cli_profile
from accountdeck.providers.fake import AuthorityCodex, FakeAntigravity, FakeClaude, NoLogin, TokenAuthority

START = 1_800_000_000.0         # when every rig begins, so that a run repeats exactly
USER = "casey"                  # the login name Claude Code files its keychain item under
WAL = DB_FILE + "-wal"
GIVEN = ("sent", "took", "forgotten", "retired")    # a giver's move in one of these: its copy is gone for good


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
    provider still takes it (`works`)."""
    mac: str
    place: str
    kind: str               # "record", "transaction", "stash", "transit", "put away", "login", "sign-in", "memory"
    sign_in: object         # providers.fake.SignIn
    login: int              # its number: the newest one works
    usable: bool

    @property
    def works(self):
        return TokenAuthority.works(self.sign_in, self.login)

    def __str__(self):
        return f"{self.mac}: {self.place} (login {self.login}{'' if self.works else ', used up'})"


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
    """A made-up process table that shows what the live one would: a process that MacProcessController passes over is
    not in it. Today that is every `node`, so Claude Code from npm is missed until P3 teaches `_relevant` (§6.10)."""

    def snapshot(self):
        return [row for row in super().snapshot() if MacProcessController._relevant(self, row.name, row.path)]


@dataclass
class _Hook:
    """Something to do at a step (`Mac.at`)."""
    pattern: object
    done: bool
    nth: int
    when: object
    do: object
    seen: int = 0
    fired: str | None = None            # the step it was done at

    def due(self, label, done):
        if self.fired or done != self.done:
            return False
        if self.pattern is not None and not (self.pattern(label) if callable(self.pattern)
                                             else fnmatch.fnmatchcase(label, self.pattern)):
            return False
        if self.when is not None and not self.when():
            return False
        self.seen += 1
        return self.seen == self.nth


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
        self.sessions = []
        self.skew, self.awake, self.asleep = 0.0, 0.0, False
        self.engine = None
        self.steps, self.commits = 0, 0
        self.restored = False           # its data folder was put back, and AccountDeck has not started on it since
        self._dead = None               # (disk, keychain) at the crash, until `_bury`
        self._hooks, self._stores = [], []
        self._seen, self._rows, self._cipher = {}, (None, {}, []), None

    def __repr__(self):
        return f"Mac({self.name!r})"

    # ---- time ----
    def clock(self):
        return self.rig.clock() + self.skew

    def monotonic(self):
        """Seconds this Mac was awake."""
        return self.awake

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
            real_time=clock, real_monotonic=self.monotonic, status_sources={}, timings=FAST, start=False, inline=True)
        engine._doctor_due = float("inf")           # it looks at this computer's own folders
        engine.prefs.set_internal("cli_autoswitch", self.rig.autoswitch)
        self.engine, self.restored = engine, False
        self.rig.note(f"{self.name}: AccountDeck started")
        self.rig.check()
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

    def tick(self):
        """One engine tick, with everything in it. False when no AccountDeck runs here or the Mac sleeps."""
        if self.engine is None or self.asleep or self._dead:
            return False
        self.engine.tick()
        self.rig.check()
        return True

    def sleep(self):
        self.asleep = True
        self.rig.note(f"{self.name}: asleep")

    def wake(self):
        self.asleep = False
        self.rig.note(f"{self.name}: awake")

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
                self.steps += 1
                self.rig.note(f"{self.name}: {label}")
            due = [hook for hook in self._hooks if hook.due(label, done)]
        for hook in due:                # outside the lock: it may wait for another thread's steps
            hook.fired = label
            hook.do()

    def at(self, after=None, do=None, *, before=None, nth=1, when=None):
        """Calls `do()` at the `nth` step named `after` (a pattern: "vault:link-out-*"), or just `before` one; with
        `when`, only steps at which that is true count (`mac.at(do=…, when=lambda: mac.move_state() == "sent")`).
        Answers the hook: `fired` is the step it was done at; `rig.forget(hook)` takes it back."""
        if (after is not None) and (before is not None):
            raise ValueError("after one step or before one, not both")
        hook = _Hook(after if before is None else before, before is None, nth, when, do)
        self._hooks.append(hook)
        return hook

    @contextmanager
    def crash(self, after=None, *, before=None, nth=1, when=None, must=True):
        """AccountDeck on this Mac ends at that step (`at` says how to name one), in the middle of whatever runs in the
        `with` block. After the block it does not run, and the disk and the keychain are as they were at that step;
        `start()` starts it again. Sessions live on. Fails when the step never came, unless `must` is False."""
        hook = self.at(after, self._die, before=before, nth=nth, when=when)
        first = len(self.rig.steps)
        try:
            yield hook
        except BaseException:
            if not self._dead:
                raise                   # nothing to do with the crash
        finally:
            self._hooks.remove(hook)
            if self._dead:
                self._bury()
        if must and not hook.fired:
            raise AssertionError(f"{self.name} never came to that step. The steps were:\n  "
                                 + "\n  ".join(self.rig.steps[first:]))

    def kill(self):
        """AccountDeck ends now, between two steps."""
        with self.crash(when=lambda: False, must=False):
            self._die()

    def _die(self):
        self._dead = self._disk(), self.rig.keychains.of(self.keychain)
        self.rig.note(f"{self.name}: CRASH")
        raise Crash(f"AccountDeck on {self.name} crashes here")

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
        Until AccountDeck has started again `check` passes over the data folder: that start has to put it right."""
        if self.engine is not None:
            raise AssertionError("Quit AccountDeck first")
        data = str(self.paths.data_dir)
        if what == "whole":
            self._lay_down(saved.disk, saved.keychain)
        elif what == "data":
            self._lay_down({path: value for path, value in saved.disk.items() if path.startswith(data + os.sep)},
                           below=data)
        elif what == "database":
            for name in (DB_FILE, WAL, DB_FILE + "-shm"):
                path = os.path.join(data, name)
                Path(path).unlink(missing_ok=True)
                if path in saved.disk:
                    Path(path).write_bytes(saved.disk[path][0])
            self.commits += 1
        else:
            raise ValueError("data, database or whole")
        self.restored = True
        self.rig.note(f"{self.name}: put back from a copy ({what})")

    def damage_database(self):
        """The database becomes unreadable: the next start puts the newest of its own backups back
        (`engine.store.backup()` makes one)."""
        if self.engine is not None:
            raise AssertionError("Quit AccountDeck first")
        (self.paths.data_dir / WAL).unlink(missing_ok=True)
        (self.paths.data_dir / DB_FILE).write_bytes(b"SQLite format 3\0" + b"\xff" * 8192)
        self.restored = True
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
        """({row id: its row}, [every move, oldest first]) as the disk has them now, whatever AccountDeck is doing."""
        path = self.paths.data_dir / DB_FILE
        stamp = self.commits, _stamp(path), _stamp(path.with_name(WAL))
        if self._rows[0] != stamp:
            rows, moves = {}, []
            if stamp[1]:
                db = core._read_only(path, immutable=not (stamp[2] and stamp[2][1]))
                db.row_factory = sqlite3.Row
                try:
                    rows = {row["id"]: dict(row) for row in db.execute("SELECT * FROM accounts")}
                    moves = [dict(row) for row in db.execute("SELECT * FROM link_moves ORDER BY created, rowid")]
                except sqlite3.DatabaseError:
                    pass                    # damaged: no row says anything
                finally:
                    db.close()
            self._rows = stamp, rows, moves
        return self._rows[1:]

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
        changed."""
        stamp = _stamp(path)
        if stamp is None:
            return (), None
        known = self._seen.get(str(path))
        if known is None or known[0] != stamp:
            data, status = Path(path).read_bytes(), None
            if record:
                data = self.opened(data) or b""
                if b'"status"' in data:
                    status = json.loads(data).get("status")
            known = self._seen[str(path)] = stamp, tuple(self.rig.authority.found(data)), status
        return known[1:]

    def copies(self, *, judged=False):
        """[Copy]: every login on this Mac, wherever it is. With `judged` the data folder is left out while it is a
        copy just put back (`restored`)."""
        found = []

        def add(place, kind, usable, logins):
            found.extend(Copy(self.name, place, kind, line, login, usable) for line, login in logins)
        if not (judged and self.restored):
            self._in_the_vault(add)
            for pattern, place, kind in (("work/login-*/auth.json", "a Codex sign-in folder", "sign-in"),
                                         ("work/probe-*/auth.json", "a Codex helper's folder", "stash"),
                                         ("cli-enroll/*/.credentials.json", "a sign-in folder", "sign-in")):
                for path in self.paths.data_dir.glob(pattern):
                    add(place, kind, True, self._logins(path)[0])
        for (service, _account), value in self.rig.keychains.of(self.keychain).items():
            if service == credstore.SERVICE:
                add("Claude Code's keychain item", "login", True, self.rig.authority.found(value))
            elif service.startswith(credstore.SERVICE):
                add("a sign-in's own keychain item", "sign-in", True, self.rig.authority.found(value))
        add("Claude Code's .credentials.json", "login", True, self._logins(self.paths.claude_cli_credentials)[0])
        add("Codex's auth.json", "login", True, self._logins(self.paths.codex_home / "auth.json")[0])
        for session in self.sessions:
            if session.login is not None:
                add(f"the memory of {session}", "memory", True, self.rig.authority.found(session.login))
        return found

    def _in_the_vault(self, add):
        """The records. A saved one counts as usable unless its row is frozen: one without a row too, as a start can
        make an account of it. So does any record nobody told the rig about: better a question than a blind spot."""
        rows = self.tables()[0]
        for path in self.paths.data_dir.glob("vault/*" + VAULT_SUFFIX):
            logins, status = self._logins(path, record=True)
            if not logins:
                continue
            name = path.name.removesuffix(VAULT_SUFFIX)
            key, _, older = name.partition(".")
            if re.fullmatch(r"[0-9a-f]{32}", key):
                row = rows.get(key)
                whose = f"{row['label']}'s saved record" if row else "a saved record without an account"
                state = f", {row['owner']}" if row else ""
                add(f"{whose}{' (' + older + ')' if older else ''}{state}", "record", not is_frozen(row), logins)
            elif key.startswith("transaction-"):
                add(f"the record of a switch ({status})", "transaction", status in UNFINISHED, logins)
            elif key.startswith(("link-out-", "link-in-")):
                add(f"the record {key[:key.rindex('-') + 7]}", "transit", False, logins)
            elif key.startswith(("link-retired-", "quarantine-")):
                add(f"the record {key[:20]}", "put away", False, logins)
            else:
                add(f"the record {key[:20]}", "stash", True, logins)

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

    def sign_in(self, email, **how):
        """Add for Claude Code as a person does it: the window opens, they sign in, and they close it. The next ticks
        take the login. Answers its SignIn."""
        self.engine.cli.begin_enrollment()
        _name, folder, process = next(call for call in reversed(self.processes.calls) if call[0] == "launch_claude_cli")
        sign_in, (credentials, account) = self.rig.authority.sign_in("claude_cli", email, **how)
        self._put_item(credstore.service_name(folder), credentials)
        Path(folder, ".claude.json").write_bytes(json_bytes({"oauthAccount": account}))
        process["exited"] = True
        return sign_in

    def type_login(self, provider, email, **how):
        """A sign-in typed in a terminal (`/login`, `codex login`): it is the live login at once, and AccountDeck has
        not been asked. Answers its SignIn."""
        sign_in, login = self.rig.authority.sign_in(provider, email, **how)
        self.store_login(provider, *((login,) if provider == "codex" else login))
        self.rig.note(f"{self.name}: {email} signed in by hand")
        return sign_in

    def renew(self, who, provider=None):
        """AccountDeck renews the account's saved login now, as it renews the one a switch goes to."""
        row = self.account(who, provider)
        if row["provider"] == "codex":
            self.engine.accounts.renew_codex(row, self.engine.vault.get(row["id"]))
        else:
            self.engine.cli.refresh(row["id"], for_switch=True)
        self.rig.check()

    def use(self, who, provider=None):
        """The person switches to the account in AccountDeck."""
        row, engine = self.account(who, provider), self.engine
        plan = engine.action("switch-plan", {"id": row["id"]})["plan"]
        body = {"id": row["id"], "plan_id": plan["plan_id"]}
        engine.action("switch", {**body, "consent": "now"} if row["provider"] == "codex" else body)
        if not engine.runner.wait(30):
            raise AssertionError("the switch did not end")
        if self.live(row["provider"]) != row["identity"]:
            raise AssertionError(f"{self.name} did not switch to {row['label']}: "
                                 f"{(engine.runner.report() or {}).get('message')}")
        self.rig.check()

    def plant(self, key, record):
        """Puts a record into the vault behind AccountDeck's back, and the rig's: for what must never happen."""
        path = self.paths.data_dir / "vault" / (key + VAULT_SUFFIX)
        path.write_bytes(self.engine.vault.protect(json_bytes(record)))

    # ---- the live logins ----
    def live_login(self, provider="claude_cli"):
        """The login Claude Code (its keychain item, else its file) or Codex would start with now; None without one."""
        if provider == "codex":
            path = self.paths.codex_home / "auth.json"
        else:
            if (value := self.item()) is not None:
                return value
            path = self.paths.claude_cli_credentials
        return read_json(path) if path.exists() else None

    def live(self, provider="claude_cli"):
        """The identity of the live login's account, as the provider knows it; None without a login."""
        found = self.rig.authority.found(self.live_login(provider) or "")
        return found[0][0].identity if found else None

    def store_login(self, provider, login, account=None):
        """Claude Code or Codex itself stores `login` as the live one: no step of AccountDeck's. Claude Code moves its
        login into the keychain with its own first write; `account` is its name in ~/.claude.json."""
        if provider == "codex":
            (self.paths.codex_home / "auth.json").write_bytes(json_bytes(login))
            return
        self._put_item(credstore.SERVICE, login)
        self.paths.claude_cli_credentials.unlink(missing_ok=True)
        if account is not None:
            path = self.paths.claude_user_config
            path.write_bytes(json_bytes({**(read_json(path) if path.exists() else {}), "oauthAccount": account}))

    def _put_item(self, service, login):
        self.rig.keychains.put_item(self.keychain, service, USER, credstore.encode(login).encode("ascii"))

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

    def __init__(self, mac, kind, *, registry):
        self.mac, self.kind, self.provider = mac, kind, "codex" if kind in self.CODEX else "claude_cli"
        self.process = self._start(mac.processes, mac.paths.home)
        self.account = None                 # what ~/.claude.json called the account
        self.login = None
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
        path = self.mac.paths.claude_user_config
        self.account = read_json(path).get("oauthAccount") if self.provider == "claude_cli" and path.exists() else None

    def renew(self):
        """It renews the login it remembers and saves the new one as Claude Code and Codex do, only over the login it
        renewed. "saved"; "kept": something else is stored by now, so the new login is in its memory alone; "refused";
        "busy": AccountDeck holds Claude Code's locks, so it goes on with what it has."""
        self._awake()
        if self._locked():
            return "busy"
        before = self.login
        try:
            self.login = self.mac.rig.authority.renewed(self.mac.name, before, by=str(self))
        except NoLogin:
            return "refused"
        stored = self.mac.live_login(self.provider)
        saved = stored is not None and _refresh_token(stored) == _refresh_token(before)
        if saved:
            self.mac.store_login(self.provider, {**stored, **self.login})
        self.mac.rig.note(f"{self.mac.name}: {self} renewed its login"
                          + (" and saved it" if saved else ", and nobody else has the new one"))
        return "saved" if saved else "kept"

    def write_back(self):
        """It stores the login it remembers over whatever is there now, its account's name with it."""
        self._awake()
        self.mac.store_login(self.provider, copy.deepcopy(self.login), copy.deepcopy(self.account))
        self.mac.rig.note(f"{self.mac.name}: {self} wrote its login back")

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


def _refresh_token(login):
    return login["claudeAiOauth"]["refreshToken"] if "claudeAiOauth" in login else login["tokens"]["refresh_token"]


# ---- the rig ----

class Rig:
    """The Macs, what joins them, and the check. One at a time; `close()` it (RigTestCase does).

    `seed` decides every fault of the carrier (MemoryHub) and `rig.random`, the rig's own choices: a run that fails is
    the same run again with the same seed. `reuse`: what a login used twice does (TokenAuthority). `autoswitch`: whether
    AccountDeck switches terminals by itself, which would disturb most tests."""
    LAST = 14               # how many of the last steps a failure shows
    _open = None            # the rig that is in use: what it patches is the whole process's

    def __init__(self, *, seed=0, reuse="refuse", autoswitch=False):
        if Rig._open is not None:
            raise AssertionError("close the other rig first")
        self.seed, self.random, self.autoswitch = seed, random.Random(seed), autoswitch
        self.clock, self.lock = Clock(), threading.RLock()
        self.macs, self.steps = [], []
        self.authority = TokenAuthority(self.clock, reuse=reuse)
        self.authority.copies = lambda sign_in: [one for one in self.copies(judged=True) if one.sign_in is sign_in]
        self.authority.point = lambda mac, label: self[mac].step(label)
        self.keychains = Keychains(self)
        self._temp = tempfile.TemporaryDirectory(prefix="ad2-rig-")
        self.folder = Path(self._temp.name).resolve()
        self._checked = 0                       # the faults a test has already seen
        self._patches = self._patched()
        for patch in self._patches:
            patch.start()
        Rig._open = self

    def close(self):
        """Ends every Mac. Fails when something went wrong that no check has shown yet."""
        if Rig._open is not self:
            return
        try:
            for mac in self.macs:
                mac.stop()
        finally:
            for patch in reversed(self._patches):
                patch.stop()
            Rig._open = None
            self._temp.cleanup()
        self._raise_faults()

    def mac(self, name):
        """A new Mac, AccountDeck running on it."""
        mac = Mac(self, name)
        self.macs.append(mac)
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

    # ---- what is replaced while a rig is open ----
    def _patched(self):
        real_write, rig = core.atomic_write, self

        def write(path, data):
            mac = rig.mac_at(path)
            return real_write(path, data) if mac is None else rig._write(mac, Path(path), data)

        class Store(core.Store):
            """The real one. Its commits are steps, and none waits for the disk."""

            def __init__(self, root, **options):
                super().__init__(root, **options)
                mac = rig.mac_at(root)
                if mac is not None:
                    self.db.execute("PRAGMA synchronous=OFF")
                    self.db = _Database(self.db, mac)
                    mac._stores.append(self)

        threads = threading.excepthook
        writers = [module for name, module in list(sys.modules.items())         # each has its own name for it
                   if name.startswith("accountdeck.") and getattr(module, "atomic_write", None) is real_write]
        return [mock.patch.object(threading, "excepthook", lambda told: told.exc_type is Crash or threads(told)),
                mock.patch.object(procs, "_popen", self.keychains.popen),
                mock.patch.object(engine_module, "Store", Store),
                *(mock.patch.object(module, "atomic_write", write) for module in writers)]

    def _write(self, mac, path, data):
        """core.atomic_write on a Mac: a step, and checked for an older login that replaces a newer one. The disk is not
        waited for."""
        name = path.relative_to(mac.root).as_posix()
        in_vault = path.parent == mac.paths.data_dir / "vault"
        label = "vault:" + path.name.removesuffix(VAULT_SUFFIX) if in_vault else "file:" + name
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
        mac.step(label)

    # ---- the check ----
    def copies(self, *, judged=False):
        """[Copy]: every login on every Mac (`Mac.copies`)."""
        return [one for mac in self.macs for one in mac.copies(judged=judged)]

    def check(self):
        """Fails when
        - the authority found a fault, whoever caught its exception;
        - a sign-in that works is usable on two Macs;
        - a Mac that gave a sign-in away can still use it, before the other Mac has it.
        Names the account, the places and the last steps."""
        self._raise_faults()
        working = {}
        for one in self.copies(judged=True):
            if one.works:
                working.setdefault(one.sign_in, []).append(one)
        for sign_in, copies in working.items():
            usable = [one for one in copies if one.usable]
            if len({one.mac for one in usable}) > 1:
                self._fail(f"{sign_in} can be used on two Macs", copies)
        for mac in self.macs:
            for sign_in, move in self._given(mac):
                if any(one.usable and one.mac == mac.name for one in working.get(sign_in, ())):
                    self._fail(f"{mac.name} gave {sign_in} away (its move is {move['state']}) and can still use it",
                               working[sign_in])

    def _given(self, mac):
        """[(SignIn, move)]: the sign-ins this Mac gave away for good, by its own last word on each account."""
        last = {}
        for move in mac.tables()[1]:
            known = last.get((move["provider"], move["identity"]))
            if known is None or move["epoch"] >= known["epoch"]:
                last[move["provider"], move["identity"]] = move
        for move in last.values():
            if move["side"] == "giver" and move["state"] in GIVEN and not mac.restored:
                found = self.authority.by_fingerprint(move["fingerprint"])
                if found:
                    yield found[0], move

    def where(self, sign_in):
        """Where a sign-in is now: {"on": [the Macs that can use it], "under way": [places], "lost": no copy of it works
        any more}."""
        working = [one for one in self.copies() if one.sign_in is sign_in and one.works]
        usable = sorted({one.mac for one in working if one.usable})
        return {"on": usable, "under way": [str(one) for one in working if one.kind == "transit"] if not usable else [],
                "lost": not any(one.usable or one.kind == "transit" for one in working)}

    def _raise_faults(self):
        fresh = self.authority.faults[self._checked:]
        self._checked = len(self.authority.faults)
        if fresh:
            raise AssertionError(self._told(str(fresh[0]), [])) from fresh[0]

    def _fail(self, what, copies):
        raise AssertionError(self._told(what, copies))

    def _told(self, what, copies):
        copies = sorted(copies, key=lambda one: not one.usable)
        lines = [f"{what} (seed {self.seed})", *(f"    {one}" for one in copies),
                 "  the last steps:", *(f"    {step}" for step in self.steps[-self.LAST:])]
        return re.sub(r"([0-9a-f]{6})[0-9a-f]{26}", r"\1…", "\n".join(lines))       # an id's first digits are enough


class RigTestCase(unittest.TestCase):
    """`self.rig(…)` makes the test's rig. It is closed, and checked a last time, when the test ends."""

    def rig(self, **options):
        rig = Rig(**options)
        self.addCleanup(rig.close)
        return rig
