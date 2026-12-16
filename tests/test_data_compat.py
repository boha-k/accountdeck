"""Data saved by every released AccountDeck 2 must load in this build with nothing lost, and each released build
must still open a folder this build has used: an update never strands a saved account, and a rollback (install.sh
puts the previous app back when the new one fails its health check) finds the folder it left.

One data folder per release, made with that release's own code by tests/fixtures/make_baseline_data.py (see its
docstring for what each holds), under the fixed test vault key below. The old builds come from
ACCOUNTDECK_BASELINES: checkouts separated by ":", each naming its version in accountdeck/__init__.py
(tools/check.sh makes them from released tags with git archive where a checkout has them; 2.0.0 and 2.1.0
predate this repository's history).

What a build adds to a folder stands beside what the older ones know, and those two are the only changes the schema
check allows:
- Antigravity's data (2.2): a table of its own inside schema 2, `agy-` vault records and two settings. The old builds
  must open a folder holding every kind of it and see none of it: an Antigravity account among theirs stops all their
  usage reads, and an open `transaction-` record blocks all their switching.
- What linked Macs keep (2.4): the `link_` tables, `link-` vault records, a few keys in records and rows they know. A
  Mac that goes back to an older build is out of the link's sight for a while, so that build must go on using what is
  here, refuse what another Mac has, and leave the link's own data as it is (SPEC §3.5).
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
import uuid
import zipfile

from tests.helpers import SyntheticTestCase, codex_auth, new_uuid, terminal_login
from tests.test_frozen_identifiers import AGY_TABLE_SQL

from accountdeck import resets, updates
from accountdeck.core import AGY_ENROLLMENT, DeckError, Store, Vault, agy_key, agy_transaction_key, full_sync
from accountdeck.link import protocol
from accountdeck.link.store import LINK_SCHEMA, LINK_TABLES
from accountdeck.platform.keychain import VaultCipher
from accountdeck.providers.antigravity import saved_record

FIXTURES = Path(__file__).resolve().parent / "fixtures"
VAULT_KEY = hashlib.sha256(b"accountdeck-test-vault-key").digest()
LEGACY_SETTINGS = ("taskbar_widget", "taskbar_widget_gap", "claude_aumid", "v1_retired_at", "first_run_done")
OWNERS = {"v2", "on_pc", "moved", "v2-pending", "v1"}


@dataclass(frozen=True)
class Release:
    fixture: str
    rows: int                  # account rows
    saved: int                 # rows of this Mac's own (owner v2) with a saved sign-in
    threshold: int             # the cli_threshold setting it saved


RELEASES = {"2.0.0": Release("baseline-data.zip", rows=16, saved=11, threshold=90),
            "2.1.0": Release("baseline-data-2.1.0.zip", rows=23, saved=18, threshold=88),
            "2.2.0": Release("baseline-data-2.2.0.zip", rows=23, saved=18, threshold=88),
            "2.3.0": Release("baseline-data-2.3.0.zip", rows=23, saved=18, threshold=88)}
HERE, THERE = "a1" * 16, "b2" * 16                     # this Mac and the other one of its link


def version_key(text):
    return tuple(int(part) for part in text.split("."))


def baselines():
    """[(version, checkout)] of the old builds ACCOUNTDECK_BASELINES names."""
    found = []
    for folder in filter(None, os.environ.get("ACCOUNTDECK_BASELINES", "").split(":")):
        init = Path(folder) / "accountdeck" / "__init__.py"
        named = re.search(r'^__version__ = "([^"]+)"', init.read_text(encoding="utf-8"), re.M) if init.is_file() else None
        if not named:
            raise AssertionError(f"ACCOUNTDECK_BASELINES: {folder} is not an AccountDeck checkout naming its version")
        found.append((named.group(1), Path(folder)))
    return found


def record_digests(vault):
    """{file name: digest of what it decrypts to} for every vault file, older generations too, but the quarantined
    ones (those hold raw bytes); and every record's current copy must parse."""
    found = {path.name: hashlib.sha256(vault.protect(path.read_bytes(), True)).hexdigest()
             for path in sorted(vault.root.glob("*.dpapi")) if not path.name.startswith("quarantine-")}
    for key in {name.split(".")[0] for name in found}:
        vault.get(key)
    return found


def keyed_vault(data):
    cipher = VaultCipher(data)
    cipher._key = VAULT_KEY                                  # the fixture's key; no Keychain access
    return Vault(data / "vault", protect=cipher)


def write_antigravity(engine):
    """Every kind of data this build keeps for Antigravity, through its own storage: two accounts (one with a reading,
    one with an error), a saved sign-in with an older copy beside it, an unfinished switch and Add, both settings.
    Returns the accounts' ids."""
    store, vault = engine.store, engine.vault
    login = {"token": {"access_token": "synthetic-access", "token_type": "Bearer", "refresh_token": "synthetic-refresh",
                       "expiry": "2026-11-10T13:00:00Z"}, "auth_method": "consumer",
             "id_token_email": "ada@example.test", "user_tier": "g1-pro-tier", "tier_display_name": "Google AI Pro"}
    ada = store.agy_add("ada@example.test", plan="Google AI Pro", tier="g1-pro-tier", saved_at=1.0)
    for n in (1.0, 2.0):                                     # the second write keeps the first as an older copy
        vault.put(agy_key(ada), saved_record("ada@example.test", dict(login, writer_id=n), saved_at=n))
    store.agy_record_usage(ada, {"at": 3.0, "groups": [{"name": "Gemini", "description": None, "buckets": [
        {"id": "g5h", "name": "5-hour", "window": "5h", "remaining": 0.5, "amount": None, "resets_at": 9.0,
         "disabled": False}]}]}, at=3.0)
    bob = store.agy_add("bob@example.test", saved_at=4.0)
    vault.put(agy_key(bob), saved_record("bob@example.test", dict(login, id_token_email="bob@example.test"),
                                         saved_at=4.0))
    store.agy_record_error(bob, "Sign in again.", "reauth_required")
    vault.put(agy_transaction_key(), {"status": "prepared", "provider": "antigravity", "account": bob, "before": None})
    vault.put(AGY_ENROLLMENT, {"started": 5.0, "before": None})
    engine.update_settings({"agy_usage_on_open": False})
    engine.prefs.set_internal("agy_notice_seen", True)
    return {ada, bob}


def antigravity_data(data):
    """What this build finds of Antigravity in a data folder, read without acting on it (an engine would settle the
    unfinished switch and Add): its rows, every copy of its records, its settings."""
    store = Store(data)
    try:
        return (store.agy_accounts(), [store.setting(name) for name in ("agy_usage_on_open", "agy_notice_seen")],
                {name: found for name, found in record_digests(keyed_vault(data)).items() if name.startswith("agy-")})
    finally:
        store.close()


def write_link(case, engine):
    """Everything linked Macs keep in a data folder (SPEC §3.1 to §3.3): what a Main Mac, a Linked Mac and a copied one
    have of it, all at once. Each table, each record, and the accounts of `linked_account`. {account id: its state}."""
    vault, link, now = engine.vault, engine.link.store, time.time()
    link.set_meta(group="0e" * 16, role="linked", mac=HERE, name="MacBook Pro", main=THERE, status="active",
                  created=now, carrier={"kind": "relay", "url": "https://relay.example.test"},
                  deck={"heard": now, "payload": "e30="}, merge={"state": "done", "outcomes": {}},
                  left={"why": "removed", "main": "Mac Studio", "at": now},
                  copied={"mac": "Old Mac", "at": now, "hw": "cd" * 32, "cleaned": True, "live": {}, "decided": False},
                  resume={"codex": "ab" * 16}, codex_seen=[[4242, now - 60]])
    link.bump_ledger()
    link.raise_seq_block(1_000_000)
    link.raise_epoch_floor(3)
    link.add_peer(THERE, name="Mac Studio", role="main", x25519=b"x" * 32, ed25519=b"e" * 32, pv_min=1, pv_max=1,
                  app="2.4.0")
    link.update_peer(THERE, heard=now, otk={"id": "0f" * 8, "pub": "eA=="}, info={"idle_s": 1.0, "had": ["ab" * 8]})
    link.accept_seq(THERE, "ctl", 7)
    vault.put("link-otk-" + "0f" * 8, {"v": 1, "private": "eA==", "made": now})
    vault.put("cli-live", {"v": 2, "id": None, "fingerprint": None}, generation=False)
    full_sync(engine.paths.data_dir)
    return {linked_account(case, engine, provider, state, now): state for provider in protocol.LINK_PROVIDERS
            for state in ("lent", "borrowed", "given back", "put away", "copied")}


def linked_account(case, engine, provider, state, now):
    """An account of Claude Code or Codex as the link leaves it here, with its move, its link row and its records; its
    id. One that was given back is on its way here again, with the new sign-in already received (`link-in-`)."""
    store, vault, link = engine.store, engine.vault, engine.link.store
    identity, email = new_uuid(), f"{state.replace(' ', '.')}.{provider}@example.test"
    if provider == "codex":
        key = store.save_account("codex", identity, state, email, "plus")
        vault.put(key, codex_auth(identity, exp=now + 10 * 86400, email=email))
        link.update_account(key, flags={"codex_live": False, "codex_users": [[4711, now]]})
    else:
        key = case.save_terminal(engine, *terminal_login(identity, email, token=state))
    record, whose = vault.get(key), {"provider": provider, "identity": identity}

    def move(kind, giver, *states, **known):
        """Its id, after it went through `states`."""
        name, gives = uuid.uuid4().hex, giver == HERE
        link.add_move(name, kind=kind, **whose, giver=giver, receiver=THERE if gives else HERE, epoch=3,
                      side="giver" if gives else "receiver", state=states[0], **known)
        for after in states[1:]:
            link.set_move(name, after)
        return name

    def keep(prefix, name, **more):
        vault.put(prefix + name, {"v": 1, "move": name, **whose, "record": record, **more})

    if state == "lent":                                  # sent, and not answered yet
        name = move("lend", HERE, "freezing", "sent", main_id=key, fingerprint="ab" * 32, spent=["cd" * 32])
        keep("link-out-", name, kind="lend", receiver=THERE, epoch=3, rebuilt=False)
        link.set_account(**whose, main_id=key, holder=HERE, epoch=2, status="held")
    elif state == "borrowed":
        name = move("lend", THERE, "taking", "took", swap_for="ef" * 16)
        if provider == "codex":
            vault.put("link-epoch-" + key, {"v": 1, "epoch": 3})
        else:
            vault.put(key, {**record, "touched": False, "link_epoch": 3, "link_move": name})
        link.set_account(**whose, main_id="f6" * 16, holder=HERE, epoch=3, status="held", keep=True, idle_s=60.0)
        return key
    elif state == "given back":
        move("return", HERE, "freezing", "sent", "took")
        keep("link-in-", move("lend", THERE, "taking", otk="0f" * 8), kind="lend", giver=THERE, proof="renewed")
        link.set_account(**whose, main_id="f6" * 16, holder=THERE, epoch=3, status="held", recall=now)
    elif state == "put away":
        keep("link-retired-", move("retire", HERE, "freezing", "retired"), at=now, seen=None, copied=None)
        link.set_account(**whose, holder=THERE, epoch=3, status="retired")
    else:                                                # copied: its record stays, only the row is frozen
        link.update_account(key, owner="moved", flags={**store.account(key)["flags"], "copied": "Old Mac"})
        return key
    link.update_account(key, owner="moved")
    vault.remove(key)
    return key


def link_data(data, made):
    """What a folder has of the link, read without acting on it: the rows of its tables, its records and those of the
    accounts in `made`, and the whole row of each that is frozen."""
    db = sqlite3.connect(f"file:{data / 'accounts.sqlite3'}?mode=ro", uri=True)
    try:
        tables = {name: db.execute(f"SELECT * FROM {name} ORDER BY 1, 2").fetchall() for name in LINK_TABLES}
        frozen = db.execute("SELECT * FROM accounts WHERE owner='moved' ORDER BY id").fetchall()
    finally:
        db.close()
    return tables, frozen, {name: found for name, found in record_digests(keyed_vault(data)).items()
                            if name.startswith("link-") or name.split(".")[0] in made}


# Run by an old build, in its own checkout: what it reads of the folder, and whether its engine starts on it, lists
# its targets, ticks and makes a state its own contract accepts (in safe mode an invalid state raises AssertionError).
OLD_BUILD_READS = """
import hashlib, json, sys
from pathlib import Path
from accountdeck.config import Paths
from accountdeck.core import DeckError, Store, Vault
from accountdeck.engine import Engine
from accountdeck.platform.keychain import VaultCipher
from accountdeck.procs import FakeProcessController
from accountdeck.providers.claude_cli import ClaudeCLI
from accountdeck.providers.fake import FakeClaude, FakeCodex
paths = Paths.synthetic(Path(sys.argv[1]))
cipher = VaultCipher(paths.data_dir)
cipher._key = bytes.fromhex(sys.argv[2])
vault = Vault(paths.data_dir / "vault", protect=cipher)
store = Store(paths.data_dir)
files = sorted(p for p in vault.root.glob("*.dpapi") if not p.name.startswith("quarantine-"))
seen = {"rows": {r["id"]: [r["provider"], r["identity"], r["owner"], r["label"]] for r in store.accounts()},
        "records": {p.name: hashlib.sha256(vault.protect(p.read_bytes(), True)).hexdigest() for p in files},
        "threshold": store.setting("cli_threshold")}
for key in {p.name.split(".")[0] for p in files}:
    vault.get(key)
store.close()
engine = Engine(paths, providers={"claude": FakeClaude(paths), "codex": FakeCodex(paths), "claude_cli": ClaudeCLI(paths)},
                procs=FakeProcessController(paths), vault=vault, status_sources={}, start=False, inline=True)
try:
    seen["targets"] = sorted(target.id for target in engine.targets())
    engine.tick()
    seen["labels"] = {a["id"]: a["label"] for a in engine.snapshot()["accounts"]}
    seen["recovery"], seen["failing"] = list(engine.recovery), sorted(engine.health()["failing_phases"])
    seen["refused"] = {}
    for key, (_provider, _identity, owner, _label) in seen["rows"].items():
        if owner == "moved":
            try:
                engine.action("switch-plan", {"id": key})
            except DeckError as exc:
                seen["refused"][key] = exc.code
finally:
    engine.stop()
seen["saved_after"] = {p.name: hashlib.sha256(vault.protect(p.read_bytes(), True)).hexdigest()
                       for p in vault.root.glob("agy-*.dpapi")
                       if not p.name.startswith(("agy-transaction-", "agy-enrollment"))}
print(json.dumps(seen))
"""


class ReleaseData:
    """The tests for one release's data folder; a subclass names the release."""
    VERSION = None

    def setUp(self):
        super().setUp()
        self.release = RELEASES[self.VERSION]
        with zipfile.ZipFile(FIXTURES / self.release.fixture) as archive:
            archive.extractall(self.paths.data_dir)
        self.schema = self.read_schema()
        self.backups = len(list((self.paths.data_dir / "backups").glob("accounts-*.sqlite3.gz")))
        self.engine = self.make_engine(vault=keyed_vault(self.paths.data_dir))

    def read_schema(self):
        db = sqlite3.connect(self.paths.data_dir / "accounts.sqlite3")
        try:
            return (db.execute("PRAGMA user_version").fetchone()[0],
                    sorted(db.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall()))
        finally:
            db.close()

    def expected_schema(self):
        """The fixture's schema with Antigravity's table and Linked Macs' tables beside it, and nothing else."""
        version, objects = self.schema
        link = {(name, sql.replace("IF NOT EXISTS ", "", 1)) for name, sql in LINK_SCHEMA}      # as SQLite keeps it
        return version, sorted(set(objects) | {("antigravity_accounts", AGY_TABLE_SQL)} | link)

    def test_this_build_loads_every_account_secret_and_setting(self):
        engine, release = self.engine, self.release
        rows = engine.store.accounts()
        self.assertEqual(len(rows), release.rows)
        self.assertEqual({row["owner"] for row in rows}, OWNERS)
        records = {name.split(".")[0] for name in record_digests(engine.vault)}     # every record decrypts
        saved = {row["id"] for row in rows if row["owner"] == "v2" and not row["flags"].get("deferred_desktop")}
        self.assertEqual(len(saved), release.saved)
        self.assertTrue(saved <= records)
        state = engine.snapshot()                            # safe mode: an invalid state raises AssertionError
        self.assertTrue(saved <= {a["id"] for a in state["accounts"]})
        frozen = {row["id"] for row in rows if row["owner"] in ("on_pc", "moved")}
        self.assertEqual(len(frozen), 2)
        self.assertFalse(any(a["switchable"] for a in state["accounts"] if a["id"] in frozen))
        self.assertFalse(frozen & {target.id for target in engine.targets()})
        for key in frozen:
            with self.assertRaises(DeckError):
                engine.action("switch-plan", {"id": key})
        self.assertEqual(state["move_import"]["deferred"]["count"], 1)
        self.assertEqual(state["move_import"]["imports"][0]["code"], "ABCD-EFGH")
        settings = engine.settings()
        self.assertEqual((settings["cli_threshold"], settings["pinned_model"], settings["tray"]),
                         (release.threshold, "Fable", True))
        self.assertFalse(set(LEGACY_SETTINGS) & set(settings))
        self.assertEqual(engine.store.setting("claude_aumid"), "Claude_pzs8sxrjxfjjc!Claude")   # kept, not deleted
        # The tables added inside schema 2 the first time this build opens the folder, after one backup.
        added = [name for name in ("antigravity_accounts", *LINK_TABLES) if name not in dict(self.schema[1])]
        self.assertEqual(engine.store.migrated, {"added": added, "backup": "ok"})
        self.assertEqual(engine.store.care()["backups"], self.backups + 1)
        self.assertEqual(self.read_schema(), self.expected_schema())

    def test_the_old_builds_still_open_the_folder_afterwards(self):
        builds = baselines()
        if not builds:
            self.skipTest("no old build to check: ACCOUNTDECK_BASELINES names none (tools/check.sh makes them from "
                          "released tags)")
        engine = self.engine
        # What only this build writes is in the folder too: the update check's setting and its internal memory, and
        # every kind of Antigravity data.
        engine.update_settings({"cli_threshold": 92, "update_check": False})
        memory = {"checked_at": 1790000000.0, "tried_at": 1790000600.0, "failed": True, "latest": "9.9.9",
                  "notified": "9.9.9", "skipped": "9.9.9", "failures": 3, "wait_until": 1790003600.0,
                  "fallback_at": 1790000300.0}
        engine.prefs.set_internal(updates.MEMORY_KEY, memory)
        self.assertEqual((engine.store.setting("update_check"), engine.store.setting(updates.MEMORY_KEY)), (False, memory))
        key = next(row["id"] for row in engine.store.accounts() if row["provider"] == "codex" and row["owner"] == "v2")
        engine.accounts.rename(key, "Renamed here")
        # Limit resets: the setting, and what the service keeps of them (resets.MEMORY): a Claude block and an open
        # request key, as a use whose answer was lost leaves them.
        engine.update_settings({"claude_resets": False})
        resets_memory = {"accounts": {key: {
            "claude": {"checked": 1790000000.0, "tried": 1790000000.0, "failures": 0, "block": {
                "eligible": True, "reason": None, "at_limit": False, "exhausted": [], "cooldown_until": None, "next": None,
                "grants": [{"id": "grant_weekly", "kind": "weekly", "label": None, "left": 1, "total": 1, "starts": None,
                            "ends": 4070908800.0, "paused": False, "usable_now": True, "needs_limit": False,
                            "clears": ["seven_day"], "blocking": [], "unavailable": None}]}},
            "pending": {"key": "6f1c2d3e-4a5b-4c6d-8e7f-001122334455", "provider": "codex", "row": "c-0123456789ab",
                        "target": "RateLimitResetCredit_00", "made": 1790000000.0, "until": 1790086400.0, "before": 1,
                        "sent": True, "since": 1790000000.0}}}}
        engine.store.set_setting(resets.MEMORY, resets_memory)
        agy_ids = write_antigravity(engine)
        linked = write_link(self, engine)
        self.assertEqual(set(engine.link.store.all_meta()), set(protocol.META_KEYS))      # nothing of it is left out
        self.assertTrue(engine.store.backup())               # this build's daily backup lands beside the database
        here = {"rows": {r["id"]: [r["provider"], r["identity"], r["owner"], r["label"]] for r in engine.store.accounts()},
                "records": record_digests(engine.vault), "threshold": 92}
        engine.stop()
        self.assertEqual(self.read_schema(), self.expected_schema())
        agy, link = antigravity_data(self.paths.data_dir), link_data(self.paths.data_dir, linked)
        frozen = {key for key, (_, _, owner, _) in here["rows"].items() if owner == "moved"}
        checked = 0
        for version, checkout in builds:
            # A build is asked to open the data of its own release and earlier: a rollback only ever goes back to the
            # build that ran the folder before. (A 2.0.0 build does read every row and secret of 2.1.0 data and starts
            # on it, but its state contract refuses the "service" alerts 2.1 added: its live mode logs that once.)
            if version_key(version) < version_key(self.VERSION):
                continue
            with self.subTest(old_build=version):
                root = self.paths.temp_root.with_name("after-" + version)        # a copy of its own: its tick writes
                shutil.copytree(self.paths.temp_root, root)
                result = subprocess.run([sys.executable, "-E", "-s", "-B", "-c", OLD_BUILD_READS, str(root),
                                         VAULT_KEY.hex()],
                                        cwd=checkout, capture_output=True, text=True, timeout=120, check=False,
                                        env={**os.environ, "ACCOUNTDECK_SAFE_MODE": "1"})
                self.assertEqual(result.returncode, 0, result.stderr[-3000:])
                seen = json.loads(result.stdout.strip().splitlines()[-1])
                self.assertEqual(seen["rows"], here["rows"])
                self.assertEqual(seen["records"], here["records"])     # every secret, as this build left it
                self.assertEqual(seen["threshold"], 92)
                self.assertEqual(seen["labels"][key], "Renamed here")
                # Antigravity stays outside the other apps' state and scheduler, and the tick remains healthy.
                # Pre-2.2 builds leave all of its data alone; newer builds can settle its recovery journals.
                self.assertFalse(agy_ids & (set(seen["labels"]) | set(seen["targets"])))
                self.assertEqual(seen["failing"], [])
                data = root / self.paths.data_dir.relative_to(self.paths.temp_root)
                # An account that another Mac has is refused, a borrowed one is used as its own, nothing of the link is
                # taken for a switch to put right, and all of it is still there when this build comes back.
                self.assertEqual(seen["refused"], dict.fromkeys(frozen, "read_only"))
                self.assertEqual({key for key in linked if key in seen["targets"]},
                                 {key for key, kind in linked.items() if kind == "borrowed"})
                self.assertEqual(seen["recovery"], [])
                self.assertEqual(link_data(data, linked), link)
                after = antigravity_data(data)
                if version_key(version) < (2, 2, 0):
                    self.assertEqual(after, agy)
                else:
                    # 2.2 knows Antigravity and may settle its unfinished operations at startup.
                    # The saved accounts, settings and every generation of each login must remain.
                    self.assertEqual(after[:2], agy[:2])
                    saved = {name: value for name, value in agy[2].items()
                             if not name.startswith(("agy-transaction-", "agy-enrollment"))}
                    self.assertEqual(seen["saved_after"], saved)
                checked += 1
        if not checked:
            self.skipTest(f"no old build given opens {self.VERSION} data")


class Release200Data(ReleaseData, SyntheticTestCase):
    VERSION = "2.0.0"


class Release210Data(ReleaseData, SyntheticTestCase):
    VERSION = "2.1.0"

    def test_what_2_1_keeps_survives_the_load(self):
        """The records 2.1 added keep their meaning: an account on hold stays on hold, a Codex login whose refresh
        token may be spent is never handed to Codex, an interrupted renewal's stashed login becomes the saved one."""
        engine, vault = self.engine, self.engine.vault
        rows = {(row["provider"], row["label"]): row for row in engine.store.accounts()}
        self.assertEqual(sum(row["plan"] == "Ultra" for row in rows.values()), 5)
        held = rows["claude_cli", "Beta Ultra"]
        self.assertEqual((held["flags"]["health"], vault.get(held["id"])["health"]), ("on_hold", "on_hold"))
        self.assertEqual(next(a for a in engine.snapshot()["accounts"] if a["id"] == held["id"])["health"], "on_hold")
        spent = rows["codex", "Codex spare"]
        self.assertEqual(spent["credential_state"], "reauth_required")
        self.assertTrue(vault.get("codex-stash-" + spent["id"])["spent"])
        with self.assertRaises(DeckError) as refused:
            engine.accounts.codex_profile(spent)
        self.assertEqual(refused.exception.code, "reauth_required")
        renewed = rows["claude_cli", "Delta"]["id"]
        self.assertFalse(vault.path("cli-stash-" + renewed).exists())               # adopted as the engine started
        self.assertEqual(vault.get(renewed)["credentials"]["claudeAiOauth"]["refreshToken"], "demo-refresh-cli_delta-renewed")
        self.assertEqual(vault.get("cli-live")["id"], rows["claude_cli", "Alpha"]["id"])
        # Its daily backup is kept, beside the one this build takes before it first adds its table.
        self.assertEqual(engine.store.care()["backups"], self.backups + 1)
        self.assertEqual(engine.store.setting("claude_code_compat")["passed"], "2.1.300")
        self.assertIn("claude_cli", engine.store.setting("usage_shapes"))


class Release220Data(ReleaseData, SyntheticTestCase):
    VERSION = "2.2.0"

    def test_antigravity_signins_and_update_settings_survive(self):
        engine = self.engine
        expected = {"ada.fixture@example.test", "bob.fixture@example.test"}
        rows = [row for row in engine.store.agy_accounts() if row["email"] in expected]
        self.assertEqual({row["email"] for row in rows}, expected)
        for row in rows:
            record = engine.vault.get(agy_key(row["id"]))
            self.assertEqual(record["email"], row["email"])
            self.assertTrue(record["stores"]["cli"]["token"]["refresh_token"].startswith("demo-refresh-"))
        self.assertFalse(engine.store.setting("agy_usage_on_open"))
        self.assertTrue(engine.store.setting("agy_notice_seen"))
        self.assertFalse(engine.store.setting("update_check"))
        self.assertEqual(engine.store.setting(updates.MEMORY_KEY)["latest"], "2.2.0")


class Release230Data(ReleaseData, SyntheticTestCase):
    VERSION = "2.3.0"

    def test_automatic_resets_and_the_owners_choice_survive(self):
        engine = self.engine
        rows = {row["label"]: row["id"] for row in engine.store.accounts() if row["provider"] == "claude_cli"}
        self.assertTrue(engine.settings()["auto_reset"])
        last = engine.resets.auto()["last"]                  # what holds the next one back
        self.assertEqual((last["account"], last["limits"], last["open"]), (rows["Gamma Ultra"], ["seven_day"], False))
        grant, = engine.resets.entry(rows["Gamma Ultra"])["claude"]["block"]["grants"]
        self.assertEqual((grant["kind"], grant["left"]), ("weekly", 1))
        self.assertEqual(engine.store.setting("cli_history")["manual_for"], rows["Alpha"])
        self.assertEqual([(refill["account"], refill["window"]) for refill in engine.store.refills(0)
                          if refill["account"] in rows.values()], [(rows["Gamma Ultra"], "seven_day")])


if __name__ == "__main__":
    unittest.main()
