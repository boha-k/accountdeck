"""The names an installed AccountDeck 2 finds its data by. An update keeps every saved account only because these
never changed since the build that brought them: the database, the vault's records and their Keychain key, the
support folder, the owner lock, the port and the app's identity, Antigravity's own table, records and settings, and
what linked Macs keep. They are spelled out here on purpose, so that changing one takes a deliberate edit of this file
too.
"""
import hashlib
from pathlib import Path
import re
import sqlite3
import unittest
from unittest import mock

from tests.helpers import SyntheticTestCase, new_uuid, terminal_login     # safe mode before accountdeck loads

from accountdeck import accounts, config, core
from accountdeck.link import keyring, moves
from accountdeck.link.store import LINK_SCHEMA
from accountdeck.platform import hwid, keychain
from accountdeck.providers import antigravity

REPO = Path(__file__).resolve().parent.parent
# Antigravity's table as sqlite keeps it (sqlite_master.sql). tests/test_data_compat.py allows this table, and nothing
# else, beside the schema an older release left.
AGY_TABLE_SQL = ("CREATE TABLE antigravity_accounts(id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE,\n"
                 "  label TEXT NOT NULL, plan TEXT, tier TEXT, created REAL NOT NULL, updated REAL NOT NULL,\n"
                 "  sort_order INTEGER NOT NULL DEFAULT 0, saved_at REAL, usage TEXT, usage_at REAL, error TEXT, "
                 "error_code TEXT,\n  flags TEXT)")
# Linked Macs' tables, as sqlite keeps them but for the line breaks. A later build reads what 2.4 wrote into them, and
# 2.4 what a later build did after a rollback.
LINK_TABLES_SQL = {
    "link_meta": "CREATE TABLE link_meta(k TEXT PRIMARY KEY, v TEXT NOT NULL)",
    "link_peers": "CREATE TABLE link_peers(mac TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, "
                  "x25519 BLOB NOT NULL, ed25519 BLOB NOT NULL, pv_min INTEGER NOT NULL, pv_max INTEGER NOT NULL, "
                  "app TEXT, added REAL NOT NULL, removed REAL, seq_in TEXT NOT NULL DEFAULT '{}', "
                  "seq_echo INTEGER NOT NULL DEFAULT 0, heard REAL, otk TEXT, info TEXT NOT NULL DEFAULT '{}')",
    "link_accounts": "CREATE TABLE link_accounts(provider TEXT NOT NULL, identity TEXT NOT NULL, main_id TEXT, "
                     "holder TEXT, epoch INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, "
                     "keep INTEGER NOT NULL DEFAULT 0, recall REAL, idle_s REAL NOT NULL DEFAULT 0, back TEXT, "
                     "resume INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL, PRIMARY KEY(provider, identity))",
    "link_moves": "CREATE TABLE link_moves(id TEXT PRIMARY KEY, kind TEXT NOT NULL, provider TEXT NOT NULL, "
                  "identity TEXT NOT NULL, main_id TEXT, giver TEXT NOT NULL, receiver TEXT NOT NULL, "
                  "epoch INTEGER NOT NULL, side TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, fingerprint TEXT, "
                  "spent TEXT, otk TEXT, swap_for TEXT, created REAL NOT NULL, updated REAL NOT NULL, closed REAL)",
}
STRANDS = ("{what} is frozen at {expected!r} but is now {actual!r}. Every existing install finds its saved accounts, "
           "their Keychain key or its running service by this value: changing it strands every existing user's saved "
           "accounts or breaks their update. It needs a migration, a compatibility fixture (tests/test_data_compat.py) "
           "and the maintainer's yes.")


class Frozen:
    def frozen(self, actual, expected, what):
        self.assertEqual(actual, expected, STRANDS.format(what=what, expected=expected, actual=actual))


class FrozenIdentifierTests(Frozen, unittest.TestCase):
    def shell_values(self, path, name):
        """Every value `name` is assigned in a shell script (indented assignments too)."""
        text = (REPO / path).read_text(encoding="utf-8")
        return sorted({found.group(2) for found in re.finditer(
            rf'^\s*{name}=("?)([^"\n#]*?)\1\s*(?:#.*)?$', text, re.M)}) or [None]

    def python_value(self, path, name):
        found = re.search(rf'^{name} = "([^"]*)"', (REPO / path).read_text(encoding="utf-8"), re.M)
        return found.group(1) if found else None

    def test_the_data_formats(self):
        self.frozen(core.SCHEMA_VERSION, 2, "The database schema version (core.SCHEMA_VERSION)")
        self.frozen(core.DB_FILE, "accounts.sqlite3", "The database file name (core.DB_FILE)")
        self.frozen(core.VAULT_SUFFIX, ".dpapi", "The vault record extension (core.VAULT_SUFFIX)")
        self.frozen(keychain.VAULT_MAGIC, b"ADK1", "The vault record header (keychain.VAULT_MAGIC)")
        self.frozen(keychain.VAULT_SERVICE, "AccountDeck2 vault", "The vault key's Keychain service (keychain.VAULT_SERVICE)")
        self.frozen(keychain.vault_account(Path("/Users/someone/Library/Application Support/AccountDeck2")),
                    "7563086ba0b92934", "The vault key's Keychain account for a data folder (keychain.vault_account)")

    def test_antigravity_data(self):
        """Antigravity's accounts are kept apart from the other apps' (an older build stops reading every account when
        it meets an app it does not know), under names of their own, frozen from the release that ships them."""
        db = sqlite3.connect(":memory:")
        db.execute(core._AGY_TABLE)
        self.frozen(db.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall(),
                    [("antigravity_accounts", AGY_TABLE_SQL)], "Antigravity's table and its columns (core._AGY_TABLE)")
        db.close()
        self.frozen(core.AGY_TABLE, "antigravity_accounts", "Antigravity's table name (core.AGY_TABLE)")
        self.frozen(core.agy_key("0123456789abcdef" * 2), "agy-0123456789abcdef0123456789abcdef",
                    "A saved Antigravity sign-in's vault record (core.agy_key)")
        self.frozen(re.sub(r"[0-9a-f]{32}\Z", "<32 hex>", core.agy_transaction_key()), "agy-transaction-<32 hex>",
                    "An unfinished Antigravity switch's vault record (core.agy_transaction_key)")
        self.frozen(core.AGY_ENROLLMENT, "agy-enrollment",
                    "An unfinished Antigravity Add's vault record (core.AGY_ENROLLMENT)")
        self.frozen(antigravity.PROVIDER, "antigravity",
                    "Antigravity's app id in stored records (providers.antigravity.PROVIDER)")
        login = {"token": {"refresh_token": "synthetic-refresh"}, "auth_method": "consumer",
                 "id_token_email": "Ada@Example.test"}
        self.frozen(antigravity.saved_record("Ada@Example.test", login, saved_at=1.0),
                    {"v": 1, "email": "ada@example.test", "saved_at": 1.0, "stores": {"cli": login}},
                    "A saved Antigravity sign-in's record and its version (providers.antigravity.saved_record)")
        self.frozen({name: getattr(config.SETTINGS_SCHEMA.get(name), "kind", None)
                     for name in ("agy_usage_on_open", "agy_notice_seen")},
                    {"agy_usage_on_open": "bool", "agy_notice_seen": "bool"},
                    "Antigravity's settings (config.SETTINGS_SCHEMA)")

    def test_where_an_install_keeps_them(self):
        with mock.patch.dict("os.environ", {"ACCOUNTDECK2_DATA": ""}):
            data = config._mac_paths(Path("/Users/someone"), applications=()).data_dir
        self.frozen(data, Path("/Users/someone/Library/Application Support/AccountDeck2"),
                    "The data folder (config._mac_paths)")
        self.frozen(config.OWNER_LOCK_NAME, "AccountDeck2-Owner.lock", "The owner lock's name (config.OWNER_LOCK_NAME)")
        self.frozen(config.DEFAULT_PORT, 53157, "The service's port (config.DEFAULT_PORT)")
        support = "$base/Library/Application Support/AccountDeck2"
        self.frozen(self.shell_values("install.sh", "SUPPORT"), [support], "install.sh's support folder (SUPPORT)")
        for script, names in (("install.sh", ("BUNDLE_ID", "LABEL", "APP_NAME", "EXECUTABLE")),
                              ("uninstall.sh", ("BUNDLE_ID", "LABEL", "APP_NAME"))):
            for name in names:
                expected = {"APP_NAME": "AccountDeck 2", "EXECUTABLE": "AccountDeck2"}.get(name, "local.accountdeck2")
                self.frozen(self.shell_values(script, name), [expected], f"{script}'s {name}")
        for name in ("BUNDLE_ID", "LABEL"):
            self.frozen(self.python_value("accountdeck/platform/autostart_mac.py", name), "local.accountdeck2",
                        f"autostart_mac.py's {name}")


class LinkedMacsIdentifierTests(Frozen, SyntheticTestCase):
    """What a Mac keeps about its link with other Macs, frozen from 2.4.0 on. Most of it tells which Mac has the one
    working copy of a sign-in: a build that no longer found it would use a sign-in that another Mac has."""

    def test_the_tables(self):
        db = sqlite3.connect(":memory:")
        for _, sql in LINK_SCHEMA:
            db.execute(sql)
        tables = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall())
        db.close()
        self.frozen({name: " ".join(sql.split()) for name, sql in tables.items()}, LINK_TABLES_SQL,
                    "Linked Macs' tables and their columns (link/store.py)")

    def test_the_keychain_items(self):
        self.frozen((keyring.SERVICE, keyring.LEDGER_SERVICE), ("AccountDeck2 link", "AccountDeck2 link ledger"),
                    "The Keychain services of a link's keys and of its ledger (link/keyring.py)")

    def test_which_mac_wrote_them(self):
        """How `hw` is made. A build that worked it out in another way would take every Mac for a copy of itself."""
        def hardware(uuid, _timeout):
            uuid.raw = bytes(range(16))
            return 0
        with mock.patch.object(hwid, "safe_mode", return_value=False), \
                mock.patch.object(hwid, "_gethostuuid", return_value=hardware):
            made = hwid.hardware_hash()
        self.frozen(made, hashlib.sha256(b"AD2 link hw v1" + bytes(range(16))).hexdigest(),
                    "The hash of a Mac's hardware id in both Keychain items (platform/hwid.py)")

    def test_the_vault_records(self):
        self.frozen((moves.OUT, moves.IN, moves.RETIRED, moves.OTK, moves.EPOCH),
                    ("link-out-", "link-in-", "link-retired-", "link-otk-", "link-epoch-"),
                    "Linked Macs' vault records (link/moves.py)")

    def test_what_stands_beside_a_signin(self):
        """Read from records as 2.4.0 writes them: the epoch of the holding a sign-in belongs to, whose transaction it
        is, and the mark of an account that came with a copied Mac."""
        engine = self.make_engine()
        link = moves.Moves(engine.link)
        claude = self.save_terminal(engine, *terminal_login(new_uuid(), "ada@example.test"))
        engine.vault.put(claude, {**engine.vault.get(claude), "link_epoch": 7, "link_move": "ab" * 16})
        codex = engine.store.save_account("codex", "acct-1", "Codex", "ada@example.test")
        engine.vault.put("link-epoch-" + codex, {"v": 1, "epoch": 8})
        self.frozen([link.epoch_of(engine.store.account(key)) for key in (claude, codex)], [7, 8],
                    "The epoch beside a sign-in: `link_epoch` in a Claude Code record, the record `link-epoch-<id>` for Codex")
        engine.vault.put("transaction-" + "cd" * 16, {"status": "prepared", "link_move": "ab" * 16})
        self.frozen([name for name, _ in link._clearing("ab" * 16)], ["transaction-" + "cd" * 16],
                    "The key `link_move` of a transaction that belongs to a move")
        engine.vault.remove("transaction-" + "cd" * 16)
        for name in ("MacBook Pro", True):
            engine.store.update(claude, owner="moved", flags={"copied": name})
            self.frozen(keyring.came_along(engine.store.account(claude)), True, "The mark `copied` in accounts.flags")

    def test_the_marks_in_an_account_s_flags(self):
        """Read from rows as 2.4.0 writes them into `accounts.flags`: `brought`, on an account another Mac brought to
        the Main Mac, which waits for the owner while its `accepted` is empty (link/moves.py and link/restore.py write
        it); `shows`, on the Main Mac's frozen row that only shows what a Linked Mac holds as its own (link/moves.py);
        `refused`, when a look at the Codex sign-in in this Mac's own auth.json was refused although its token had more
        than an hour left (accounts.py writes it, link/moves.py reads it)."""
        engine = self.make_engine()
        mac, other = "ab" * 16, "cd" * 16
        claude = self.save_terminal(engine, *terminal_login(new_uuid(), "ada@example.test"))
        waits = []
        for accepted in (None, 1765000000.0):
            engine.store.update(claude, flags={"brought": {"mac": mac, "name": "MacBook Pro", "at": 1765000000.0,
                                                           "accepted": accepted}})
            waits.append(moves._waits(engine.store.account(claude)))
        self.frozen((moves.BROUGHT, waits), ("brought", [True, False]),
                    "The mark `brought` in accounts.flags and its `accepted` (link/moves.py BROUGHT)")
        engine.store.update(claude, owner="moved", flags={"shows": mac})
        row = engine.store.account(claude)
        self.frozen((moves.SHOWS, moves.Moves._new_to(mac, row), moves.Moves._new_to(other, row)),
                    ("shows", True, False), "The mark `shows` in accounts.flags (link/moves.py SHOWS)")
        codex = engine.store.save_account("codex", "acct-1", "Codex", "ada@example.test")
        engine.store.update(codex, flags={"refused": 1765000000.0})
        self.frozen((moves.Moves._refused(engine.store.account(codex)), "refused" in accounts.READ_FLAGS), (True, True),
                    "The mark `refused` in accounts.flags, which accounts.py writes and link/moves.py reads")

    def test_the_marks_of_a_claude_code_signin(self):
        """`touched` in an account's record, which `cli-live` vouches for with its "v"."""
        engine = self.make_engine()
        engine.cli.mirror()
        self.frozen(engine.vault.get("cli-live"), {"v": 2, "id": None, "fingerprint": None},
                    "The record of Claude Code's login and its version (cli_accounts.LIVE_VERSION)")
        key = self.save_terminal(engine, *terminal_login(new_uuid(), "ada@example.test"))
        record = {**engine.vault.get(key), "touched": False}
        self.frozen((engine.cli.touched(record), engine.cli.touched({**record, "touched": True})), (False, True),
                    "The mark `touched` in a Claude Code sign-in's record (CLIAccounts.touched)")

    def test_the_file_that_flushes_the_disk(self):
        core.full_sync(self.paths.data_dir)
        self.frozen([path.name for path in self.paths.data_dir.iterdir()], ["link-sync"],
                    "The file in the data folder that core.full_sync writes")


if __name__ == "__main__":
    unittest.main()
