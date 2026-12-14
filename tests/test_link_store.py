"""Linked Macs' data (SPEC §3): its tables inside schema 2, a lent and a borrowed account's row, the records beside the
accounts' own, what a database put back can bring back, and the rules LinkStore keeps for every other part of the
link: a note is accepted once, a move is decided once and goes one way, a take is one commit."""
import gzip
import sqlite3
import time
import unittest

from tests.helpers import SyntheticTestCase, new_uuid, terminal_login

from accountdeck import core
from accountdeck.core import FrozenAccountError, Store
from accountdeck.link.store import LINK_TABLES, LinkStore

MAIN, PRO = "a1" * 16, "b2" * 16
MOVE, OTHER_MOVE = "c3" * 16, "d4" * 16


def schema(path):
    """(user_version, {name: SQL}) of a database file."""
    db = sqlite3.connect(path)
    try:
        return db.execute("PRAGMA user_version").fetchone()[0], dict(
            db.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall())
    finally:
        db.close()


class LinkTablesTests(SyntheticTestCase):
    def setUp(self):
        super().setUp()
        self.path = self.paths.data_dir / core.DB_FILE
        self.folder = self.paths.data_dir / core.BACKUP_DIR

    def test_tables_added_inside_schema_2_after_backup(self):
        store = Store(self.paths.data_dir)
        self.assertIsNone(store.migrated)                    # a new folder is made whole: nothing was added to it
        key = store.save_account("codex", "acct-1", "Work", "work@example.test")
        for table in LINK_TABLES:
            store.db.execute(f"DROP TABLE {table}")          # the folder as 2.3.0 leaves it
        store.db.commit()
        store.close()
        version, before = schema(self.path)

        store = Store(self.paths.data_dir)
        self.addCleanup(store.close)
        self.assertEqual(store.migrated, {"added": list(LINK_TABLES), "backup": "ok"})
        after = schema(self.path)
        self.assertEqual((version, after[0]), (2, 2))        # older builds refuse a newer version
        self.assertEqual({name: sql for name, sql in after[1].items() if name not in LINK_TABLES}, before)
        self.assertEqual(set(after[1]) - set(before), set(LINK_TABLES))
        self.assertEqual([row["id"] for row in store.accounts()], [key])
        backup, = self.folder.glob("accounts-*.gz")          # made before the tables: the folder as it was
        copy = self.paths.data_dir / "unpacked.sqlite3"
        copy.write_bytes(gzip.decompress(backup.read_bytes()))
        self.assertEqual(schema(copy), (2, before))

    def test_reopening_changes_nothing(self):
        store = Store(self.paths.data_dir)
        link = LinkStore(store)
        link.set_meta(group="e5" * 16, role="main", mac=MAIN, name="Mac Studio")
        link.add_peer(PRO, name="MacBook Pro", role="linked", x25519=b"x" * 32, ed25519=b"e" * 32, pv_min=1, pv_max=1)
        link.set_account("codex", "acct-1", status="lent", holder=PRO, epoch=3)
        link.add_move(MOVE, kind="lend", provider="codex", identity="acct-1", giver=MAIN, receiver=PRO, epoch=3,
                      side="giver", state="freezing")
        rows = (link.all_meta(), link.peers(), link.accounts(), link.moves())
        store.close()
        before = schema(self.path)

        store = Store(self.paths.data_dir)
        self.addCleanup(store.close)
        link = LinkStore(store)
        self.assertIsNone(store.migrated)
        self.assertEqual(schema(self.path), before)
        self.assertEqual((link.all_meta(), link.peers(), link.accounts(), link.moves()), rows)
        self.assertFalse(self.folder.exists())               # nothing was added, so no backup was needed


class LentAndBorrowedRowTests(SyntheticTestCase):
    """What any build since 2.0 sees of a linked Mac's accounts is the account row and the vault alone."""

    def account(self, engine, name):
        identity = new_uuid()
        return self.save_terminal(engine, *terminal_login(identity, f"{name}@example.test", token=name)), identity

    def lend(self, engine, key, identity):
        """Lends an account as §6.3 G2-G5 leave it: the copy for re-sending, the frozen row, no record of its own."""
        link = LinkStore(engine.store)
        record = engine.vault.get(key)
        link.add_move(MOVE, kind="lend", provider="claude_cli", identity=identity, main_id=key, giver=MAIN, receiver=PRO,
                      epoch=1, side="giver", state="freezing", fingerprint=record["fingerprint"])
        engine.vault.put("link-out-" + MOVE, {"v": 1, "provider": "claude_cli", "identity": identity, "record": record})
        with link.transaction():
            link.update_account(key, owner="moved")
            link.set_account("claude_cli", identity, main_id=key, holder=MAIN, epoch=1, status="moving")
        engine.vault.remove(key)
        link.set_move(MOVE, "sent")
        return link

    def shown(self, engine, key):
        return next(a for a in engine.snapshot()["accounts"] if a["id"] == key)      # safe mode: an invalid state raises

    def test_lent_row_is_frozen_without_a_record(self):
        engine = self.make_engine()
        work, identity = self.account(engine, "work")
        self.lend(engine, work, identity)
        for start in ("now", "after a restart"):
            with self.subTest(start):
                if start != "now":
                    engine.stop()
                    engine = self.make_engine()
                engine.tick()
                self.assertFalse(self.shown(engine, work)["switchable"])
                self.assertNotIn(work, {target.id for target in engine.targets()})       # never read or renewed
                for action in ("switch-plan", "refresh"):
                    with self.assertRaises(FrozenAccountError):
                        engine.action(action, {"id": work})
                self.assertIsNone(engine.store.account(work)["error"])                   # it is not asked to sign in
                self.assertEqual(engine.recovery, [])                                    # nothing here to put right
                self.assertNotIn(work, engine.vault.account_keys())

    def test_borrowed_row_is_plain_v2(self):
        engine = self.make_engine()
        work, identity = self.account(engine, "work")
        plain = self.shown(engine, work)
        link = LinkStore(engine.store)
        link.set_account("claude_cli", identity, main_id="f6" * 16, holder=PRO, epoch=1, status="held")
        self.assertEqual(engine.store.account(work)["owner"], "v2")
        self.assertIn(work, {target.id for target in engine.targets()})
        engine.bump()
        self.assertEqual({key: self.shown(engine, work)[key] for key in ("switchable", "owner", "state")},
                         {key: plain[key] for key in ("switchable", "owner", "state")})
        link.forget_link()                                   # unlinked: what this Mac holds stays a full account
        self.assertEqual((link.role(), link.accounts(), link.peers()), ("standalone", [], []))
        self.assertEqual(engine.vault.get(work)["identity"], identity)

    def test_link_records_are_not_account_keys_and_survive_prune(self):
        engine = self.make_engine()
        vault = engine.vault
        work, _ = self.account(engine, "work")
        records = ("link-out-" + MOVE, "link-otk-" + "0f" * 8)
        for name in records:
            vault.put(name, {"v": 1, "n": 1})
            vault.put(name, {"v": 1, "n": 2})                # never a second generation: that would be a second copy
            self.assertEqual([path.name for path in vault.root.glob(name + "*")], [name + core.VAULT_SUFFIX])
        self.assertEqual(vault.account_keys(), {work})
        vault.prune(now=time.time() + 3650 * 86400)
        self.assertEqual([vault.get(name)["n"] for name in records], [2, 2])

    def test_db_restore_cannot_bring_back_a_lent_signin(self):
        engine = self.make_engine()
        work, identity = self.account(engine, "work")
        self.assertTrue(engine.store.backup())               # the daily backup, made while this Mac still held Work
        self.lend(engine, work, identity)
        engine.stop()
        core._restore(self.paths.data_dir, time.time(), "damaged")

        engine = self.make_engine()
        row = engine.store.account(work)
        self.assertEqual((row["owner"], row["flags"]["health"], row["credential_state"]),
                         ("v2", "needs_signin", "reauth_required"))     # the old row again, with nothing behind it
        self.assertFalse(self.shown(engine, work)["switchable"])
        self.assertEqual([r["id"] for r in engine.store.accounts()], [work])     # the copy in transit made no account
        self.assertEqual(engine.vault.account_keys(), set())
        self.assertTrue(engine.vault.path("link-out-" + MOVE).exists())          # ... and still waits for the answer

    def test_keychain_mark_detects_an_older_database(self):
        """The database's half of the restore guard (§6.11 (a)); keyring.py keeps the mark in the keychain."""
        store = Store(self.paths.data_dir)
        link = LinkStore(store)
        link.set_meta(role="main", mac=MAIN)
        link.bump_ledger()
        self.assertTrue(store.backup())
        mark = link.bump_ledger()                            # a move after the backup; the keychain is told after it
        self.assertFalse(link.behind(mark))
        self.assertFalse(link.behind(mark - 1))              # told late (a crash between the two): no restore
        store.close()
        core._restore(self.paths.data_dir, time.time(), "damaged")
        store = Store(self.paths.data_dir)
        self.addCleanup(store.close)
        link = LinkStore(store)
        self.assertEqual((link.ledger(), link.behind(mark)), (1, True))
        link.forget_link()                                   # a database from before this Mac was linked, too
        self.assertTrue(link.behind(mark))


class LinkStoreRuleTests(SyntheticTestCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.paths.data_dir)
        self.addCleanup(self.store.close)
        self.link = LinkStore(self.store)
        self.link.add_peer(MAIN, name="Mac Studio", role="main", x25519=b"x" * 32, ed25519=b"e" * 32, pv_min=1, pv_max=1)
        self.key = self.store.save_account("codex", "acct-1", "Work", "work@example.test", owner="moved")
        self.take(MOVE)

    def take(self, move):
        return self.link.add_move(move, kind="lend", provider="codex", identity="acct-1", giver=MAIN, receiver=PRO,
                                  epoch=3, side="receiver", state="taking")

    def test_a_note_is_accepted_once_and_never_from_a_removed_mac(self):
        link = self.link
        self.assertEqual([link.accept_seq(MAIN, "ctl", seq) for seq in (5, 5, 4, 9)], [True, False, False, True])
        self.assertTrue(link.accept_seq(MAIN, "deck", 5))    # each slot has its own highest seq
        self.assertFalse(link.accept_seq(PRO, "ctl", 1))     # not a peer
        with self.assertRaises(ValueError):                  # a known id with another key
            link.add_peer(MAIN, name="Mac Studio", role="main", x25519=b"y" * 32, ed25519=b"e" * 32, pv_min=1, pv_max=1)
        link.remove_peer(MAIN)
        self.assertFalse(link.accept_seq(MAIN, "ctl", 99))
        self.assertEqual((link.peers(), len(link.peers(removed=True))), ([], 1))

    def test_a_move_is_decided_once_and_only_goes_forward(self):
        link = self.link
        self.assertFalse(self.take(MOVE))                    # the same offer again changes nothing
        with self.assertRaises(ValueError):                  # no second open move of one account
            self.take(OTHER_MOVE)
        link.set_move(MOVE, "declined", reason="aborted")
        self.assertIsNotNone(link.move(MOVE)["closed"])
        for state in ("took", "taking"):                     # decided: it can never be taken after all
            with self.assertRaises(ValueError):
                link.set_move(MOVE, state)
        self.assertTrue(self.take(OTHER_MOVE))
        self.assertEqual([m["id"] for m in link.moves(open_only=True)], [OTHER_MOVE])
        self.assertEqual(link.set_account("codex", "acct-1", status="held", epoch=3)["epoch"], 3)
        self.assertEqual(link.set_account("codex", "acct-1", epoch=2)["epoch"], 3)     # an epoch never goes down

    def test_a_take_is_one_commit_or_nothing(self):
        link, store = self.link, self.store

        def take():
            link.accept_seq(MAIN, "ctl", 5)
            link.update_account(self.key, owner="v2")
            link.set_account("codex", "acct-1", status="held", holder=PRO, epoch=3)
            link.set_move(MOVE, "took")

        def seen():
            return (store.account(self.key)["owner"], link.account("codex", "acct-1"), link.move(MOVE)["state"],
                    link.peer(MAIN)["seq_in"])
        with self.assertRaises(KeyError):                    # the process dies before the commit
            with link.transaction():
                take()
                raise KeyError("crash")
        self.assertEqual(seen(), ("moved", None, "taking", {}))
        with self.assertRaises(RuntimeError):                # a Store writer commits by itself: that is refused loudly
            with link.transaction():
                store.update(self.key, label="Renamed")
        with link.transaction():
            take()
        owner, account, state, seqs = seen()
        self.assertEqual((owner, account["holder"], state, seqs), ("v2", PRO, "took", {"ctl": 5}))


if __name__ == "__main__":
    unittest.main()
