"""Linked Macs' data (SPEC §3): its tables inside schema 2, a lent and a borrowed account's row, the records beside the
accounts' own, what a database put back can bring back, and the rules LinkStore keeps for every other part of the
link: a note is accepted once, a move is decided once and goes one way, a take is one commit, and what must go on
counting after a link has ended does."""
import base64
import copy
import gzip
import sqlite3
import time
import unittest

from tests.helpers import SyntheticTestCase, new_uuid, terminal_login

from accountdeck import core
from accountdeck.core import FrozenAccountError, Store
from accountdeck.link import protocol
from accountdeck.link.store import LINK_TABLES, TYPED, LinkStore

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
            link.set_account("claude_cli", identity, main_id=key, holder=MAIN, epoch=0, status="held")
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
        link.forget_link()                                   # a link's end is no step back: the number stays
        self.assertEqual((link.role(), link.ledger(), link.behind(mark)), ("standalone", 1, True))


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

    def test_a_note_is_accepted_once_and_a_removed_mac_is_heard_until_its_place_is_gone(self):
        link = self.link
        self.assertEqual([link.accept_seq(MAIN, "ctl", seq) for seq in (5, 5, 4, 9)], [True, False, False, True])
        self.assertTrue(link.accept_seq(MAIN, "deck", 5))    # each slot has its own highest seq
        self.assertFalse(link.accept_seq(PRO, "ctl", 1))     # not a peer
        self.assertFalse(link.accept_seq(MAIN, "deck", protocol.SEQ_MAX + 1))    # after it nothing would ever be new
        with self.assertRaises(ValueError):                  # a known id with another key
            link.add_peer(MAIN, name="Mac Studio", role="main", x25519=b"y" * 32, ed25519=b"e" * 32, pv_min=1, pv_max=1)
        link.remove_peer(MAIN)
        self.assertEqual((link.peers(), len(link.peers(removed=True))), ([], 1))
        self.assertTrue(link.accept_seq(MAIN, "ctl", 99))    # it still has to say that it knows (§6.9 M3)
        link.update_peer(MAIN, info={**link.peer(MAIN)["info"], "gone": 1.0})
        self.assertFalse(link.accept_seq(MAIN, "ctl", 100))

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
        row = link.set_account("codex", "acct-1", status="held", holder=PRO, epoch=3)
        self.assertEqual(link.set_account("codex", "acct-1", status="signin", holder=None, epoch=2), row)    # older news
        account = link.set_account("codex", "acct-1", epoch=protocol.SEQ_MAX, back="own", resume=True, keep=None)
        self.assertEqual((account["epoch"], account["back"]), (protocol.SEQ_MAX, "own"))     # a note's highest one fits
        self.assertIs(account["resume"], True)
        self.assertIs(account["keep"], False)
        for wrong in ({"status": "moving"}, {"updated": 1.0}):      # the first is worked out, the second is the clock's
            with self.assertRaises(ValueError):
                link.set_account("codex", "acct-1", **wrong)

    def give(self, move, identity, *states, **known):
        """A move by which this Mac gives `identity` away, taken through `states`."""
        self.link.add_move(move, **{"kind": "lend", "receiver": MAIN, **known}, provider="codex", identity=identity,
                           giver=PRO, epoch=4, side="giver", state="freezing")
        for state in states:
            self.link.set_move(move, state)

    def test_the_end_of_a_link_closes_its_moves_and_keeps_its_numbers(self):
        link, sent, freezing = self.link, "e5" * 16, "f6" * 16
        self.give(sent, "acct-2", "sent")
        self.give(freezing, "acct-3")
        link.set_meta(group="0e" * 16, role="linked", mac=PRO, main=MAIN, status="leaving", seq_block=2_000_000)
        link.set_meta(resume={"codex": "acc_1"}, copied={"mac": "MacBook Pro", "decided": True})
        link.set_account("codex", "acct-1", status="held", holder=PRO, epoch=3)
        link.bump_ledger()
        link.raise_epoch_floor(7)
        link.forget_link()
        self.assertEqual({move["id"]: (move["state"], move["reason"]) for move in link.moves()},
                         {MOVE: ("declined", "forgotten"), sent: ("forgotten", None), freezing: ("aborted", None)})
        self.assertEqual(link.moves(open_only=True), [])     # an open one would block its account in the next link
        self.assertEqual(link.all_meta(), {"ledger": 1, "epoch_floor": 7, "resume": {"codex": "acc_1"}})
        self.assertEqual((link.role(), link.peers(removed=True), link.accounts()), ("standalone", [], []))

    def test_an_epoch_is_never_given_twice(self):
        link = self.link
        with link.transaction():
            self.assertEqual([link.next_epoch(), link.next_epoch()], [1, 2])
        self.assertEqual([link.raise_epoch_floor(9), link.raise_epoch_floor(5)], [9, 9])     # heard from a peer
        with self.assertRaises(KeyError):                    # the process dies before the commit: nothing used it
            with link.transaction():
                self.assertEqual(link.next_epoch(), 10)
                raise KeyError("crash")
        self.assertEqual((link.epoch_floor(), link.next_epoch()), (9, 10))

    def test_which_login_is_a_ghost(self):
        link = self.link
        link.note_move(MOVE, fingerprint="came", spent="spent elsewhere")
        ends = (("lend", "sent", "took"), ("lend", "sent", "forgotten"), ("retire", "retired"), ("lend", "aborted"),
                ("lend", "sent", "returned"), ("lend", "sent"))
        for number, (kind, *states) in enumerate(ends):
            move = f"{number:032x}"
            self.give(move, "acct-2", kind=kind, fingerprint=f"old-{number}", spent=[f"older-{number}"])
            fresh = {**link.move(move), "spent": [f"older-{number}", f"old-{number}"], "fingerprint": f"new-{number}"}
            link.note_move(move, spent=f"old-{number}")      # it is sealed fresh
            link.note_move(move, spent=[f"old-{number}"])
            self.assertEqual((link.note_move(move, fingerprint=f"new-{number}"), link.move(move)), (fresh, fresh))
            for state in states:
                link.set_move(move, state)
        # A give that came to nothing leaves the sign-in here, but what it had used up before is used up.
        known = {f"{age}-{n}" for n in range(len(ends)) for age in ("older", "old", "new")} - {"new-3", "new-4"}
        self.assertEqual(link.given("codex", "acct-2"), known)
        self.assertEqual({link.ghost_of("codex", fingerprint) for fingerprint in known}, {"acct-2"})
        for not_one in ("new-3", "new-4", "old", "came", "spent elsewhere"):
            self.assertIsNone(link.ghost_of("codex", not_one))
        self.assertIsNone(link.ghost_of("claude_cli", "old-0"))
        self.assertFalse(link.taken("came"))                 # not decided yet
        link.set_move(MOVE, "took")
        self.assertEqual((link.taken("came"), link.taken("new-0")), (True, False))
        for move in (MOVE, "0a" * 16):                       # a decided move stays as it was decided
            with self.assertRaises(ValueError):
                link.note_move(move, fingerprint="other")

    def test_what_may_wait_beside_an_open_move(self):
        link, (delivery, typed, other) = self.link, (f"{n:032x}" for n in range(3))
        self.give(delivery, "acct-1", kind="deliver")        # a new sign-in made here meanwhile (§6.5)
        self.give(typed, "acct-1", kind="retire", reason=TYPED)      # a login typed by hand that Codex leaves (§6.14)
        for kind in ("lend", "return", "retire", "deliver"):         # not even a second delivery
            with self.subTest(kind), self.assertRaises(ValueError):
                self.give(other, "acct-1", kind=kind)
        self.assertEqual([link.open_move("codex", "acct-1")["id"], *(m["id"] for m in link.waiting("codex", "acct-1"))],
                         [MOVE, delivery, typed])
        with self.assertRaises(ValueError):                  # it doesn't overtake the other one
            link.set_move(delivery, "sent")
        link.set_move(MOVE, "declined")
        self.assertIsNone(link.open_move("codex", "acct-1"))
        link.set_move(delivery, "sent")
        self.assertEqual(link.open_move("codex", "acct-1")["id"], delivery)
        link.set_move(typed, "retired")
        self.assertEqual(link.waiting("codex", "acct-1"), [])

    def test_a_note_brings_only_so_many_moves(self):
        """Each id is a row for DECIDED_DAYS, so a note with more is dropped whole."""
        key = base64.b64encode(b"k" * 32).decode()
        note = {**protocol.base(mac=MAIN, name="Mac Studio", app="2.4.0"), "pv_range": [1, 1], "hello": "0d" * 16,
                "hello_echo": None, "floor": 7, "echo": {"ctl": 7, "deck": 0}, "otk": {"id": "0f" * 8, "pub": key},
                "presence": {"watching": True, "idle_s": 1.5}, "answers": [], "holdings": [], "moves": [
                    {"id": f"{number:032x}", "kind": "lend", "provider": "codex", "identity": "acct-1", "main_id": None,
                     "epoch": 3, "swap_for": None, "fingerprint": None, "otk": "0e" * 8, "sealed": key}
                    for number in range(protocol.MOVES_MAX)]}
        self.assertIs(protocol.check("ctl", note), note)
        note["moves"].append({**note["moves"][0], "id": "ff" * 16})
        with self.assertRaises(protocol.ProtocolError) as caught:
            protocol.check("ctl", note)
        self.assertEqual((caught.exception.path, caught.exception.code), ("payload.moves", "payload"))

    def test_a_sign_in_put_away_is_never_sent(self):
        link, retire = self.link, "e5" * 16
        self.give(retire, "acct-2", kind="retire")
        with self.assertRaises(ValueError):
            link.set_move(retire, "sent")
        self.assertIsNotNone(link.set_move(retire, "retired")["closed"])
        self.give("f6" * 16, "acct-2")
        with self.assertRaises(ValueError):                  # only a retire ends so: a lend would have kept its copy
            link.set_move("f6" * 16, "retired")
        itself = "0b" * 16                                   # Add on the Main Mac, of an account that is elsewhere
        self.give(itself, "acct-4", kind="deliver", receiver=PRO)
        with self.assertRaises(ValueError):
            link.set_move(itself, "sent")
        with self.assertRaises(ValueError):                  # and no other Mac can ask for one
            link.add_move("a7" * 16, kind="retire", provider="codex", identity="acct-3", giver=MAIN, receiver=PRO,
                          epoch=4, side="receiver", state="taking")

    def test_an_account_goes_with_all_it_left_in_the_database(self):
        store, link = self.store, self.link
        other = store.save_account("codex", "acct-9", "Other", "other@example.test")
        tables = [name for name, in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                  if "account" in [column[1] for column in store.db.execute(f"PRAGMA table_info({name})")]]
        self.assertGreaterEqual(len(tables), 5)

        def rows(key):
            return [store.db.execute(f"SELECT count(*) FROM {name} WHERE account=?", (key,)).fetchone()[0]
                    for name in tables]
        for key in (self.key, other):
            for name in tables:
                columns = [column for column in store.db.execute(f"PRAGMA table_info({name})") if not column[5]]
                names = [column[1] for column in columns if column[1] != "account" and column[3]]
                store.db.execute(f"INSERT INTO {name}(account{''.join(', ' + n for n in names)}) VALUES(?"
                                 + ", 1" * len(names) + ")", (key,))
        store.db.commit()
        with self.assertRaises(KeyError):                    # it joins the caller's transaction, unlike Store.remove
            with link.transaction():
                link.remove_account(self.key)
                raise KeyError("crash")
        self.assertEqual((store.account(self.key) is None, rows(self.key)), (False, [1] * len(tables)))
        with link.transaction():
            link.remove_account(self.key)
        self.assertEqual((store.account(self.key), rows(self.key)), (None, [0] * len(tables)))
        self.assertEqual((store.account(other) is None, rows(other)), (False, [1] * len(tables)))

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


KEY = base64.b64encode(b"k" * 32).decode()
MAC_A, MAC_B = "0a" * 16, "0b" * 16


def full_ctl():
    """A ctl with every key that one may carry, each with a value an honest Mac sends."""
    return {**protocol.base(mac=MAC_B, name="MacBook Pro", app="2.4.0"), "pv_range": [1, 1], "hello": "0d" * 16,
            "hello_echo": "0e" * 16, "floor": 7, "echo": {"ctl": 7, "deck": 1}, "deck_seq": 2,
            "otk": {"id": "0f" * 8, "pub": KEY}, "presence": {"watching": True, "idle_s": 1.5}, "kind": "laptop",
            "needs": 1, "review": False, "removed": False, "unlinked": False,
            "moves": [{"id": "c3" * 16, "kind": "lend", "provider": "codex", "identity": "acct-1", "main_id": "ab" * 16,
                       "epoch": 3, "swap_for": "cd" * 16, "fingerprint": "0123abcd", "otk": "0e" * 8, "sealed": KEY,
                       "idle": False}],
            "answers": [{"id": "c4" * 16, "outcome": "declined", "reason": "busy", "epoch": 3}],
            "accounts": [{"ref": "0c" * 8, "holder": MAC_A, "epoch": 3, "status": "lent"}],
            "holdings": [{"provider": "claude_cli", "identity": "uuid-1", "main_id": "ab" * 16, "epoch": 3,
                          "status": "adopted", "keep": False, "idle_s": 1.0, "login_ends_at": 5.0, "health": "ok",
                          "label": "Work", "email": "w@example.test", "plan": "max", "org": "org-1"}],
            "readings": [{"main_id": "ab" * 16, "at": 1.0, "usage": {"five_hour": {"utilization": 12.0}},
                          "credential": {"state": "fresh"}, "error": None}],
            "requests": [{"id": "1a" * 8, "action": "rename", "body": {"id": "ab" * 16, "label": "Home"}}],
            "results": [{"id": "1b" * 8, "ok": False, "body": None, "error": "Try again.", "code": "busy"}],
            "recall": [{"main_id": "ab" * 16, "provider": "codex", "identity": "acct-1", "at": 2.0}]}


def full_deck():
    link = {"ref": "0c" * 8, "holder": MAC_B, "status": "lent", "epoch": 3, "sure": True, "dead": False, "keep": False,
            "recall": None, "returns_at": 9.0, "lend_block": None}
    return {**protocol.base(mac=MAC_A, name="Mac Studio", app="2.4.0"), "rev": 3, "at": 1.5, "ready": True,
            "main": {"mac": MAC_A, "name": "Mac Studio", "kind": "desktop"}, "settings": {"cli_threshold": 90},
            "accounts": [{"id": "ab" * 16, "provider": "claude_cli", "label": "Work", "claude_ref": "0d" * 8,
                          "link": link}, {"id": "acc_1", "provider": "claude", "label": "Desk"}],
            "providers": {"claude": {}, "claude_cli": {"accounts": []}, "codex": {}, "antigravity": {}},
            "pending": None, "report": None, "recovery": {}, "needs": {"count": 1, "items": [{"kind": "added"}]},
            "alerts": [{"kind": "ghost"}], "events": [{"text": "Work went to MacBook Pro."}], "banners": [],
            "macs": [{"mac": MAC_B, "name": "MacBook Pro", "role": "linked", "kind": "laptop", "app": "2.4.0",
                      "heard": 1.0, "there": True,
                      "holds": [{"account": "ab" * 16, "provider": "claude_cli", "in_use": True, "kept": False}]}],
            "lend": {"claude_cli": {"pick": "ab" * 16, "why": None}, "codex": {"pick": None, "why": "Nothing to lend."}},
            "in_use": MAC_A, "recommender": {}}


def fields(value, rule, at=()):
    """(where, its value, its rule) for every value of a note that `rule` names, down to each field."""
    if isinstance(rule, dict) and isinstance(value, dict):
        for key, inner in rule.items():
            name = key.removesuffix("?")
            if name in value:
                yield at + (name,), value[name], inner
                yield from fields(value[name], inner, at + (name,))
    elif isinstance(rule, list) and isinstance(value, list):
        for index, item in enumerate(value):
            yield at + (index,), item, rule[0]
            yield from fields(item, rule[0], at + (index,))


def where(at):
    return "payload" + "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in at)


def changed(payload, at, value):
    payload = copy.deepcopy(payload)
    inside = payload
    for part in at[:-1]:
        inside = inside[part]
    inside[at[-1]] = value
    return payload


def wrong_type(value):
    if isinstance(value, bool):
        return 1
    if isinstance(value, (int, float)):
        return str(value)
    return 5 if isinstance(value, str) else [] if value is None or isinstance(value, dict) else {}


class NoteLimitTests(unittest.TestCase):
    """§0A A18 point 2: everything a note carries has a limit, and a note that breaks one is dropped whole."""
    NOTES = (("ctl", full_ctl, protocol.CTL), ("deck", full_deck, protocol.DECK))
    TEXTS = {"str": protocol.TEXT_MAX, "id": protocol.ID_MAX, "message": protocol.MESSAGE_MAX}

    def refused(self, slot, payload):
        with self.assertRaises(protocol.ProtocolError) as caught:
            protocol.check(slot, payload)
        return caught.exception.path

    def test_every_field_of_a_wrong_type(self):
        """The review broke the type check on purpose, and no test noticed."""
        for slot, make, shape in self.NOTES:
            good = make()
            self.assertIs(protocol.check(slot, copy.deepcopy(good)) is not None, True)
            for at, value, _rule in fields(good, shape):
                with self.subTest(slot=slot, field=where(at)):
                    self.assertEqual(self.refused(slot, changed(good, at, wrong_type(value))), where(at))

    def test_every_text_has_a_length_and_is_whole(self):
        for slot, make, shape in self.NOTES:
            good = make()
            for at, value, rule in fields(good, shape):
                kind = rule.removesuffix("?") if isinstance(rule, str) else None
                if kind not in self.TEXTS or not isinstance(value, str):
                    continue
                for bad in ("x" * (self.TEXTS[kind] + 1), "\ud800", "a\x07b", "two\nlines", ""):
                    with self.subTest(slot=slot, field=where(at), bad=bad[:12]):
                        self.assertEqual(self.refused(slot, changed(good, at, bad)), where(at))
                with self.subTest(slot=slot, field=where(at), bad="just so long"):
                    protocol.check(slot, changed(good, at, "x" * self.TEXTS[kind]))

    def test_what_a_mac_says_of_itself_is_cut_to_size(self):
        """Its name and its version are cleaned in their place (§0A A18 point 6), never dropped for their length."""
        note = changed(full_ctl(), ("name",), "Büro\n" + "x" * 500 + "\ud800")
        self.assertEqual(protocol.check("ctl", note)["name"], "Büro " + "x" * 55)
        for bad in ("x" * (protocol.FREE_TEXT_MAX + 1), 5, None):
            self.assertEqual(self.refused("ctl", changed(full_ctl(), ("name",), bad)), "payload.name")

    def test_every_list_has_a_count(self):
        counted = {"moves": protocol.MOVES_MAX, "answers": protocol.ANSWERS_MAX, "accounts": protocol.ACCOUNTS_MAX,
                   "holdings": protocol.HOLDINGS_MAX, "readings": protocol.READINGS_MAX, "requests": protocol.LIST_MAX,
                   "results": protocol.LIST_MAX, "recall": protocol.LIST_MAX}
        for name, most in counted.items():
            with self.subTest(name):
                note = full_ctl()
                protocol.check("ctl", changed(note, (name,), note[name] * most))
                self.assertEqual(self.refused("ctl", changed(note, (name,), note[name] * (most + 1))), f"payload.{name}")
        deck = full_deck()
        for at, most in ((("accounts",), protocol.ACCOUNTS_MAX), (("macs",), protocol.MACS_MAX),
                         (("alerts",), protocol.ALERTS_MAX), (("events",), protocol.EVENTS_MAX),
                         (("needs", "items"), protocol.ACCOUNTS_MAX), (("macs", 0, "holds"), protocol.LIST_MAX)):
            with self.subTest(where(at)):
                inside = deck
                for part in at:
                    inside = inside[part]
                self.assertEqual(self.refused("deck", changed(deck, at, inside[:1] * (most + 1))), where(at))

    def test_what_isnt_read_here_has_limits_too(self):
        """A request's body, a reading, the deck's settings, and a key that a newer build adds."""
        deep = {}
        for _ in range(protocol.FREE_DEPTH_MAX):
            deep = {"in": deep}
        for at, bad in ((("requests", 0, "body"), {"label": "\ud800"}),
                        (("requests", 0, "body"), {"label": "x" * (protocol.FREE_TEXT_MAX + 1)}),
                        (("requests", 0, "body"), {"bell": "\x07"}),
                        (("requests", 0, "body"), {str(n): n for n in range(protocol.FREE_ITEMS_MAX + 1)}),
                        (("requests", 0, "body"), deep),
                        (("readings", 0, "usage"), {"used": float("nan")}),
                        (("readings", 0, "usage"), {"\ud800": 1}),
                        (("added_in_2_5",), "\ud800"),
                        (("moves", 0, "added_in_2_5"), "x" * (protocol.FREE_TEXT_MAX + 1))):
            with self.subTest(where(at)):
                path = self.refused("ctl", changed(full_ctl(), at, bad))
                self.assertEqual(path, where(at[:-1]) if at[-1] == "added_in_2_5" else where(at))
        note = changed(full_ctl(), ("requests", 0, "body"), {"text": "one\ttwo\nthree"})
        self.assertIsNotNone(protocol.check("ctl", note))       # a free text may have a tab and a new line

