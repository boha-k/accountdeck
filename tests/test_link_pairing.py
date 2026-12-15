"""Two Macs becoming one link (SPEC §4.6-4.7) and what each keeps in its keychain (§3.4, §0A A2).

Pairing: both end with each other's keys; someone between them, or with a copy of the invite, does not get in; the new Mac
does not link to somebody who put their own invite in the Main Mac's place; a step that fails is finished later or leaves
nothing. Keyring: no secret reaches a command line, no note number repeats, and a data folder put back from a copy is
told from a crash, with what each account must become.

The Macs here are small stand-ins with only the names LinkService offers, over the real Store and the real keychain code;
`security` runs in memory, except in the one test on a keychain file of its own. Most tests use a carrier of their own,
which can fail at any step and shows what the relay would know; CarrierTests uses the real ones."""
import base64
import ctypes
from dataclasses import replace
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

from tests.helpers import SyntheticTestCase
from tests.link_rig import RigTestCase
from tests.test_antigravity_store import FakeSecurity

from accountdeck import contract, core, diagnostics, procs
from accountdeck.config import Settings
from accountdeck.core import DB_FILE, RESTORED as DB_RESTORED, DeckError, Store, Vault, is_frozen
from accountdeck.link import crypto, keyring, merge, pairing, protocol
from accountdeck.link.carrier import Carrier, CarrierError, FolderCarrier, InboxItem, MemoryCarrier, MemoryHub
from accountdeck.link.fake_relay import FakeRelay
from accountdeck.link.keyring import HeldMark, Keyring, KeyringDoc, LedgerDoc, NoteCounter, OutMark, PeerMark, account_ref
from accountdeck.link.moves import REVIEW, Moves
from accountdeck.link.pairing import Pairing
from accountdeck.link.relay import RelayCarrier
from accountdeck.link.service import LinkService
from accountdeck.link.store import LinkStore
from accountdeck.platform import hwid, keychain
from accountdeck.platform.keychain import KeychainError

SETUP, RELAY = "made-up-setup-token", {"kind": "relay", "url": "https://relay.example.test"}
WAITING = {"state": "waiting", "outcomes": {}}             # the merge plan P7 writes on a new Linked Mac (§7.4 K1)
MOVE, OTHER, HW = "c3" * 16, "d4" * 16, "5f" * 32
# The two keychain items, made from keyring.py's docstring by a separate script. The second may come out of another zlib
# in other bytes, so it is only read; both must always be readable: they are what a later version finds.
DOC = (b'{"v":1,"mac":"a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1","x25519":"ERERERERERERERERERERERERERERERERERERERERERE",'
       b'"ed25519":"EhISEhISEhISEhISEhISEhISEhISEhISEhISEhISEhI","relay_token":"ZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmY",'
       b'"group":"e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5","role":"main","carrier":{"kind":"relay",'
       b'"url":"https://relay.example.test"},"hw":"5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f5f"}')
LEDGER = base64.b64decode(
    "eNqNkE1LxDAQhv+KzHkOSb/bm6siKiu7qCDUHtJ8bNeNG22tZRH/u7MtXixKMjyEZN6ZN5lP+ICCI7wICQU4cdnMWMMxvd3/l28Gyj7y3PiRUY"
    "nVaqNbKFKETr9BEbBxIRjrHN3HCK9atx0UZQlde3OYsaEuSyEXzu1OVq2j09XdRePJUb31DlKr0DckVFgCv71/mHFKjRZPPWNGTg8+LJ89IfX1"
    "2XrnCeC+t7aqEFz/Po6Q8SCM4iTNclFLpQ0gQ5rxkK3OZwxkxgzXAX0mqmOR5Gk2fupXEzbZYDBtP5aNtmr0NFrJWuRZmsRRGHCSc4zw79GMhV"
    "X19Q2Gocl2")
# The ledger item as builds write it since §0A A18: a `held` entry ends with 1 (the account waits for the owner) or null.
LEDGER_WAITS = base64.b64decode(
    "eNqNkE1PwzAMhv8K8tmHpN/tjQFCgIY2ARJS6SFtknWsLKNdqSbEf8dtt8sqUGI9shJ/vLG/4QsSjvAhCkjAiNtywhL68Hr7X7zsKPrKY21HRC"
    "WVkitVQxIiNOoTEocNB0FXxtC7j7BTqm4gSVNo6ofDhBV1mYtiZszmYlEbut093ZSW9Nlra6Ns6dpaARmmwB+fXyZcUqPZW8uYLsYPH+bvllD2"
    "/dVyYwngtq2qLEMw7X5YIeOO6/lBGMUiL6TSgAxpx120uJ7QkRjTXDk0jJf7IojDaBjqrAkbZdAZ3UmyVJUcNLWSRS7iKAx8z3U4pXP08O/VDI"
    "XIe6WzUn5UckcHQprdXsnTmD+/PrfYww==")


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Relay:
    """What pairing relies on of the relay (§4.11): each member's token hash and time limit, who may write to whom, and
    one note per sender, recipient and slot. `down`: the CarrierError kind every request gets. `wires`: every
    connection ever made to it."""

    def __init__(self, clock, wires):
        self.clock, self.wires, self.groups, self.version, self.down = clock, wires, {}, 0, None


class Wire(Carrier):
    """One member's connection. A folder has the same slots and no members."""

    def __init__(self, relay, settings, group, mac, token):
        self.relay, self.settings, self.kind, self.group, self.mac = relay, settings, settings["kind"], group, mac
        self.token, self.after, self.closed = token, 0, False
        relay.wires.append(self)

    def _group(self, *, admin=False):
        if self.relay.down or self.closed:
            raise CarrierError(self.relay.down or "unreachable")
        group = self.relay.groups.get(self.group)
        if group is not None:
            for mac in [mac for mac, member in group["members"].items() if self.relay.clock() >= member["until"]]:
                self._forget(group, mac)
        me = group and group["members"].get(self.mac)
        if self.kind == "relay" and (me is None or me["sha256"] != sha(self.token) or admin and self.mac != group["admin"]):
            raise CarrierError("auth", status=401)
        return group

    @staticmethod
    def _forget(group, mac):
        group["members"].pop(mac, None)
        group["slots"] = {key: value for key, value in group["slots"].items() if mac not in key[:2]}

    def put(self, recipient, slot, note):
        group = self._group()
        if self.mac.startswith("invite-") and (recipient, slot) != (group["admin"], "join") or self.mac != group["admin"] and (
                recipient != group["admin"]):
            raise CarrierError("auth", status=403)
        if recipient not in (group["admin"], *group["members"]):
            raise CarrierError("protocol", status=404)
        self.relay.version += 1
        group["slots"][self.mac, recipient, slot] = (self.relay.version, note)

    def fetch(self, wait):
        if self.closed:
            return []
        found = sorted((version, sender, slot, note) for (sender, recipient, slot), (version, note)
                       in self._group()["slots"].items() if recipient == self.mac and version > self.after)
        self.after = max([self.after, *(item[0] for item in found)])
        return [InboxItem(sender, slot, note, version) for version, sender, slot, note in found]

    def create_group(self, setup_token):
        if self.relay.down:
            raise CarrierError(self.relay.down)
        if self.kind == "folder":
            (Path(self.settings["path"]) / crypto.link_folder(self.group)).mkdir()
        elif setup_token != SETUP:
            raise CarrierError("auth", status=401)
        if self.group in self.relay.groups:
            raise CarrierError("protocol", status=409)
        self.relay.groups[self.group] = {"admin": self.mac, "members": {}, "slots": {}}
        self._member(self.mac, sha(self.token or b""), float("inf"))

    def _member(self, mac, token_sha256, until):
        self.relay.groups[self.group]["members"][mac] = {"sha256": token_sha256, "until": until}

    def add_member(self, mac, token_sha256, *, invite, ttl):
        members = self._group(admin=True)["members"]
        if mac not in members and sum(name.startswith("invite-") == invite for name in members) >= (2 if invite else 9):
            raise CarrierError("protocol", status=409)
        self._member(mac, token_sha256, float("inf") if ttl is None else self.relay.clock() + ttl)

    def remove_member(self, mac):
        self._forget(self._group(admin=True), mac)

    def delete_group(self):
        self._group(admin=True)
        del self.relay.groups[self.group]

    def health(self):
        return {"ok": not self.relay.down, "ms": 0, "detail": ""}

    def close(self):
        self.closed = True


class Mac:
    """A LinkService of which only the names pairing may use exist, and its link thread's turn. It is its own `moves` too:
    what §6.11 asks of them, in a few lines. `steps`: which of that pairing called, and when."""

    def __init__(self, name, relay, folder, keychain_file, clock):
        self._name, self.relay, self.clock = name, relay, clock
        self.folder, self.keychain_file, self.hw = folder, keychain_file, sha(str(folder).encode())
        self.codex_runs, self.window, self.steps = [], False, []
        self.engine = SimpleNamespace(owns_login=True, clock=clock, bump=lambda: None, prefs=Settings({}, home=folder),
                                      procs=SimpleNamespace(codex_consumers=lambda: self.codex_runs, codex_daemon=lambda: None))
        self.moves = self
        self.carrier, self.unsent, self.dropped = None, False, []
        self.open()

    def open(self):
        """The data folder as it is on the disk now, and a restart."""
        self.deck = self.engine.store = Store(self.folder, clock=self.clock)
        self.vault = self.engine.vault = Vault(self.folder / "vault", lambda data, decrypt=False: data)
        self.store = LinkStore(self.deck)
        self.restart()

    def copied(self):
        """A copy of the data folder as it is now."""
        self.deck.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return shutil.copytree(self.folder, Path(tempfile.mkdtemp(dir=self.folder.parent)) / "copy")

    def put_back(self, copy=None):
        """That copy takes the place of the data folder while AccountDeck is closed (None: a new, empty folder). Answers
        what the next start finds."""
        self.connect(None)
        self.deck.close()
        shutil.rmtree(self.folder)
        if copy is None:
            self.folder.mkdir()
        else:
            shutil.copytree(copy, self.folder)
        self.open()
        return self.keyring.check(self.store, self.epoch_of)

    def put_back_database(self, copy):
        """AccountDeck's own restore while it is closed: that copy's database alone, beside today's folder with its
        vault and its `link-sync`. Answers what the next start finds."""
        self.connect(None)
        self.deck.close()
        for name in (DB_FILE, DB_FILE + "-wal", DB_FILE + "-shm"):
            (self.folder / name).unlink(missing_ok=True)
            if (copy / name).exists():
                shutil.copyfile(copy / name, self.folder / name)
        self.open()
        return self.keyring.check(self.store, self.epoch_of)

    def first_start(self):
        """F1 and F2 of §6.11, where the first start of a copied Mac has found these rows; neither app is signed out yet."""
        rows, name = self.keyring.check(self.store, self.epoch_of).rows, self.store.meta("name")
        for row in self.deck.accounts():
            if row["provider"] in protocol.LINK_PROVIDERS and row["owner"] == "v2":
                came = rows.get(row["id"], "here") == "here"
                self.deck.update(row["id"], owner="moved", flags={"copied": name or True} if came else {})
        self.store.set_meta(copied={"mac": name, "at": self.clock(), "hw": self.hw, "cleaned": True, "live": {},
                                    "decided": False})
        self.restart()

    @staticmethod
    def receive_key():
        return {"id": "0f" * 8, "pub": b64(b"\7" * 32)}

    def end_rows(self, *, copied=False):
        """X3 of §6.8 on the Main Mac, the rows of U6 on a Linked Mac and on any copied one."""
        assert self.store.role() != "standalone", "It needs the link's tables as they were."
        for row in self.store.accounts():
            account = self.deck.find(row["provider"], row["identity"])
            if not is_frozen(account) or keyring.came_along(account):
                continue
            if self.store.role() == "main" and not copied:
                self.store.update_account(account["id"], owner="v2")
            elif not self.vault.path(account["id"]).exists():
                self.store.remove_account(account["id"])

    def sign_in(self, name, login=None):
        """An account with a sign-in of its own."""
        key = self.deck.save_account("codex", name, name, f"{name}@example.test")
        self.vault.put(key, {"login": login or f"{name} of {self._name}"})
        return key

    def step(self, name):
        assert not self.deck.db.in_transaction, "It may wait for a lock whose owner waits for the database."
        self.steps.append(name)

    def set_epoch(self, row, epoch):
        self.step("set_epoch")
        self.vault.put("link-epoch-" + row["id"], {"v": 1, "epoch": epoch})

    def epoch_of(self, row):
        key = "link-epoch-" + row["id"]
        return self.vault.get(key)["epoch"] if self.vault.path(key).exists() else None

    def keep_deliveries(self):
        """U2 of §6.8 for a delivery: its sign-in is saved here, if it can be yet."""
        self.step("keep_deliveries")
        for move in self.store.moves(open_only=True):
            if move["kind"] == "deliver" and not self.window:
                self.sign_in(move["identity"])
                self.store.set_move(move["id"], "aborted")
                self.store.set_account("codex", move["identity"], holder=self.store.meta("mac"), status="adopted",
                                       epoch=self.store.next_epoch())

    def copy_away(self):
        """J1 of §6.11."""
        self.step("copy_away")
        for path in self.vault.root.glob("link-retired-*"):
            path.unlink()                       # an earlier try's
        away = []
        for row in self.deck.accounts():
            if keyring.came_along(row) and self.vault.path(row["id"]).exists():
                record, move = self.vault.get(row["id"]), uuid.uuid4().hex
                self.vault.put("link-retired-" + move, {"record": record, "copied": row["flags"]["copied"]})
                away.append({"move": move, "provider": row["provider"], "identity": row["identity"],
                             "fingerprint": sha(record["login"].encode()), "spent": [sha(b"its older generation")]})
        return away

    def copy_gone(self):
        """J3 of §6.11."""
        self.step("copy_gone")
        for row in filter(keyring.came_along, self.deck.accounts()):
            self.vault.remove(row["id"])
            self.deck.update(row["id"], flags={})

    def after_forget(self):
        """Right after a new link's transaction (§6.11; N60, §0A A19): the moves delete what a Codex delivery that the old
        link's end closed left put away. Here it notes which link the database had then, and how its deliveries stood."""
        self.step("after_forget")
        self.seen = self.store.meta("mac"), {move["id"]: move["state"] for move in self.store.moves()}

    def restart(self):
        """What a restart leaves: the database and the keychain."""
        self.keyring = Keyring(self.folder, keychain=self.keychain_file, hw=self.hw)
        self.counter, self.pairing = NoteCounter(self.keyring, self.store), Pairing(self)
        self.connect(None)

    def name(self):
        return self._name

    def identity(self):
        doc = self.keyring.load()
        return doc and doc.identity

    def next_seq(self):
        return self.counter.next()

    def open_carrier(self, settings, *, group, member, token):
        return Wire(self.relay, settings, group, member, token)

    def connect(self, carrier):
        if self.carrier is not None:
            self.carrier.close()
        self.carrier, self.role = carrier, "standalone" if self.keyring.copied(self.store) else self.store.role()

    def raise_ledger(self):
        self.step("raise_ledger")
        if self.keyring.settled(self.store):
            self.store.bump_ledger()
        self.keyring.record(self.store)
        core.full_sync(self.folder, self.store.ledger())       # the barrier, last before a note, as LinkService's (A27)

    def send_soon(self):
        assert self.keyring.settled(self.store), "Nothing leaves this Mac before the ledger item knows of it (§3.4)."
        self.unsent = True

    def turn(self):
        """One turn of the link thread. True when something came or went."""
        items, before = [], self.relay.version
        if self.unsent and self.carrier is not None:
            self.unsent = False
            for peer in self.store.peers():
                try:
                    self.carrier.put(peer["mac"], "ctl", self.ctl(peer))
                except CarrierError as error:
                    if error.status != 404:             # a peer made up by a test: the relay doesn't know it (§4.10)
                        raise
        try:
            items = self.carrier.fetch(0) if self.carrier is not None else []
        except CarrierError as error:
            self.pairing.carrier_failed(error)
        for item in items:
            try:
                header = crypto.read_header(item.note)
                if item.slot in ("join", "welcome"):
                    self.pairing.receive(header, item.note)
                else:
                    peer = self.store.peer(header.sender)
                    key = crypto.direction_key(self.identity(), peer["x25519"], group=self.store.meta("group"),
                                               sender=header.sender, recipient=header.recipient)
                    header, payload = crypto.open_note(item.note, key=key, verify_key=peer["ed25519"])
                    protocol.check(item.slot, payload)
                    if self.store.accept_seq(header.sender, item.slot, header.seq):
                        self.pairing.on_note(header, payload)
            except (crypto.LinkCryptoError, protocol.ProtocolError) as error:
                self.dropped.append(error)
        self.pairing.tick(self.clock())
        return bool(items) or self.relay.version != before or self.unsent

    def ctl(self, peer):
        """A ctl made of nothing but what pairing left in the database and the keychain."""
        identity, group = self.identity(), self.store.meta("group")
        key = crypto.direction_key(identity, peer["x25519"], group=group, sender=identity.mac, recipient=peer["mac"])
        return crypto.seal_note(identity, key, group=group, recipient=peer["mac"], slot=1, seq=self.next_seq(), payload={
            **protocol.base(mac=identity.mac, name=self._name, app="2.4.0"), "pv_range": [1, 1], "hello": "ab" * 16,
            "hello_echo": None, "floor": self.store.epoch_floor(), "echo": {"ctl": 0, "deck": 0},
            "otk": self.moves.receive_key(), "presence": {"watching": False, "idle_s": None}, "moves": [], "answers": [],
            "holdings": []})

    def view(self):
        return self.pairing.view(self.clock())


def pump(*macs):
    """Turns until nothing moves any more."""
    for _ in range(50):
        if not any([mac.turn() for mac in macs]):
            return
    raise AssertionError("The Macs never come to rest.")


def b64(data):
    return base64.b64encode(data).decode()


def wrong(text, at=0):
    """A code, or a part of one, with the character at `at` wrong."""
    return text[:at] + ("0" if text[at] != "0" else "1") + text[at + 1:]


class LinkTestCase(SyntheticTestCase):
    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        self.keychain = self.paths.temp_root / "link-test.keychain-db"      # never made: FakeSecurity keeps the items
        self.security = FakeSecurity()
        patcher = mock.patch.object(procs, "_popen", self.security.popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.wires, self.macs = [], []
        self.relay = Relay(self.clock, self.wires)
        self.main, self.pro = self.mac("Mac Studio"), self.mac("MacBook Pro")

    def tearDown(self):
        """Whatever happened, no connection is left open but those in use: a forgotten one would go on fetching."""
        used = [mac.carrier for mac in self.macs]
        self.assertEqual([wire.mac for wire in self.wires if not wire.closed and wire not in used], [])
        super().tearDown()

    def clock(self):
        return self.now

    def mac(self, name):
        folder = self.paths.temp_root / f"{name} {len(self.macs)}"
        folder.mkdir()
        mac = Mac(name, self.relay, folder, self.keychain, self.clock)
        self.macs.append(mac)
        self.addCleanup(lambda: mac.deck.close())
        return mac

    def ring_of(self, mac):
        """The Mac's keyring as after a restart: what the keychain itself holds."""
        return Keyring(mac.folder, keychain=self.keychain, hw=mac.hw)

    def refused(self, text, call, *args, **kwargs):
        with self.assertRaises(DeckError) as caught:
            call(*args, **kwargs)
        self.assertIn(text, str(caught.exception))
        return caught.exception

    def to_code(self, *, joiner=None):
        """Both Macs up to the code: (the invite's text, the code the new Mac shows)."""
        joiner = joiner or self.pro
        if self.main.store.role() != "main":
            self.assertEqual(self.main.pairing.setup(RELAY, SETUP), {})
        text = self.main.pairing.invite()["text"]
        self.assertEqual(joiner.pairing.join(text), {"state": "waiting"})
        pump(self.main, joiner)
        return text, joiner.view()["join"]["code"]

    def link(self, joiner=None):
        joiner = joiner or self.pro
        _text, code = self.to_code(joiner=joiner)
        self.assertEqual(self.main.pairing.confirm(code), {"ok": True, "tries_left": 5})
        pump(self.main, joiner)
        self.assertEqual(joiner.role, "linked")

    def save(self, mac, *names, **fields):
        for name in names:
            mac.deck.save_account("codex", name, name, f"{name}@example.test", **fields)

    def moved(self, name, giver, receiver):
        """What a finished move of that account leaves in both databases and both ledger items (§6.3, §6.4)."""
        epoch = giver.store.next_epoch()
        giver.deck.update(giver.deck.find("codex", name)["id"], owner="moved")
        self.save(receiver, name)
        receiver.deck.update(receiver.deck.find("codex", name)["id"], owner="v2")
        receiver.set_epoch(receiver.deck.find("codex", name), epoch)
        for mac in (giver, receiver):
            mac.store.raise_epoch_floor(epoch)
            mac.store.set_account("codex", name, holder=receiver.store.meta("mac"), epoch=epoch,
                                  status="lent" if mac is self.main is giver else "held")
            mac.raise_ledger()

    @staticmethod
    def rows(mac, standing):
        return {mac.deck.account(key)["label"]: what for key, what in standing.rows.items()}

    def links(self, mac):
        """The link rows: {name: (who has it, status, epoch)}."""
        macs = {self.main.store.meta("mac"): "main", self.pro.store.meta("mac"): "pro", None: None}
        return {row["identity"]: (macs.get(row["holder"], "another"), row["status"], row["epoch"])
                for row in mac.store.accounts()}


class PairingTests(LinkTestCase):
    def test_two_macs_pair_and_each_keeps_the_other(self):
        for provider, identity in (("claude_cli", "u-1"), ("codex", "acct-1"), ("claude", "desk")):
            self.pro.deck.save_account(provider, identity, "Work", "work@example.test")
        self.pro.deck.update(self.pro.deck.save_account("codex", "acct-2", "Gone", "gone@example.test"), owner="moved")
        with mock.patch.object(diagnostics, "log") as log, mock.patch.object(crypto, "new_code_secret", lambda: "X4T2"):
            started = time.perf_counter()
            text, code = self.to_code()
            self.assertEqual(self.main.view()["invite"], {"state": "code_needed", "text": None, "expires_at": self.now + 900,
                                                          "tries_left": 5, "joiner": "MacBook Pro"})
            self.assertEqual(self.pro.view()["join"], {"state": "show_code", "code": code, "main": "Mac Studio",
                                                       "text": "Enter this code on Mac Studio"})
            members = self.relay.groups[self.main.store.meta("group")]["members"]
            invite = crypto.decode_invite(text, now=self.now)
            joining, new = self.pro.pairing._joining, self.pro.identity()
            seen = {"nonce_new": joining.nonce, "nonce_main": self.main.pairing._invited.joiner.nonce_main,
                    "invite_token": invite.invite_token, "transcript": crypto.pair_transcript(
                        invite, new_mac=new.mac, new_x25519=new.x25519_public, new_ed25519=new.ed25519_public,
                        commit=crypto.commitment(joining.nonce)), "secret": "X4T2"}
            self.assertEqual(code, crypto.pairing_code(**seen))         # over everything both sides must agree on
            self.assertEqual(joining.proof, crypto.pairing_proof(self.main.identity(), new.x25519_public, **seen))
            self.assertIn(f"invite-{invite.invite_id}", members)
            # The relay is never shown the invite's secret, not even hashed: it could test a guess of nothing else.
            self.assertNotIn(sha(invite.invite_token), str(members))
            self.assertEqual(self.main.pairing.confirm(code.lower().replace("-", " ")), {"ok": True, "tries_left": 5})
            pump(self.main, self.pro)
            # Nothing waits: the work takes well under a second here. A step that waited out a long poll (25 s) shows.
            self.assertLess(time.perf_counter() - started, 10)
        main, pro = self.main.identity(), self.pro.identity()
        of_pro, of_main = self.main.store.peer(pro.mac), self.pro.store.peer(main.mac)
        for row, identity, name, role in ((of_pro, pro, "MacBook Pro", "linked"), (of_main, main, "Mac Studio", "main")):
            self.assertEqual((row["x25519"], row["ed25519"], row["name"], row["role"], row["pv_min"], row["removed"]),
                             (identity.x25519_public, identity.ed25519_public, name, role, 1, None))
        self.assertEqual((of_main["otk"], of_main["heard"], sorted(of_main["seq_in"]), sorted(of_pro["seq_in"])),
                         (self.main.moves.receive_key(), self.now, ["ctl", "welcome"], ["ctl", "join"]))     # its first ctl
        self.assertEqual(sorted(members), sorted([main.mac, pro.mac]))                         # came: no invite now (P8)
        self.assertEqual(members[pro.mac]["sha256"], of_pro["info"]["token_sha256"])
        # A Mac that echoes a higher number than `since` was awake after this one was added: it was sent that ctl then.
        self.assertTrue(0 < of_pro["info"]["since"] < of_main["seq_in"]["ctl"])
        group = self.main.store.meta("group")
        for mac, role in ((self.main, "main"), (self.pro, "linked")):
            meta, doc = mac.store.all_meta(), mac.keyring.load()
            self.assertEqual((meta["group"], meta["role"], meta["main"], meta["carrier"], meta["ledger"], meta["status"]),
                             (group, role, main.mac, RELAY, 2 if role == "main" else 1, "active"))
            self.assertEqual((doc.group, doc.role, doc.carrier, doc.mac), (group, role, RELAY, meta["mac"]))
            self.assertEqual((mac.keyring.load_ledger().ledger, list(mac.keyring.load_ledger().peers)),
                             (meta["ledger"], [peer["mac"] for peer in mac.store.peers()]))
            self.assertEqual(meta["seq_block"], protocol.SEQ_BLOCK)     # a join has used numbers: they are not lost
        # The new Mac's own sign-ins are entered, not yet merged; the one that is frozen asks for a new one.
        self.assertEqual([(row["provider"], row["identity"], row["holder"], row["status"]) for row in self.pro.store.accounts()],
                         [("claude_cli", "u-1", pro.mac, "unmerged"), ("codex", "acct-1", pro.mac, "unmerged"),
                          ("codex", "acct-2", None, "signin")])
        self.assertEqual(set(self.pro.keyring.load_ledger().held), {account_ref("claude_cli", "u-1"),
                                                                    account_ref("codex", "acct-1")})
        self.assertEqual(self.pro.view(), {"invite": None, "join": {
            "state": "done", "code": None, "main": "Mac Studio", "text": "Linked. This Mac now shows Mac Studio’s deck."}})
        self.assertIn("auto_reset", self.pro.pairing.welcomed["settings"])
        self.assertNotIn("link_auto_borrow", self.pro.pairing.welcomed["settings"])              # each Mac's own
        self.assertEqual([[row["message"] for row in mac.deck.events()] for mac in (self.main, self.pro)],
                         [["Linked MacBook Pro."], ["Linked to Mac Studio."]])
        shown = repr((log.call_args_list, self.main.view(), self.pro.view(), self.main.pairing._closing, invite))
        for secret in (text[9:60], code, code.replace("-", ""), "X4T2", main.mac, pro.mac, "MacBook", "Mac Studio"):
            self.assertNotIn(secret, repr(log.call_args_list))
        self.assertNotIn(invite.invite_token.hex(), shown)
        for mac in (self.main, self.pro):               # the secret part is on one screen, and in no file
            files = [path for path in mac.folder.rglob("*") if path.is_file()]
            self.assertTrue(files)
            for path in files:
                self.assertNotIn(b"X4T2", path.read_bytes())
        carrier = self.pro.carrier
        self.pro.pairing.cancel_invite()                # puts the last line away, and nothing else
        self.assertEqual((self.pro.view()["join"], self.pro.carrier, carrier.closed), (None, carrier, False))
        self.refused("already linked", self.pro.pairing.join, text)
        self.refused("is the Main Mac", self.main.pairing.join, text)

    def test_someone_in_the_middle_never_makes_the_codes_match(self):
        """They have the invite and hand the new Mac one with their own keys, then pair with both Macs at once. They see
        every value before they answer, but must commit to theirs first on one side and reveal it first on the other."""
        self.main.pairing.setup(RELAY, SETUP)
        for relayed in (True, False):           # repeating the Main Mac's nonce to the new Mac, or sending their own
            text = self.main.pairing.invite()["text"]
            invite = crypto.decode_invite(text, now=self.now)
            as_main, as_new = crypto.new_identity(), crypto.new_identity()
            swapped = crypto.Invite(**{**vars(invite), "main_mac": as_main.mac, "main_x25519": as_main.x25519_public,
                                       "main_ed25519": as_main.ed25519_public})
            pro = self.mac(f"MacBook {relayed}")
            between = Relay(self.clock, self.wires)
            between.groups[invite.group] = {"admin": as_main.mac, "slots": {}, "members": {f"invite-{invite.invite_id}": {
                "sha256": sha(crypto.invite_relay_token(invite)), "until": float("inf")}}}
            pro.relay = between
            pro.pairing.join(crypto.encode_invite(swapped))
            mine = b"\x42" * 32
            answer = self.play_join(invite, as_new, nonce=mine)                             # their session with the Main
            theirs = base64.b64decode(answer["nonce"])
            self.play_welcome(between, swapped, as_main, pro, nonce=theirs if relayed else mine)     # ... and with the new Mac
            shown = pro.view()["join"]
            self.assertEqual(shown["state"], "show_code")                                   # it can't know
            self.play_join(invite, as_new, nonce=mine, step=2)
            self.assertEqual(self.main.view()["invite"]["state"], "code_needed")
            self.assertEqual(self.main.pairing.confirm(shown["code"]), {"ok": False, "tries_left": 4})
        self.assertEqual(self.main.store.peers(), [])

    def play_join(self, invite, identity, *, nonce, step=1, seq=None, **changes):
        """A join note by hand, put as the invite's member; the welcome's payload that came back, if any."""
        self.seq = seq or getattr(self, "seq", 0) + 1
        payload = {**protocol.base(mac=identity.mac, name="MacBook Pro", app="2.4.0"), "step": step, **(
            {"nonce": b64(nonce)} if step == 2 else {
                "x25519": b64(identity.x25519_public), "ed25519": b64(identity.ed25519_public),
                "token_sha256": sha(b"t" * 32), "commit": crypto.commitment(nonce), "pv_range": [1, 1]}), **changes}
        member = f"invite-{invite.invite_id}"
        wire = Wire(self.relay, invite.carrier, invite.group, member, crypto.invite_relay_token(invite))
        wire.put(invite.main_mac, "join", crypto.seal_note(identity, crypto.join_key(invite, identity.mac), group=invite.group,
                                                           recipient=invite.main_mac, slot=3, seq=self.seq, payload=payload))
        self.main.turn()
        try:
            welcomes = [item.note for item in wire.fetch(0)]
        except CarrierError:                    # the invite is burned
            return None
        finally:
            wire.close()
        for note in welcomes:
            if crypto.read_header(note).recipient == identity.mac:
                key = crypto.direction_key(identity, invite.main_x25519, group=invite.group, sender=invite.main_mac,
                                           recipient=identity.mac)
                return crypto.open_note(note, key=key, verify_key=invite.main_ed25519)[1]

    def play_welcome(self, relay, invite, identity, joiner, *, nonce=b"", seq=None, payload=None):
        """A welcome note by hand, from `identity` as the invite's Main Mac."""
        self.seq = seq or getattr(self, "seq", 0) + 1
        new = joiner.identity()
        key = crypto.direction_key(identity, new.x25519_public, group=invite.group, sender=identity.mac, recipient=new.mac)
        note = crypto.seal_note(identity, key, group=invite.group, recipient=new.mac, slot=4, seq=self.seq, payload={
            **protocol.base(mac=identity.mac, name="Mac Studio", app="2.4.0"),
            **(payload or {"step": 1, "nonce": b64(nonce)})})
        relay.version += 1
        relay.groups[invite.group]["slots"][identity.mac, f"invite-{invite.invite_id}", "welcome"] = (relay.version, note)
        joiner.turn()

    def answer(self, identity, proof, **info):
        """The payload of welcome step 2 from `identity`. `proof`: bytes, or whatever is put in its place."""
        return {"step": 2, "settings": {}, "otk": self.main.moves.receive_key(), "return_minutes": 30,
                "proof": b64(proof) if isinstance(proof, bytes) else proof, "main": {
                    "mac": identity.mac, "name": "Mac Studio", "pv_range": [1, 1], "app": "2.4.0",
                    "x25519": b64(identity.x25519_public), "ed25519": b64(identity.ed25519_public), **info}}

    def not_linked(self, mac):
        """`mac` is as it was before its join: nothing written, nothing open, nothing taken over from the other side."""
        self.assertEqual((mac.role, mac.store.role(), mac.store.peers(), mac.store.accounts(), mac.carrier),
                         ("standalone", "standalone", [], [], None))
        self.assertEqual((mac.keyring.check(mac.store).data, mac.pairing.welcomed, mac.deck.events()), ("none", None, []))

    def test_a_swapped_invite_no_longer_links_the_new_mac(self):
        """Somebody puts their own invite in the place of the Main Mac's and answers the new Mac themselves. They know
        all of that join but the secret part of the code, which only the new Mac's screen shows. With it they get in,
        so it is all that stands between."""
        self.main.pairing.setup(RELAY, SETUP)
        self.main.pairing.invite()                                  # the real one, which never arrives
        self.pro.deck.save_account("codex", "acct-1", "Work", "work@example.test")
        thief = self.mac("Mac Studio")                              # calls itself like the Main Mac
        thief.pairing.setup(RELAY, SETUP)
        for knows in (False, True):
            with mock.patch.object(crypto, "seal_note", wraps=crypto.seal_note) as sealed:
                self.pro.pairing.join(thief.pairing.invite()["text"])
                pump(self.main, thief, self.pro)
                joining, new, code = self.pro.pairing._joining, self.pro.identity(), self.pro.view()["join"]["code"]
                secret = code[5:] if knows else wrong(code[5:])
                thief.pairing._link(thief.pairing._invited, thief.carrier, secret)      # no code was typed anywhere
                pump(self.main, thief, self.pro)
            sent = [call.kwargs["payload"] for call in sealed.call_args_list if call.args[0].mac == new.mac]
            base = protocol.base(mac=new.mac, name="MacBook Pro", app=pairing.__version__)
            self.assertEqual(sent[:2], [                            # none of it comes from the part it keeps to itself
                {**base, "step": 1, "x25519": b64(new.x25519_public), "ed25519": b64(new.ed25519_public),
                 "commit": crypto.commitment(joining.nonce), "token_sha256": sha(joining.relay_token), "pv_range": [1, 1]},
                {**base, "step": 2, "nonce": b64(joining.nonce)}])
            if knows:
                self.assertEqual((self.pro.role, self.pro.store.meta("main")), ("linked", thief.identity().mac))
                continue
            self.assertEqual(len(sent), 2)                          # ... and it sent nothing else
            self.assertEqual(self.pro.view()["join"], {
                "state": "failed", "code": None, "main": "Mac Studio",
                "text": "This Mac was not linked. The Mac that answered doesn’t know the code shown here, so the invite "
                        "is not from your Main Mac. Nothing about your accounts was sent. Make a new invite there and "
                        "send it another way."})
            self.not_linked(self.pro)
            self.assertEqual(self.main.view()["invite"]["state"], "waiting")
            self.refused("If it shows a code and this stays so", self.main.pairing.confirm, code)
        self.assertEqual(self.main.store.peers(), [])

    def test_the_new_mac_looks_at_one_answer(self):
        """The part that protects it is 20 bits: whoever could send a second proof would go on until one fits."""
        def receive(proof):
            joining, main = self.pro.pairing._joining, self.main.identity()
            self.seq = max(joining.seq, getattr(self, "seq", 0)) + 1
            note = crypto.seal_note(main, joining.welcome_key, group=joining.invite.group, recipient=joining.identity.mac,
                                    slot=4, seq=self.seq, payload={
                                        **protocol.base(mac=main.mac, name="Mac Studio", app="2.4.0"),
                                        **self.answer(main, proof)})
            return self.pro.pairing.receive(crypto.read_header(note), note)

        self.to_code()
        right = self.pro.pairing._joining.proof
        self.assertTrue(receive(bytes(32)))
        self.assertFalse(receive(right))
        self.not_linked(self.pro)
        self.to_code()
        with self.pro.pairing._acting:          # the right one came, an action is running: what comes after it ...
            self.assertTrue(receive(self.pro.pairing._joining.proof))
            receive(bytes(32))
        self.pro.pairing.tick(self.now)         # ... changes nothing
        self.assertEqual((self.pro.role, self.pro.view()["join"]["state"]), ("linked", "done"))

    def test_an_answer_without_the_right_proof_ends_the_join(self):
        """At once, whatever is there in its place, so that the owner is told instead of waiting."""
        def answered(put):
            self.to_code()
            joining, main = self.pro.pairing._joining, self.main.identity()
            self.seq, answer = joining.seq, self.answer(main, None)
            answer["proof"] = put(joining.proof)
            self.play_welcome(self.relay, joining.invite, main, self.pro, payload={
                key: value for key, value in answer.items() if value != "nothing"})
            self.assertIsNone(joining.welcome)
            return self.pro.view()["join"]

        for put in (lambda proof: "nothing", lambda proof: None, lambda proof: "no proof!", lambda proof: "\ud800",
                    lambda proof: b64(proof)[:-4], lambda proof: b64(proof[:31]), lambda proof: b64(proof + b"x")):
            self.assertIn("doesn’t know the code", answered(put)["text"])
            self.not_linked(self.pro)
        for odd in ("", 5, True, ["x"], {"x": 1}):      # the check of every note may drop these: then nothing happens
            self.assertIn(answered(lambda proof: odd)["state"], ("failed", "show_code"))
            self.assertEqual((self.pro.role, self.pro.store.role()), ("standalone", "standalone"))

    def test_a_proof_fits_one_join_only(self):
        """The same invite, answered by the same Mac with the same nonce, and even the same secret part: the new Mac's
        own keys and nonce are new, so what proved the one join proves nothing in the next."""
        self.main.pairing.setup(RELAY, SETUP)
        text, main, proofs = self.main.pairing.invite()["text"], self.main.identity(), []
        with mock.patch.object(crypto, "new_code_secret", lambda: "X4T2"):
            for _ in range(2):
                self.pro.pairing.join(text)
                joining = self.pro.pairing._joining
                self.play_welcome(self.relay, joining.invite, main, self.pro, nonce=b"\1" * 32)
                self.assertEqual(self.pro.view()["join"]["code"][5:], "X4T2")
                proofs.append(joining.proof)
                if len(proofs) == 1:
                    self.pro.pairing.cancel_invite()
        self.play_welcome(self.relay, joining.invite, main, self.pro, payload=self.answer(main, proofs[0]))
        self.assertIn("doesn’t know the code", self.pro.view()["join"]["text"])
        self.not_linked(self.pro)

    def test_one_wrong_character_anywhere_uses_a_try_and_tells_nothing(self):
        for part in ((0, 1, 2, 3), (5, 6, 7, 8)):               # the checked part, the secret one
            _text, code = self.to_code()
            version, told = self.relay.version, set()
            for left, at in zip((4, 3, 2, 1), part, strict=True):
                with mock.patch.object(diagnostics, "log") as log:
                    self.assertEqual(self.main.pairing.confirm(wrong(code, at)), {"ok": False, "tries_left": left})
                told.add(repr(log.call_args_list).replace(f"tries={left}", ""))
                pump(self.main, self.pro)
            self.assertEqual((len(told), self.relay.version), (1, version))         # and nobody is sent anything
            self.assertEqual((self.main.store.peers(), self.pro.view()["join"]["code"]), ([], code))
        self.assertEqual(self.main.pairing.confirm(code), {"ok": True, "tries_left": 1})
        pump(self.main, self.pro)
        self.assertEqual(self.pro.role, "linked")

    def test_an_invite_changed_on_its_way_never_passes_the_code(self):
        """Not its keys, which would be somebody else's invite: only where the notes go, until when, and the versions."""
        self.main.pairing.setup(RELAY, SETUP)
        for changed in ({"carrier": {"kind": "relay", "url": "https://elsewhere.example.test"}},
                        {"expires": self.now + protocol.INVITE_TTL + 1}, {"pv": (1, 2)}):
            with self.subTest(changed):
                invite = crypto.decode_invite(self.main.pairing.invite()["text"], now=self.now)
                self.pro.pairing.join(crypto.encode_invite(replace(invite, **changed)))     # its checksum is right
                pump(self.main, self.pro)
                code = self.pro.view()["join"]["code"]
                for left in (4, 3, 2, 1, 0):
                    self.assertEqual(self.main.pairing.confirm(code), {"ok": False, "tries_left": left})
                self.refused("as it was shown, the invite was changed on its way", self.main.pairing.confirm, code)
                pump(self.main, self.pro)
                self.assertIn("closed this invite", self.pro.view()["join"]["text"])
                self.not_linked(self.pro)
        self.assertEqual(self.main.store.peers(), [])

    def test_each_mac_takes_the_others_nonce_exactly_once(self):
        """Whoever could commit again, or answer again, after seeing the other side's nonce could search for a match."""
        self.main.pairing.setup(RELAY, SETUP)
        invite = crypto.decode_invite(self.main.pairing.invite()["text"], now=self.now)
        first, other = crypto.new_identity(), crypto.new_identity()
        answer = self.play_join(invite, first, nonce=b"\1" * 32)
        for again in (first, other):            # with another commitment, as the same Mac or as another one
            self.assertIn(self.play_join(invite, again, nonce=b"\2" * 32), (None, answer))
        self.play_join(invite, first, nonce=b"\2" * 32, step=2)             # the nonce of the second commitment
        self.assertEqual(self.main.view()["invite"]["state"], "burned")
        self.assertNotIn(f"invite-{invite.invite_id}", self.relay.groups[invite.group]["members"])

        invite = crypto.decode_invite(self.main.pairing.invite()["text"], now=self.now)
        self.assertNotEqual(self.play_join(invite, first, nonce=b"\1" * 32)["nonce"], answer["nonce"])
        self.play_join(invite, other, nonce=b"\1" * 32, step=2)             # another Mac can't reveal for the first
        self.play_join(invite, first, nonce=b"\1" * 32, step=2, seq=self.seq - 1)       # nor can a repeated number
        self.assertEqual(self.main.view()["invite"]["state"], "waiting")
        self.play_join(invite, first, nonce=b"\1" * 32, step=2)
        self.assertEqual(self.main.view()["invite"]["state"], "code_needed")

        _text, code = self.to_code()
        joining, main = self.pro.pairing._joining, self.main.identity()
        self.seq = joining.seq
        self.play_welcome(self.relay, joining.invite, main, self.pro, nonce=b"\3" * 32)
        self.assertEqual(self.pro.view()["join"]["code"], code)
        stranger = crypto.new_identity()
        welcome = self.answer(main, joining.proof, x25519=b64(stranger.x25519_public))
        self.play_welcome(self.relay, joining.invite, main, self.pro, payload=welcome, seq=joining.seq)     # an old number
        self.assertEqual(self.pro.view()["join"]["state"], "show_code")
        self.play_welcome(self.relay, joining.invite, main, self.pro, payload=welcome, seq=joining.seq + 1)
        self.assertEqual((self.pro.view()["join"]["state"], self.pro.store.role(), self.pro.carrier),
                         ("failed", "standalone", None))                    # other keys than the invite's: not linked
        self.assertIn("doesn’t fit the invite", self.pro.view()["join"]["text"])
        self.assertEqual(self.pro.pairing.join(crypto.encode_invite(joining.invite)), {"state": "waiting"})
        self.assertNotIn(self.pro.pairing._joining.nonce, (joining.nonce, bytes(32)))       # a new try, with new secrets

    def test_the_welcome_names_the_main_mac_of_the_invite(self):
        """The Main Mac's id and both its keys in the welcome are the invite's, each of them (§4.7; §0A A18 point 9): the
        proof says that the answer knows the code, the invite says who the Main Mac is. Another id or key ends the join,
        as one that doesn't fit, and its keys go. The same answer with the invite's keys links."""
        self.main.pairing.setup(RELAY, SETUP)
        main, stranger = self.main.identity(), crypto.new_identity()
        for field, value in (("mac", stranger.mac), ("x25519", b64(stranger.x25519_public)),
                             ("ed25519", b64(stranger.ed25519_public)), (None, None)):
            with self.subTest(field=field):
                _text, _code = self.to_code()
                joining = self.pro.pairing._joining
                welcome = self.answer(main, joining.proof, **({field: value} if field else {}))
                self.play_welcome(self.relay, joining.invite, main, self.pro, payload=welcome, seq=joining.seq + 1)
                if field is None:
                    self.assertEqual((self.pro.view()["join"]["state"], self.pro.store.role()), ("done", "linked"))
                    continue
                self.assertEqual((self.pro.view()["join"]["state"], self.pro.store.role(), self.pro.carrier),
                                 ("failed", "standalone", None))
                self.assertEqual(self.pro.view()["join"]["text"], pairing.MISMATCH.format(main="Mac Studio"))
                self.assertIsNone(self.ring_of(self.pro).load())

    def test_a_note_that_does_not_fit_changes_nothing(self):
        self.main.pairing.setup(RELAY, SETUP)
        invite = crypto.decode_invite(self.main.pairing.invite()["text"], now=self.now)
        new, other, nonce = crypto.new_identity(), crypto.new_identity(), b"\1" * 32
        known = crypto.new_identity()
        self.main.store.add_peer(known.mac, name="Old", role="linked", x25519=known.x25519_public,
                                 ed25519=known.ed25519_public, pv_min=1, pv_max=1)
        for who, changes in ((new, {"step": 2}),                            # shows a nonce it never committed to
                             (new, {"mac": other.mac}), (new, {"ed25519": b64(other.ed25519_public)}),
                             (new, {"x25519": b64(bytes(32))}), (new, {"pv_range": [2, 3]}), (new, {"commit": None}),
                             (known, {}), (crypto.Identity(invite.main_mac, new.x25519, new.ed25519), {})):
            with self.subTest(changes):
                self.assertIsNone(self.play_join(invite, who, nonce=nonce, **changes))
                self.assertEqual(self.main.view()["invite"], {"state": "waiting", "text": pairing.NO_CODE_YET,
                                                              "expires_at": invite.expires, "tries_left": 5, "joiner": None})
        self.main.store.remove_peer(known.mac)
        self.assertIsNone(self.play_join(invite, known, nonce=nonce))
        self.assertEqual(len(self.main.store.peers(removed=True)), 1)

        def header(**changes):
            return SimpleNamespace(**{"slot": 3, "group": invite.group, "sender": new.mac, "recipient": invite.main_mac,
                                      "seq": 999, **changes})

        wrong = ({"slot": 1}, {"slot": 2}, {"slot": 9}, {"group": "99" * 16}, {"recipient": other.mac})
        main, reveal = self.main.pairing, {"step": 2, "nonce": b64(nonce)}
        self.assertIsNotNone(main.keys(header(sender=other.mac)))                   # any Mac with the invite, ...
        self.assertIsNotNone(self.play_join(invite, new, nonce=nonce))
        self.assertIsNotNone(main.keys(header()))
        for changes in (*wrong, {"slot": 4}, {"sender": other.mac}):                # ... until one has taken it
            self.assertIsNone(main.keys(header(**changes)), changes)
        main.on_note(header(sender=other.mac), reveal)
        main.on_note(header(seq=self.seq), reveal)
        self.assertEqual(main.view(self.now)["invite"]["state"], "waiting")
        main.on_note(header(), reveal)
        self.assertEqual(main.view(self.now)["invite"]["state"], "code_needed")
        self.assertIsNone(main.keys(header()))                                      # no join note is expected any more

        self.pro.pairing.join(main.invite()["text"])
        joining, pro, identity = self.pro.pairing._joining, self.pro.pairing, self.main.identity()
        for payload in (self.answer(identity, b""), {"step": 1, "nonce": b64(nonce), "mac": other.mac}):
            self.play_welcome(self.relay, joining.invite, identity, self.pro, payload=payload)
            self.assertEqual((self.pro.store.role(), joining.welcome, joining.code), ("standalone", None, None))
        welcome = {"slot": 4, "group": joining.invite.group, "sender": identity.mac, "recipient": joining.identity.mac}
        self.assertIsNotNone(pro.keys(header(**welcome)))
        for changes in (*wrong, {"slot": 3}, {"sender": other.mac}):
            self.assertIsNone(pro.keys(header(**{**welcome, **changes})), changes)
        self.now += 3600
        self.pro.turn()
        self.assertEqual(pro.view(self.now)["join"]["state"], "failed")
        self.assertIsNone(pro.keys(header(**welcome)))

    def test_five_wrong_codes_burn_the_invite(self):
        _text, code = self.to_code()
        wrong = "0000-0000" if code != "0000-0000" else "1111-1111"
        for typed in ("", "ABC", code + "0", "UUUU-UUUU", None):
            self.refused("8 characters", self.main.pairing.confirm, typed)         # no code at all: uses no try
        for left in (4, 3, 2, 1, 0):
            self.assertEqual(self.main.pairing.confirm(wrong), {"ok": False, "tries_left": left})
        self.assertEqual(self.main.view()["invite"]["state"], "burned")
        self.refused("Too many wrong codes. Make a new invite on Mac Studio.", self.main.pairing.confirm, code)
        self.assertEqual(self.main.store.peers(), [])
        self.assertEqual(list(self.relay.groups[self.main.store.meta("group")]["members"]), [self.main.identity().mac])
        with mock.patch.object(Wire, "remove_member") as removed:
            pump(self.main, self.main)
        self.assertEqual(removed.call_count, 0)         # the relay was told once
        pump(self.pro)
        self.assertEqual(self.pro.view()["join"], {"state": "failed", "code": None, "main": "Mac Studio",
                                                   "text": "Mac Studio closed this invite. Make a new one there."})
        self.assertEqual((self.pro.carrier, self.pro.role), (None, "standalone"))
        self.link()                             # a new invite works
        self.assertEqual(len(self.main.store.peers(removed=True)), 1)

    def test_an_invite_is_good_for_one_join_and_fifteen_minutes(self):
        air, (text, code) = self.mac("MacBook Air"), self.to_code()
        air.pairing.join(text)                  # the same invite on another Mac: it never gets a code
        pump(self.main, air)
        self.assertEqual((air.view()["join"]["state"], self.main.view()["invite"]["joiner"]), ("waiting", "MacBook Pro"))
        self.now += 900
        self.refused("This invite has expired. Make a new one on Mac Studio.", self.main.pairing.confirm, code)
        self.refused("This invite has expired", self.mac("Other").pairing.join, text)
        self.assertEqual((self.main.view()["invite"]["state"], self.pro.view()["join"]["state"]), ("expired", "waiting"))
        members = self.relay.groups[self.main.store.meta("group")]["members"]
        self.assertEqual(len(members), 2)
        self.main.turn()
        self.assertEqual(len(members), 1)       # nobody can use it any more, so the relay need not know it
        self.now += pairing.INVITE_GRACE
        pump(self.main, self.pro, air)
        self.assertEqual([mac.view()["join"]["text"] for mac in (self.pro, air)], [
            "This invite has expired. Make a new one on Mac Studio.", "This invite has expired. Make a new one on the Main Mac."])
        self.assertEqual([mac.store.role() for mac in (self.pro, air)], ["standalone", "standalone"])

        text = self.main.pairing.invite()["text"]                       # a restart forgets the open invite
        self.main.restart()
        self.main.connect(self.main.open_carrier(RELAY, group=self.main.store.meta("group"), member=self.main.identity().mac,
                                                 token=self.main.keyring.load().relay_token))
        self.pro.pairing.join(text)
        pump(self.main, self.pro)
        self.assertEqual((self.main.view()["invite"], self.pro.view()["join"]["state"]), (None, "waiting"))
        self.refused("Make an invite first", self.main.pairing.confirm, code)
        self.pro.pairing.cancel_invite()
        self.assertEqual((self.pro.view()["join"], self.pro.carrier), (None, None))
        old, new = self.main.pairing.invite()["text"], self.main.pairing.invite()["text"]       # the newest one counts
        self.refused("closed this invite", self.pro.pairing.join, old)
        self.pro.pairing.join(new)
        self.main.pairing.cancel_invite()
        pump(self.main, self.pro)
        self.assertEqual((self.main.view()["invite"], self.pro.view()["join"]["state"]), (None, "failed"))

    def test_who_may_set_up_invite_and_join(self):
        pairing_ = self.main.pairing
        self.refused("Set up linking", pairing_.invite)
        for carrier, token, text in ((None, SETUP, "Choose your relay"), ({"kind": "memory"}, SETUP, "Choose your relay"),
                                     ({"kind": "relay", "url": "http://relay.example.test"}, SETUP, "isn’t a relay address"),
                                     (RELAY, " ", "Paste the setup token"), (RELAY, "wrong", "didn’t accept this setup"),
                                     ({"kind": "folder", "path": "relative"}, None, "folder that exists"),
                                     ({"kind": "folder", "path": "."}, None, "folder that exists"),
                                     ({"kind": "folder", "path": "~nobody-here/x"}, None, "folder that exists")):
            self.refused(text, pairing_.setup, carrier, token)
            self.assertEqual((self.main.store.all_meta(), self.security.items, self.relay.groups), ({}, {}, {}))
        self.main.engine.owns_login = self.pro.engine.owns_login = False
        for call in (lambda: pairing_.setup(RELAY, SETUP), pairing_.invite, lambda: pairing_.confirm("ABCD-EFGH"),
                     lambda: self.pro.pairing.join("AD2LINK1-")):
            self.assertEqual(self.refused("Another AccountDeck 2", call).code, "read_only")
        self.main.engine.owns_login = self.pro.engine.owns_login = True
        pairing_.setup(RELAY, SETUP)
        self.refused("already set up", pairing_.setup, RELAY, SETUP)
        invite = crypto.decode_invite(pairing_.invite()["text"], now=self.now)
        newer = crypto.encode_invite(crypto.Invite(**{**vars(invite), "pv": (2, 3)}))
        self.refused("Update AccountDeck on this Mac", self.pro.pairing.join, newer)
        self.assertNotIn(self.pro.keyring.account, str(self.security.items))         # nothing was written for it

        self.pro.pairing.join(pairing_.invite()["text"])
        self.assertEqual(self.refused("joining another Mac", self.pro.pairing.setup, RELAY, SETUP).code, "busy")
        carrier = self.main.carrier
        with mock.patch.object(self.main, "carrier", None):
            self.refused("Can’t reach the relay", pairing_.invite)
        with mock.patch.object(Wire, "remove_member", side_effect=CarrierError("unreachable")):
            pairing_.invite()
            self.refused("still holds two earlier invites", pairing_.invite)
        self.assertIs(self.main.carrier, carrier)
        for down, text, code in (("rate_limited", "The relay is busy", "rate_limited"), ("auth", "Set up the relay again", "network"),
                                 ("gone", "Set up the relay again", "network"), ("protocol", "doesn’t expect", "network")):
            self.relay.down = down
            self.assertEqual(self.refused(text, pairing_.invite).code, code)
        self.relay.down = None
        for n in range(protocol.MAX_LINKED):
            peer = crypto.new_identity()
            self.main.store.add_peer(peer.mac, name="Mac", role="linked", x25519=peer.x25519_public,
                                     ed25519=peer.ed25519_public, pv_min=1, pv_max=1)
        self.refused("Remove one first", pairing_.invite)

    def test_what_another_mac_says_of_itself_is_cut_to_size(self):
        self.assertEqual(pairing.clean_name(" A‮b\n\x07c  d" + "e" * 99), "A b c d" + "e" * 53)
        self.assertEqual((pairing.clean_name("\n"), pairing.clean_name("", "?")), ("Another Mac", "?"))
        self.main._name = self.pro._name = "Büro\n" + "x" * 500
        with mock.patch.object(pairing, "__version__", "\x07" * 500 + "v" * 500):
            self.link()
        # Named as the Main Mac is, the new Mac gets a number there, within the same 60 characters (S7).
        for mac, name in ((self.main, "Büro " + "x" * 53 + " 2"), (self.pro, "Büro " + "x" * 55)):
            peer = mac.store.peers()[0]
            self.assertEqual((peer["name"], peer["app"]), (name, "v" * 60))

    def test_a_data_folder_put_back_does_not_start_a_second_link(self):
        """Put back from before the link, it says this Mac was never linked. The keychain knows better."""
        just_set_up = self.mac("Mac mini")
        copies = [(mac, mac.copied()) for mac in (just_set_up, self.pro)]
        just_set_up.pairing.setup(RELAY, SETUP)
        self.link()
        text, items = self.main.pairing.invite()["text"], dict(self.security.items)
        for mac, copy in copies:
            self.assertEqual(mac.put_back(copy).data, "restored")
            for call in (lambda: mac.pairing.join(text), lambda: mac.pairing.setup(RELAY, SETUP)):
                self.assertEqual(self.refused("restored from a copy", call).code, "recovery")
        self.assertEqual(self.security.items, items)

    def test_a_shared_folder_is_found_on_the_new_mac(self):
        here, there = self.paths.temp_root / "iCloud here", self.paths.temp_root / "iCloud there"
        here.mkdir()
        self.main.pairing.setup({"kind": "folder", "path": str(here)}, None)
        there.symlink_to(here)
        text, name = self.main.pairing.invite()["text"], crypto.link_folder(self.main.store.meta("group"))
        self.assertEqual(self.refused(f"the shared folder “{name}”", self.pro.pairing.join, text).code, "not_found")
        for wrong in (self.paths.temp_root, "relative", self.paths.temp_root / "none"):
            self.assertEqual(self.refused("", self.pro.pairing.join, text, folder=str(wrong)).code, "not_found")
        for folder in (there / name, there):    # its own folder inside the shared one is taken for the shared one
            self.assertEqual(self.pro.pairing.join(text, folder=str(folder)), {"state": "waiting"})
            self.assertEqual(self.pro.pairing._joining.settings, {"kind": "folder", "path": str(there)})
            text = self.main.pairing.invite()["text"]
        self.pro.pairing.join(text, folder=str(there))
        pump(self.main, self.pro)
        self.main.pairing.confirm(self.pro.view()["join"]["code"])
        pump(self.main, self.pro)
        self.assertEqual((self.pro.role, self.pro.store.meta("carrier"), self.pro.keyring.load().relay_token),
                         ("linked", {"kind": "folder", "path": str(there)}, None))
        self.refused("shared folder", self.main.pairing.relay_again, SETUP)
        self.relay.down = "protocol"            # its link.json is damaged, say: nobody is told about a relay
        self.refused("Can’t use the shared folder", self.main.pairing.invite)

    def test_a_set_up_that_fails_leaves_nothing(self):
        """... but the numbers it has used: nothing ever takes the ledger item away again."""
        locked = KeychainError("locked", "locked")
        for owner, name, error, meta in ((keychain, "set", locked, {}),
                                         (Wire, "create_group", CarrierError("protocol", status=500), {}),
                                         (LinkStore, "set_meta", sqlite3.OperationalError("disk full"), {}),
                                         (keychain, "set_bytes", locked, {"ledger": 1}),
                                         (Keyring, "record", locked, {"ledger": 3})):
            with self.subTest(name):
                with mock.patch.object(owner, name, side_effect=error), self.assertRaises((DeckError, sqlite3.Error)):
                    self.main.pairing.setup(RELAY, SETUP)
                self.main.restart()
                standing = self.main.keyring.check(self.main.store)
                self.assertEqual((standing.keys, standing.data, standing.doc), ("none", "none", None))
                self.assertEqual((self.main.store.all_meta(), self.relay.groups, self.main.carrier), (meta, {}, None))
                self.assertEqual(self.main.keyring.load_ledger(), LedgerDoc(mock.ANY, ledger=3, hw=self.main.hw) if (
                    owner is Keyring) else None)
        self.assertEqual([wire for wire in self.wires if not wire.closed], [])
        self.link()

    def test_a_step_that_fails_is_finished_later_or_leaves_nothing(self):
        down = mock.patch.object(Wire, "put", side_effect=CarrierError("unreachable"))
        self.save(self.pro, "Mine")
        self.main.pairing.setup(RELAY, SETUP)
        self.pro.pairing.join(self.main.pairing.invite()["text"])
        text = self.main.pairing.invite()["text"]
        self.relay.down = "unreachable"
        self.refused("Can’t reach the relay", self.pro.pairing.join, text)
        self.assertEqual((self.pro.view()["join"], self.pro.carrier), (None, None))     # nor does the one before go on
        self.relay.down = None
        self.pro.pairing.join(text)
        with down:
            self.main.turn()                    # takes the join, can't answer
        put = Wire.put

        def unconfirmed(*args):
            put(*args)
            raise CarrierError("unreachable")
        with mock.patch.object(Wire, "put", unconfirmed):
            self.main.turn()                    # the answer gets there, but not the relay's word of it
        self.assertIsNotNone(self.main.pairing._invited.owed)
        with down:
            self.pro.turn()                     # has the answer, can't show its nonce: so the code is no use yet
            self.assertEqual(self.pro.view()["join"], {"state": "waiting", "code": None, "main": "Mac Studio",
                                                       "text": "Waiting for Mac Studio…"})
        self.assertFalse(self.pro.pairing.carrier_failed(CarrierError("unreachable")))          # no reason to give up
        self.pro.turn()
        self.assertEqual(self.pro.view()["join"]["state"], "show_code")
        with mock.patch.object(Wire, "put") as again:
            self.main.turn()                    # so it did: the answer is not sent again, perhaps over the next step
        self.assertEqual((again.call_count, self.main.view()["invite"]["state"]), (0, "code_needed"))
        code = self.pro.view()["join"]["code"]

        self.security.answer = 36               # the keychain is locked: the right code can be typed again
        self.refused("keychain is locked", self.main.pairing.confirm, code)
        self.assertEqual(self.main.view()["invite"]["tries_left"], 5)
        self.assertFalse(self.main.keyring.settled(self.main.store))
        pump(self.main, self.pro)
        self.assertEqual(self.pro.view()["join"]["state"], "show_code")             # told nothing yet
        self.security.answer = None
        with down:
            self.assertTrue(self.main.pairing.confirm(code)["ok"])                  # the welcome follows by itself
        self.assertTrue(self.main.keyring.settled(self.main.store))
        self.main.turn()
        with self.pro.pairing._acting:          # an action is running on the new Mac: its link thread never waits for it
            self.pro.turn()
        self.assertEqual(self.pro.store.role(), "standalone")
        self.security.answer = 36               # locked on the new Mac now: it says so and goes on by itself
        pump(self.pro)
        join = self.pro.view()["join"]
        self.assertEqual((join["state"], "keychain is locked" in join["text"]), ("waiting", True))
        self.assertFalse(self.pro.pairing.carrier_failed(CarrierError("auth", status=401)))         # it was let in
        self.now += 3600
        self.security.answer = None
        with mock.patch.object(keychain, "set_bytes", side_effect=KeychainError("locked", "locked")):
            self.pro.turn()
        self.refused("already linked", self.pro.pairing.cancel_invite)              # the link is made, if not finished
        self.pro.turn()
        pump(self.main, self.pro)
        self.assertEqual((self.pro.role, self.pro.view()["join"]["state"]), ("linked", "done"))
        self.assertEqual((self.links(self.pro), self.pro.store.ledger()), ({"Mine": ("pro", "unmerged", 0)}, 1))    # made once
        self.assertEqual(len(self.main.store.peer(self.pro.identity().mac)["seq_in"]), 2)

    def test_a_join_ends_by_itself_also_without_a_relay(self):
        self.main.pairing.setup(RELAY, SETUP)
        self.pro.pairing.join(self.main.pairing.invite()["text"])
        self.relay.down = "unreachable"
        self.now += protocol.INVITE_TTL + pairing.INVITE_GRACE
        self.pro.turn()
        self.assertEqual((self.pro.view()["join"]["state"], self.pro.carrier), ("failed", None))

    def test_a_mac_that_slept_through_its_welcome_links_again(self):
        """The code was typed, the MacBook was closed: the Main Mac has a Mac that never came. The next try takes its
        place, also when the owner has removed it."""
        self.main.pairing.setup(RELAY, SETUP)
        self.main.store.add_peer("99" * 16, name="iMac", role="linked", x25519=b"\1" * 32, ed25519=b"\2" * 32, pv_min=1,
                                 pv_max=1)                      # never heard either, but another Mac: it stays
        fails = mock.patch.object(Wire, "remove_member", side_effect=CarrierError("unreachable"))
        for mac, removed, told in ((self.pro, False, True), (self.mac("MacBook Air"), True, False),
                                   (self.mac("Mac Pro"), False, False)):
            _text, code = self.to_code(joiner=mac)
            self.main.pairing.confirm(code)
            ghost, others = mac.identity().mac, len(self.main.store.peers()) - 1
            self.now += protocol.INVITE_TTL + pairing.INVITE_GRACE
            pump(self.main, mac)
            self.assertEqual((mac.view()["join"]["state"], self.main.pairing._closing), ("failed", []))
            if removed:
                self.main.store.remove_peer(ghost)
            if not removed and not told:
                _text, code = self.to_code(joiner=mac)
                with fails:                                     # the relay is gone just then, and the keychain locked
                    with mock.patch.object(keychain, "set_bytes", side_effect=KeychainError("locked", "locked")):
                        self.refused("locked", self.main.pairing.confirm, code)
                    self.main.pairing.confirm(code)
                pump(self.main, mac)
            else:
                self.link(mac)
            self.assertEqual([peer["mac"] for peer in self.main.store.peers()][others:], [mac.identity().mac])
            members = self.relay.groups[self.main.store.meta("group")]["members"]
            self.assertIn(mac.identity().mac, members)
            # Only once the relay has let it go does its row say so: until then it is still deleted there (§6.9 M4).
            info = self.main.store.peer(ghost)["info"]
            self.assertEqual((ghost in members, info.get("gone")), (not told, self.now if told else None))
            self.assertEqual({"token_sha256", "since"} - set(info), set())      # added to what its row says
        self.assertEqual([row["message"] for row in self.main.deck.events() if "anew" in row["message"]], [
            f"{name} was linked anew. Its earlier entry was removed." for name in ("Mac Pro", "MacBook Pro")])     # once each
        twin = self.mac("MacBook Pro")                          # another Mac of the same name, when the first was heard
        self.link(twin)
        self.assertEqual([peer["name"] for peer in self.main.store.peers()],
                         ["iMac", "MacBook Pro", "MacBook Air", "Mac Pro", "MacBook Pro 2"])        # told apart (S7)

        # Again at once, before the first invite is over: that one's member goes, as the relay takes only two.
        last = self.mac("Mac mini")
        _text, code = self.to_code(joiner=last)
        self.main.pairing.confirm(code)
        last.pairing.cancel_invite()
        self.link(last)
        self.assertEqual(self.main.pairing._closing, [])
        self.assertEqual([name for name in members if name.startswith("invite-")], [])

    def test_two_macs_are_linked_at_once(self):
        """The second invite is made while the first Mac is still on its way in, which takes a minute longer than its
        invite was good for."""
        air = self.mac("MacBook Air")
        _text, code = self.to_code()
        self.now += protocol.INVITE_TTL - 1
        self.main.pairing.confirm(code)
        _text, second = self.to_code(joiner=air)
        self.now += 60
        pump(self.main, self.pro)
        self.assertEqual(self.pro.role, "linked")
        self.main.pairing.confirm(second)
        pump(self.main, self.pro, air)
        self.assertEqual([peer["name"] for peer in self.main.store.peers()], ["MacBook Pro", "MacBook Air"])
        self.assertEqual(air.role, "linked")

    def test_notes_are_written_in_the_version_both_macs_speak(self):
        """A later build on one Mac, this one on the other, whichever of them is the Main Mac (§4.8)."""
        with mock.patch.object(protocol, "PV_MAX", 2):
            self.main.pairing.setup(RELAY, SETUP)
            invite = crypto.decode_invite(self.main.pairing.invite()["text"], now=self.now)
            self.assertEqual(invite.pv, (1, 2))
            for theirs, common in (([1, 1], 1), ([1, 2], 2)):
                with mock.patch.object(self.main.pairing._invited, "joiner", None):
                    answer = self.play_join(invite, crypto.new_identity(), nonce=b"n" * 32, pv_range=theirs)
                    self.assertEqual((answer["pv"], self.main.pairing._invited.joiner.base["pv"]), (common, common))
            self.pro.pairing.join(crypto.encode_invite(replace(invite, pv=(1, 1))))
            self.assertEqual(self.pro.pairing._joining.base["pv"], 1)
            text = self.main.pairing.invite()["text"]
        self.pro.pairing.join(text)             # and all the way, with the later build on the Main Mac
        for step in (lambda: None, lambda: None, lambda: self.main.pairing.confirm(self.pro.view()["join"]["code"])):
            with mock.patch.object(protocol, "PV_MAX", 2):
                step()
                self.main.turn()
            self.pro.turn()
        self.assertEqual((self.pro.role, self.pro.store.peers()[0]["pv_max"], self.main.store.peers()[0]["pv_max"]),
                         ("linked", 2, 1))

    def test_a_join_called_off_at_the_last_moment_stays_off(self):
        _text, code = self.to_code()
        self.main.pairing.confirm(code)
        with self.pro.pairing._acting:          # the welcome came while an action was running: Cancel
            self.pro.turn()
        joining = self.pro.pairing._joining
        self.assertIsNotNone(joining.welcome)
        self.pro.pairing.cancel_invite()
        self.pro.pairing._finish(joining)       # the link thread had it in its hands already
        self.assertEqual((self.pro.store.role(), self.pro.carrier, self.pro.view()["join"]), ("standalone", None, None))

    def test_a_new_mac_that_dies_while_it_links_is_never_taken_for_a_restored_one(self):
        """Every write of P7 in turn is the last one before the power goes."""
        dead = RuntimeError("power cut")
        for n, (owner, name) in enumerate(((keychain, "set"), (LinkStore, "add_peer"), (Mac, "raise_ledger"),
                                           (keychain, "set_bytes"), (Mac, "open_carrier"))):
            mac = self.mac(f"Mac {n}")
            mac.deck.save_account("codex", "acct-1", "Work", "work@example.test")
            _text, code = self.to_code(joiner=mac)
            self.main.pairing.confirm(code)
            with mock.patch.object(owner, name, side_effect=dead), self.assertRaises(RuntimeError):
                mac.turn()
            mac.restart()
            standing = mac.keyring.check(mac.store)
            with self.subTest(name):
                self.assertEqual((standing.keys, standing.data, standing.rows), (
                    "none" if n < 2 else "ok", "none" if n < 2 else "current" if n == 4 else "ahead", {}))
                if n < 2:                       # not linked: the owner joins again with a new invite
                    self.link(mac)
                else:
                    mac.keyring.record(mac.store)
                    self.assertEqual(mac.keyring.check(mac.store).data, "current")
                self.assertEqual([row["holder"] for row in mac.store.accounts()], [mac.identity().mac])

    def test_a_new_linked_mac_has_its_merge_plan_from_the_write_of_its_role(self):
        """§7.4 K1: P7 writes the plan, `waiting`, in the set_meta that writes the role, so in its transaction, also on a
        Mac with no account of its own: the owner sees and confirms it there too. The Main Mac has none."""
        writes, real = [], LinkStore.set_meta

        def set_meta(store, **values):
            writes.append((store, values))
            return real(store, **values)

        air = self.mac("MacBook Air")
        air.deck.save_account("codex", "acct-1", "Work", "work@example.test")         # a sign-in of its own
        with mock.patch.object(LinkStore, "set_meta", set_meta):
            self.link()                                 # the MacBook Pro has no account of its own
            self.link(air)
        for mac in (self.pro, air):
            self.assertEqual(mac.store.meta("merge"), WAITING)
            self.assertEqual([(values["role"], values.get("merge")) for store, values in writes
                              if store is mac.store and "role" in values], [("linked", WAITING)])
        self.assertEqual([row["status"] for row in air.store.accounts()], ["unmerged"])
        self.assertEqual([values["role"] for store, values in writes if store is self.main.store and "role" in values],
                         ["main"])
        self.assertNotIn("merge", self.main.store.all_meta())

    def test_a_join_cut_short_in_p7_leaves_its_role_and_its_plan_together(self):
        """§7.4 K1: the power goes at each write to the new Mac's link tables in the turn that takes the welcome, one
        after another, the plan's own among them, and then right after their commit. After it the database has neither
        the role nor the plan, or both."""
        dead, real, cuts = RuntimeError("power cut"), LinkStore._write, []

        def welcome(n):
            """A Main Mac and a new Mac of their own (a relay group takes 9 Macs at most), the welcome on its way."""
            self.relay = Relay(self.clock, self.wires)
            self.main, mac = self.mac(f"Mac Studio {n}"), self.mac(f"Mac {n}")
            _text, code = self.to_code(joiner=mac)
            self.main.pairing.confirm(code)
            return mac

        def after_the_power_cut(mac):
            mac.connect(None)
            mac.deck.close()
            mac.open()                                  # what the disk holds when the power is back
            return mac.store.all_meta()

        for n in range(200):
            mac, keys = welcome(n), []

            def write(store, sql, params=(), mac=mac, n=n):
                if store is mac.store:
                    keys.append(params[0] if sql.startswith("INSERT OR REPLACE INTO link_meta") else None)
                    if len(keys) == n + 1:
                        raise dead
                return real(store, sql, params)

            with mock.patch.object(LinkStore, "_write", write):
                try:
                    mac.turn()
                except RuntimeError as error:
                    self.assertIs(error, dead)
                else:
                    break                               # past its last write: P7 ran to its end
            meta = after_the_power_cut(mac)
            cuts.append((keys[-1], meta.get("role")))
            with self.subTest(write=n, key=keys[-1]):
                self.assertIn((meta.get("role"), meta.get("merge")), [(None, None), ("linked", WAITING)])
        else:
            self.fail("P7 never ran to its end")
        self.assertEqual((mac.store.role(), mac.store.meta("merge")), ("linked", WAITING))
        self.assertIn(("role", None), cuts)
        self.assertIn(("merge", None), cuts)            # the plan's own write cut: the role went with it
        mac = welcome("after")
        with mock.patch.object(Mac, "after_forget", side_effect=dead), self.assertRaises(RuntimeError):
            mac.turn()                                  # the first step after the commit
        meta = after_the_power_cut(mac)
        self.assertEqual((meta.get("role"), meta.get("merge")), ("linked", WAITING))

    def test_the_relay_is_set_up_again_from_the_keychain(self):
        air = self.mac("MacBook Air")
        self.link()
        self.link(air)
        macs = {mac.identity().mac: mac for mac in (self.main, self.pro, air)}
        self.relay.groups.clear()               # the relay was deployed anew: it knows nobody
        with self.assertRaises(CarrierError):
            self.pro.carrier.fetch(0)
        self.assertFalse(self.pro.pairing.carrier_failed(CarrierError("auth", status=401)))      # a link is not a join
        self.refused("didn’t accept this setup token", self.main.pairing.relay_again, "wrong")
        self.refused("Paste the setup token", self.main.pairing.relay_again, "")
        before, self.main.unsent = self.main.carrier, False
        self.assertEqual(self.main.pairing.relay_again(SETUP), {"missing": []})
        self.assertTrue(self.main.unsent)       # everybody has to be told again
        self.assertIsNot(self.main.carrier, before)
        for mac in (self.pro, air):             # with the keys and the token they always had
            mac.send_soon()
            self.assertEqual(mac.carrier.fetch(0), [])
        pump(*macs.values())
        self.assertEqual(sorted(self.relay.groups[self.main.store.meta("group")]["members"]), sorted(macs))
        self.main.pairing.invite()
        self.assertEqual(self.main.pairing.relay_again(SETUP), {"missing": []})          # it knows the link: no harm done
        self.assertEqual(self.main.view()["invite"]["state"], "waiting")                 # nor to an open invite
        self.relay.groups.clear()
        self.refused("didn’t accept this setup token", self.main.pairing.relay_again, "wrong")
        self.assertEqual(self.main.view()["invite"]["state"], "waiting")
        self.main.store.add_peer("99" * 16, name="Old Mac", role="linked", x25519=b"\1" * 32, ed25519=b"\2" * 32,
                                 pv_min=1, pv_max=1)
        self.main.raise_ledger()
        self.assertEqual(self.main.pairing.relay_again(SETUP), {"missing": ["Old Mac"]})      # its token was never known
        self.assertEqual(self.main.view()["invite"], None)                               # this relay never heard of it
        self.main.store.remove_peer("99" * 16)
        self.main.raise_ledger()
        alone = self.mac("Other Studio")
        alone.pairing.setup(RELAY, SETUP)
        self.refused("didn’t accept this setup token", alone.pairing.relay_again, "wrong")    # with nobody to let in, too
        self.main.store.update_peer(air.identity().mac, info={})
        self.assertEqual(self.main.pairing.relay_again(SETUP), {"missing": []})          # the keychain remembers the hash
        self.refused("already linked", self.pro.pairing.setup, RELAY, SETUP)
        self.refused("Set up linking", self.pro.pairing.relay_again, SETUP)

    def test_a_mac_whose_keys_are_gone_can_link_again(self):
        """Its login keychain lost the secrets. The old link can't be used any more, so it ends as the new one is made, and
        no sooner: a join that comes to nothing changes nothing. Every account that moved in it is in the new one too."""
        self.save(self.main, "Work", "Back", "Own")
        self.save(self.pro, "Mine")
        self.link()
        self.moved("Work", self.main, self.pro)
        self.moved("Back", self.main, self.pro)
        self.moved("Back", self.pro, self.main)
        copies, kept = [mac.copied() for mac in (self.main, self.pro)], self.pro.keyring.load_ledger()
        for mac in (self.main, self.pro):
            mac.connect(None)
            mac.keyring.delete()
            mac.restart()
            standing = mac.keyring.check(mac.store)
            self.assertEqual((standing.keys, standing.data), ("missing", "current"))
        self.main.store.set_meta(epoch_floor=None)          # the item knows it as well
        self.refused("link keys are missing", self.main.pairing.invite)
        self.refused("is the Main Mac", self.main.pairing.join, "AD2LINK1-")        # it sets linking up again instead

        # The power goes between the new link's second write and its third.
        dead = RuntimeError("power cut")
        with mock.patch.object(keychain, "set_bytes", side_effect=dead), mock.patch.object(pairing, "_try"), (
                self.assertRaises(RuntimeError)):
            self.main.pairing.setup(RELAY, SETUP)
        self.wires[-1].close()                  # with the power, its connection went
        self.main.restart()
        standing = self.main.keyring.check(self.main.store)
        self.assertEqual((standing.keys, standing.data, standing.rows), ("ok", "ahead", {}))
        self.main.keyring.record(self.main.store)
        self.assertEqual(self.main.keyring.check(self.main.store).data, "current")
        self.assertEqual(self.links(self.main), {"Back": ("main", "held", 4), "Work": ("main", "held", 5)})
        self.assertEqual([self.main.epoch_of(self.main.deck.find("codex", name)) for name in ("Back", "Work")], [4, None])
        self.assertEqual({row["label"]: row["owner"] for row in self.main.deck.accounts()}, dict.fromkeys(
            ("Work", "Back", "Own"), "v2"))     # nobody would ever give Work back to this link: it asks for a sign-in
        self.main.connect(self.main.open_carrier(RELAY, group=self.main.store.meta("group"), member=self.main.identity().mac,
                                                 token=self.main.keyring.load().relay_token))

        with mock.patch.object(self.pro.store, "meta", side_effect=lambda key, default=None: (
                self.main.store.meta("group") if key == "group" else LinkStore.meta(self.pro.store, key, default))):
            self.pro.pairing.join(self.main.pairing.invite()["text"])
            self.pro.pairing.cancel_invite()    # into the group it was in before: that is no reason to call it linked
        self.assertEqual(self.pro.carrier, None)
        for tries in (1, 2):                    # the first join comes to nothing
            self.assertEqual(self.pro.pairing.join(self.main.pairing.invite()["text"]), {"state": "waiting"})
            ledger = self.pro.keyring.load_ledger()
            self.assertEqual((ledger.main, ledger.held), (kept.main, kept.held))
            self.assertGreater(ledger.seq_block, kept.seq_block)
            if tries == 1:
                self.main.pairing.cancel_invite()
                pump(self.main, self.pro)
                self.assertEqual(self.pro.view()["join"]["state"], "failed")
                self.assertEqual(self.pro.keyring.check(self.pro.store).keys, "missing")
                self.assertEqual(self.links(self.pro)["Work"][1:], ("held", 1))     # the old link, as it was
        pump(self.main, self.pro)
        self.main.pairing.confirm(self.pro.view()["join"]["code"])
        pump(self.main, self.pro)
        standing = self.pro.keyring.check(self.pro.store)
        self.assertEqual((standing.keys, standing.data, standing.ledger.main), ("ok", "current", self.main.identity().mac))
        self.assertEqual(self.links(self.pro), {"Back": (None, "signin", 3), "Mine": ("pro", "unmerged", 4),
                                                "Work": ("pro", "unmerged", 5)})
        self.assertIsNone(self.pro.deck.find("codex", "Back"))
        for mac, copy, rows in ((self.main, copies[0], {"Work": "old", "Back": "old"}),
                                (self.pro, copies[1], {"Work": "old", "Mine": "old", "Back": "signin"})):
            standing = mac.put_back(copy)       # from the old link: no number in it is one of the new link's
            self.assertEqual((standing.keys, standing.data), ("ok", "restored"))
            self.assertEqual({mac.deck.account(key)["label"]: what for key, what in standing.rows.items()}, rows)

    def test_the_moves_clear_up_after_the_transaction_that_links_again(self):
        """N60 (§6.11, §0A A19 point 3): right after the transaction that ends the lost link and makes the new one, Moves
        deletes the put-away sign-in of each Codex delivery that forget_link() closed, as Forget This Move does. Then
        the new link is written and the old link's deliveries are closed; never inside that transaction (`step` says
        so), and once, on the Main Mac set up again as on the Mac that joins."""
        self.link()
        old = [mac.identity().mac for mac in (self.main, self.pro)]
        for mac, kind, giver, receiver in ((self.main, "lend", *old), (self.pro, "deliver", *old[::-1])):
            mac.store.add_move(MOVE, kind=kind, provider="codex", identity="New", giver=giver, receiver=receiver,
                               epoch=0, side="giver", state="freezing")
            mac.store.set_move(MOVE, "sent")
            mac.connect(None)
            mac.keyring.delete()
            mac.restart()
            mac.steps.clear()
        self.main.pairing.setup(RELAY, SETUP)
        self.link()
        for mac, before in zip((self.main, self.pro), old):
            at = mac.steps.index("after_forget")
            self.assertEqual((mac.steps.count("after_forget"), mac.steps[at + 1]), (1, "raise_ledger"))
            self.assertEqual(mac.seen, (mac.identity().mac, {MOVE: "forgotten"}))
            self.assertNotEqual(mac.identity().mac, before)

    def test_a_new_link_over_an_old_one_loses_no_sign_in(self):
        """The old one's keys are gone (§6.11). A move that was cut short between two steps has the sign-in in no account, so a
        start finishes it first. A new sign-in that waits to be sent is saved here. One that another Mac may have goes."""
        self.main.sign_in("Work")
        mine, pc = self.pro.sign_in("Mine"), self.pro.sign_in("PC")
        self.pro.deck.update(pc, owner="on_pc")                                     # handed over by a PC just now
        self.link()
        self.moved("Work", self.main, self.pro)
        self.moved("Work", self.pro, self.main)
        work = self.pro.deck.find("codex", "Work")["id"]
        for key in (work, "codex-stash-" + work):
            self.pro.vault.put(key, {"login": "left behind"})
        own, main, store = self.pro.identity().mac, self.main.identity().mac, self.pro.store
        self.pro.connect(None)
        self.pro.keyring.delete()
        self.pro.restart()
        text = self.main.pairing.invite()["text"]
        for kind, state, stored, busy in (("return", "freezing", False, True), ("retire", "freezing", False, True),
                                          ("lend", "taking", True, True), ("lend", "taking", False, False),
                                          ("return", "sent", False, False)):
            giver, receiver = (main, own) if state == "taking" else (own, main)
            store.add_move(MOVE, kind=kind, provider="codex", identity="Mine", giver=giver, receiver=receiver, epoch=9,
                           side="receiver" if state == "taking" else "giver", state="freezing" if state == "sent" else state)
            if state == "sent":
                store.set_move(MOVE, state)
            if stored:
                self.pro.vault.put("link-in-" + MOVE, {})
            with self.subTest(kind=kind, state=state, stored=stored):
                if busy:
                    self.assertEqual(self.refused("still finishing a move", self.pro.pairing.join, text).code, "busy")
                else:
                    self.assertEqual(self.pro.pairing.join(text), {"state": "waiting"})
                    self.pro.pairing.cancel_invite()
            self.pro.vault.remove("link-in-" + MOVE)
            store._write("DELETE FROM link_moves")

        store.add_move(MOVE, kind="deliver", provider="codex", identity="New", giver=own, receiver=main, epoch=0, side="giver",
                       state="freezing")
        self.pro.window = True                  # its sign-in can't be saved yet: the link waits for that, not the other way
        _text, code = self.to_code()
        self.main.pairing.confirm(code)
        pump(self.main, self.pro)
        self.assertEqual((self.pro.view()["join"]["state"], self.pro.view()["join"]["text"]), (
            "waiting", "AccountDeck is still finishing a move. Try again in a minute."))
        self.assertEqual(store.meta("mac"), own)
        self.pro.window = False
        with mock.patch.object(LinkStore, "forget_link", side_effect=sqlite3.OperationalError("disk full")):
            self.pro.turn()
        epoch = self.pro.epoch_of({"id": mine})
        self.assertGreater(epoch, 2)            # beside the sign-in before the database has it (§6.1)
        pump(self.main, self.pro)
        links = self.links(self.pro)
        self.assertEqual({name: link[:2] for name, link in links.items()}, {
            "Mine": ("pro", "unmerged"), "New": ("pro", "unmerged"), "Work": (None, "signin")})
        for name in ("Mine", "New"):
            self.assertEqual(self.pro.epoch_of(self.pro.deck.find("codex", name)), links[name][2])
            self.assertGreaterEqual(links[name][2], epoch)
        self.assertEqual([self.pro.vault.path(key).exists() for key in (work, "codex-stash-" + work, "link-epoch-" + work, pc)],
                         [False, False, False, True])

        alone = self.mac("Mac mini")            # and the same before linking is set up again
        alone.pairing.setup(RELAY, SETUP)
        alone.connect(None)
        alone.keyring.delete()
        alone.restart()
        alone.store.add_move(MOVE, kind="lend", provider="codex", identity="Work", giver=own, receiver=main, epoch=9,
                             side="giver", state="freezing")
        self.refused("still finishing a move", alone.pairing.setup, RELAY, SETUP)
        alone.store.set_move(MOVE, "aborted")
        alone.pairing.setup(RELAY, SETUP)

    def test_a_full_relay_lets_the_mac_go_that_was_removed_longest_ago(self):
        """It has room for a full link and no more, and a removed Mac keeps its place until it has heard of it (§6.9)."""
        macs = [self.mac(f"Mac {n}") for n in range(protocol.MAX_LINKED)]
        for mac in macs:
            self.link(mac)
        ids, members = [mac.identity().mac for mac in macs], self.relay.groups[self.main.store.meta("group")]["members"]
        for n in (5, 2, 4):
            self.now += 60
            self.main.store.remove_peer(ids[n])
        times = {}
        for name, lets_go in (("MacBook Pro", 5), ("MacBook Air", 2)):
            mac = self.mac(name)
            _text, code = self.to_code(joiner=mac)
            with mock.patch.object(Wire, "add_member", side_effect=CarrierError("rate_limited", status=429)):
                self.refused("The relay is busy", self.main.pairing.confirm, code)          # that is no lack of room
            self.now += 60
            times[lets_go] = self.now
            self.main.pairing.confirm(code)
            pump(self.main, mac)
            self.assertEqual(mac.role, "linked")
            self.assertEqual({n for n in range(8) if ids[n] not in members}, set(times))
            self.assertEqual({n: self.main.store.peer(ids[n])["info"].get("gone") for n in range(8)},
                             {n: times.get(n) for n in range(8)})
        self.assertIn("token_sha256", self.main.store.peer(ids[5])["info"])
        self.assertEqual(len(members), 9)

    def test_two_macs_of_one_name_are_told_apart(self):
        """Every name is cleaned, and one that the Main Mac or another Mac of the link has gets the first number from 2
        that no Mac has (§4.7; §0A A18 point 6, S7). Case and spaces don't tell two names apart. A Mac linked anew, whose
        earlier entry never sent a ctl, takes that entry's name."""
        names = ["MacBook Pro", "macbook  PRO", " Mac\tStudio\u200b", "MacBook Pro", "X" * 70, "X" * 60]
        for name in names:
            self.link(self.mac(name))
        long = "X" * (pairing.NAME_MAX - 2)
        self.assertEqual([peer["name"] for peer in self.main.store.peers()][1:], [
            "macbook PRO 2", "Mac Studio 2", "MacBook Pro 3", "X" * pairing.NAME_MAX, f"{long} 2"])
        self.assertEqual([peer["info"]["own_name"] for peer in self.main.store.peers()][1:], [
            "macbook PRO", "Mac Studio", "MacBook Pro", "X" * pairing.NAME_MAX, "X" * pairing.NAME_MAX])
        self.assertEqual(pairing.numbered("  ", ["Another Mac", "Another Mac 2"]), "Another Mac 3")
        self.assertEqual(pairing.numbered("MacBook Air", ["MacBook Pro"]), "MacBook Air")
        self.assertEqual([pairing.numbered("Mac Studio", ["Mac\u200bStudio"]), pairing.numbered("X" * 60, ["X" * 61])],
                         ["Mac Studio 2", f"{long} 2"])                             # as shown

        ghost = self.mac("MacBook Pro")         # added, but the welcome never gets there: it never sends a ctl
        _text, code = self.to_code(joiner=ghost)
        self.main.pairing.confirm(code)
        self.now += protocol.INVITE_TTL + pairing.INVITE_GRACE
        pump(self.main, ghost)
        self.assertEqual(self.main.store.peers()[-1]["name"], "MacBook Pro 4")
        self.link(ghost)
        self.assertEqual([peer["name"] for peer in self.main.store.peers()][-1:], ["MacBook Pro 4"])
        self.assertEqual([row["message"] for row in self.main.deck.events()][:2], [
            "Linked MacBook Pro 4.", "MacBook Pro 4 was linked anew. Its earlier entry was removed."])     # newest first

    def test_a_name_that_reads_as_another_gets_a_number(self):
        """Names that read as one are one name (§0A A34 point 6, REVIEW-SECURITY-2 V5). A Mac that writes "Mac Studio"
        with a Cyrillic Dze for the S gets a number beside the Main Mac, so no history line names it as the Main Mac; so
        does one with a mark inside that draws nothing. A name in another script that reads as nobody's gets no number,
        and a second "MacBook Pro" is "MacBook Pro 2" as before. Each is kept and shown as its Mac typed it."""
        dze, joined = "Mac \u0405tudio", "Mac Stu\u034fdio"     # a Cyrillic Dze; a grapheme joiner
        russian = "\u041c\u043e\u0439 \u041c\u0430\u043a"       # "My Mac", in Russian
        for name in (dze, russian, "MacBook Pro", "MacBook Pro", joined):
            self.link(self.mac(name))
        self.assertEqual([(peer["name"], peer["info"]["own_name"]) for peer in self.main.store.peers()], [
            (f"{dze} 2", dze), (russian, russian), ("MacBook Pro", "MacBook Pro"), ("MacBook Pro 2", "MacBook Pro"),
            (f"{joined} 3", joined)])
        self.assertIn(f"Linked {dze} 2.", [row["message"] for row in self.main.deck.events()])

    def test_what_reads_as_one_name(self):
        """`same_name` reads two names as a reader of a history line does (§0A A34 point 6): as shown, after NFKC, with
        case and spaces folded, and with the look-alike letters, blanks, dashes and apostrophes of pairing._ALIKE taken
        as one. Capital I, small l and the vertical bar are one letter (§0A A37 point 2), a name that draws nothing is no
        name (point 3), and a mark on a Latin, Cyrillic or Greek letter is left out (A38 point 6): Café is Cafe, at the
        price of a number. What a reader can tell apart stays apart: a space, an em dash, a mark of another script (か
        and が). The app's own words for a Mac are no Mac's name (A38 point 6)."""
        for one, other in (("\u039c\u0391\u0421 \u0405\u0422UD\u0399\u041e", "mac studio"),  # Greek, Cyrillic
                           ("Ma\u03f2 Studio", "Mac Studio"),  # a lunate sigma, which NFKC alone makes a sigma
                           ("Zo\u0451", "Zo\u00eb"), ("\uff2dac", "Mac"), ("Caf\u00e9", "Cafe"),  # Cyrillic yo; NFKC; a mark
                           ("Mac Studio\ufe0f", "Mac Studio"), ("Mac\u3164Studio", "Mac Studio"),  # nothing; a blank
                           ("Bo\u0315s Mac", "Bo\u2019s Mac"),  # a mark that draws as an apostrophe
                           ("Work\u2013Mac", "Work-Mac"), ("Bo\u02bcs Mac", "Bo\u2019s Mac"), ("Bo's Mac", "Bo\u2019s Mac")):
            self.assertTrue(pairing.same_name(one, other), ascii(one))
        for one, other in (("Mac Studio", "MacStudio"), ("\u304b", "\u304c"), ("Work\u2014Mac", "Work-Mac")):
            self.assertFalse(pairing.same_name(one, other), ascii(one))
        michael = "Michael\u2019s MacBook Pro"
        for copy in ("MichaeI\u2019s MacBook Pro", "Michae|\u2019s MacBook Pro"):          # a capital I; a bar
            self.assertEqual(pairing.numbered(copy, [michael]), f"{copy} 2")
        self.assertEqual([pairing.clean_name("\u3164\u034f \u2800"), pairing.numbered("\uffa0", ["Another Mac"])],
                         ["Another Mac", "Another Mac 2"])                  # fillers, a joiner, a blank cell: no name
        for copy in ("Mac Studi\u0307o", "Mac Stud\u0131o", "M\u0251c Studio"):     # C4: a second dot; dotless i; Latin alpha
            self.assertEqual(pairing.numbered(copy, ["Mac Studio"]), f"{copy} 2")
        self.assertEqual([pairing.numbered(word, []) for word in ("This Mac", "the main Mac", "Main Mac", "Another Mac")],
                         ["This Mac 2", "the main Mac 2", "Main Mac 2", "Another Mac"])     # the app's own words

    def test_the_keys_of_a_join_that_came_to_nothing_go(self):
        """The new Mac makes its keys when it joins (§4.7). A join that comes to nothing takes them along (§0A A18 point 9):
        cancelled here, closed or expired, or when its first note can't be sent; and a cancel also after P7 has put the
        group into the secrets item, before the database's step. A link written with them keeps them."""
        self.main.pairing.setup(RELAY, SETUP)
        for end in ("cancel", "closed", "expired"):
            with self.subTest(end=end):
                self.assertEqual(self.pro.pairing.join(self.main.pairing.invite()["text"]), {"state": "waiting"})
                pump(self.main, self.pro)
                self.assertEqual(self.ring_of(self.pro).load().mac, self.pro.pairing._joining.identity.mac)
                if end == "cancel":
                    self.pro.pairing.cancel_invite()
                elif end == "closed":
                    self.main.pairing.cancel_invite()
                else:
                    self.now += protocol.INVITE_TTL + pairing.INVITE_GRACE
                pump(self.main, self.pro)
                self.assertEqual(self.pro.view()["join"] and self.pro.view()["join"]["state"],
                                 None if end == "cancel" else "failed")
                self.assertIsNone(self.ring_of(self.pro).load())
        text = self.main.pairing.invite()["text"]
        for failure, refusal in ((CarrierError("unreachable"), "Can’t reach the relay"), (RuntimeError("bug"), None)):
            with mock.patch.object(Wire, "put", side_effect=failure):
                if refusal:
                    self.refused(refusal, self.pro.pairing.join, text)
                else:
                    self.assertRaises(RuntimeError, self.pro.pairing.join, text)
            self.assertIsNone(self.ring_of(self.pro).load())
        with mock.patch.object(self.pro, "open_carrier", side_effect=CarrierError("unreachable")):
            self.refused("Can’t reach the relay", self.pro.pairing.join, text)
        self.assertIsNone(self.ring_of(self.pro).load())

        _text, code = self.to_code()
        self.main.pairing.confirm(code)
        with mock.patch.object(Pairing, "_start_link", side_effect=sqlite3.OperationalError("disk full")):
            pump(self.main, self.pro)
        self.assertEqual((self.pro.view()["join"]["text"], self.pro.store.role()), (pairing.UNFINISHED, "standalone"))
        self.assertEqual(self.ring_of(self.pro).load().group, self.main.store.meta("group"))       # P7 has begun
        self.pro.pairing.cancel_invite()
        self.assertIsNone(self.ring_of(self.pro).load())
        self.link()
        self.pro.pairing.cancel_invite()                                            # a join that is done: nothing
        self.assertEqual(self.ring_of(self.pro).load().mac, self.pro.store.meta("mac"))

    def test_the_state_says_how_far_a_pairing_is(self):
        """Every stage, on both Macs, in the shape the dashboard's contract asks for."""
        seen = set()

        def look():
            for mac in (self.main, self.pro):
                view, report = mac.view(), contract._Report()
                contract._check_link_pairing({**view, "merge": None}, mac.role, self.now, report)
                self.assertEqual(report.items, [])
                seen.update((kind, shown["state"]) for kind, shown in view.items() if shown)

        self.main.pairing.setup(RELAY, SETUP)
        text = self.main.pairing.invite()["text"]
        look()
        self.pro.pairing.join(text)
        look()
        self.assertEqual(self.pro.view()["join"], {"state": "waiting", "code": None, "main": None,
                                                   "text": "Waiting for the Main Mac…"})
        carrier, joining = self.pro.carrier, self.pro.pairing._joining
        self.assertEqual(self.pro.pairing.join(text), {"state": "waiting"})         # clicked twice: one join
        self.assertEqual((self.pro.carrier, self.pro.pairing._joining), (carrier, joining))
        pump(self.main, self.pro)
        look()
        wrong = "0000-0000" if self.pro.view()["join"]["code"] != "0000-0000" else "1111-1111"
        for _ in range(protocol.CODE_TRIES):
            self.main.pairing.confirm(wrong)
        self.assertEqual(self.main.view()["invite"]["text"], pairing.BURNED.format(main="Mac Studio"))
        pump(self.main, self.pro)
        look()
        self.to_code()
        self.now += protocol.INVITE_TTL
        self.assertEqual(self.main.view()["invite"]["text"], "This invite has expired. Make a new one on Mac Studio.")
        look()
        self.now += pairing.INVITE_GRACE
        pump(self.main, self.pro)
        self.link()
        look()
        self.assertEqual(seen, {("invite", state) for state in contract.LINK_INVITE_STATES} | {
            ("join", state) for state in contract.LINK_JOIN_STATES})
        self.main.pairing.invite()
        self.main.role, self.pro.role = "standalone", "main"                        # each has left this link since
        self.assertEqual([mac.view() for mac in (self.main, self.pro)], [{"invite": None, "join": None}] * 2)
        self.now += protocol.INVITE_TTL + pairing.SHOWN_FOR                         # over: no secret of it is kept
        pump(self.main, self.pro)
        for mac in (self.main, self.pro):
            self.assertEqual((mac.pairing._invited, mac.pairing._joining, mac.pairing._closing), (None, None, []))


class CopiedMacTests(LinkTestCase):
    """A Mac that was set up from another one, its keychain included, and then joins a link as one more Mac (§6.11, §0A
    A12, A13). Putting away what came along is the moves' part; here it is done by the stand-ins of `Mac`."""

    def copy_of(self, mac, folder=None, *, signed_out=True):
        """Another Mac with the data folder of `mac` (or an older copy of it) and its keychain items, after its first start.
        `mac` itself goes on."""
        twin = self.mac("MacBook Air")
        for key in [key for key in self.security.items if key[2] == mac.keyring.account]:
            self.security.items[*key[:2], twin.keyring.account] = self.security.items[key]
        self.assertEqual(twin.put_back(folder or mac.copied()).keys, "copied")
        twin.first_start()
        if signed_out:
            self.sign_out(twin, "claude_cli", "codex")
        twin.steps.clear()
        return twin

    @staticmethod
    def sign_out(mac, *apps):
        """F3 and F4 of §6.11 are done with these."""
        copied = mac.store.meta("copied")
        mac.store.set_meta(copied={**copied, "live": {**copied["live"], **{app: {"state": "none", "account": None}
                                                                          for app in apps}}})

    def retired(self, mac):
        """What was put away there: {the login: the mark}."""
        return {record["record"]["login"]: record["copied"] for record in (
            mac.vault.get(path.name.split(".")[0]) for path in mac.vault.root.glob("link-retired-*"))}

    def test_what_a_copied_mac_may_do_before_its_owner_decides(self):
        """It may join, once both apps are signed out: afterwards nobody would take the copied login out of them."""
        self.main.sign_in("Own")
        self.link()
        for mac in (self.main, self.pro):
            text, name = self.main.pairing.invite()["text"], mac._name
            twin = self.copy_of(mac, signed_out=False)
            items = dict(self.security.items)
            for setup in (lambda: twin.pairing.setup(RELAY, SETUP), lambda: twin.pairing.setup(None, None)):
                self.refused(f"This AccountDeck was copied from {name}. Choose Use Them Here first", setup)
            for call in (twin.pairing.invite, lambda: twin.pairing.confirm("ABCD-EFGH"),
                         lambda: twin.pairing.relay_again(SETUP)):
                self.refused("Set up linking on this Mac first", call)              # it must not speak as that Mac
            join = lambda: twin.pairing.join(text)                                  # noqa: E731
            self.assertEqual(self.refused("still signing Claude Code out", join).code, "busy")
            self.sign_out(twin, "claude_cli")
            self.refused("AccountDeck is still signing Codex out. Try again in a minute.", join)
            twin.codex_runs = ["codex"]
            running = self.refused(f"Quit Codex first. It still uses a sign-in that came from {name}.", join)
            self.assertEqual(running.code, "busy")
            self.sign_out(twin, "codex")
            twin.store.set_meta(copied={**twin.store.meta("copied"), "hw": mac.hw})         # signed out, but over there
            self.refused("still signing Claude Code out", join)
            twin.store.set_meta(copied={**twin.store.meta("copied"), "hw": twin.hw})
            self.assertEqual((self.security.items, twin.role, twin.carrier), (items, "standalone", None))
            with twin.pairing.no_join():                                            # Use Them Here: nothing begins meanwhile
                self.assertFalse(twin.pairing._acting.acquire(blocking=False))
            self.assertEqual(join(), {"state": "waiting"})
            self.assertEqual(self.refused("joining another Mac", twin.pairing.no_join().__enter__).code, "busy")
            twin.pairing.cancel_invite()
            self.link(twin)
            history = [row["message"] for row in twin.deck.events()]                # MacBook Pro had no sign-ins to put away
            self.assertEqual((history[0], "were put away" in str(history)), (
                ("The sign-ins that came from Mac Studio were put away.", True) if mac is self.main else
                ("Linked to Mac Studio.", False)))

    def test_a_copied_mac_joins_as_one_more_mac(self):
        """What came along is put away and known from then on, what was signed in there since is its own, and the Mac it
        came from goes on as it was. The same for the copy of either Mac, of one whose link had ended, and of a folder
        that was an older one itself: what had left that Mac since is not put away, it only asks for a sign-in."""
        for name in ("Lent", "Back", "Own"):
            self.main.sign_in(name)
        self.pro.sign_in("Mine")
        self.link()
        self.moved("Lent", self.main, self.pro)
        self.pro.sign_in("Lent", "Lent of Mac Studio")
        self.main.vault.remove(self.main.deck.find("codex", "Lent")["id"])
        older = self.pro.copied()
        for giver, receiver in ((self.main, self.pro), (self.pro, self.main)):
            self.moved("Back", giver, receiver)
        self.moved("Lent", self.pro, self.main)
        self.moved("Lent", self.main, self.pro)
        alone = self.mac("Mac mini")
        alone.sign_in("Old")
        alone.pairing.setup(RELAY, SETUP)
        alone.connect(None)
        alone.keyring.forget(alone.store)
        for mac, folder, came, asks in ((self.main, None, {"Back", "Own"}, {"Lent"}), (self.pro, None, {"Lent", "Mine"}, set()),
                                        (alone, None, {"Old"}, set()), (self.pro, older, {"Mine"}, {"Lent"})):
            twin = self.copy_of(mac, folder)
            with self.subTest(mac._name, older=folder is not None):
                theirs, before = [self.security.items[key] for key in self.security.items if key[2] == mac.keyring.account], (
                    self.links(self.main), [(row["label"], row["owner"]) for row in self.main.deck.accounts()])
                floor = twin.keyring.load_ledger().epoch_floor
                twin.sign_in("New")
                twin.store.add_move(MOVE, kind="return", provider="codex", identity=min(came), giver="99" * 16,
                                    receiver="98" * 16, epoch=1, side="giver", state="freezing")    # under way over there
                with mock.patch.object(twin, "copy_away", lambda: (Mac.copy_away(twin), twin.sign_in("Late"))[0]):
                    self.link(twin)                     # and one is signed in to just as this Mac is linked
                links, login = self.links(twin), {
                    name: f"{name} of {'Mac Studio' if name == 'Lent' else mac._name}" for name in came}
                self.assertEqual({name: link[:2] for name, link in links.items()}, {
                    **dict.fromkeys(("New", "Late"), ("another", "unmerged")), **{name: (None, "retired") for name in came},
                    **{name: (None, "signin") for name in asks},
                    **({"Back": (None, "signin")} if mac is self.pro and folder is None else {})})
                self.assertEqual([twin.epoch_of(twin.deck.find("codex", name)) for name in ("New", "Late")],
                                 [links["New"][2], None])                           # too late for that: it goes by its link row
                self.assertTrue(all((epoch > floor) == (status != "signin") for _who, status, epoch in links.values()))
                mark = True if mac is alone else mac._name
                self.assertEqual(self.retired(twin), {login[name]: mark for name in came})
                # In this order, and no after_forget (N60): J3 deletes all that the copied link left.
                self.assertEqual(twin.steps, ["set_epoch", "copy_away", "raise_ledger", "copy_gone"])
                self.assertEqual({row["label"] for row in twin.deck.accounts() if twin.vault.path(row["id"]).exists()},
                                 {"New", "Late"})
                moves = [move for move in twin.store.moves() if move["kind"] == "retire"]
                self.assertEqual({(move["identity"], move["state"], move["epoch"]) for move in moves},
                                 {(name, "retired", links[name][2]) for name in came})
                for name in came:                       # a session that writes such a login back makes no new sign-in
                    self.assertEqual(twin.store.ghost_of("codex", sha(login[name].encode())), name)
                self.assertIn(twin.store.ghost_of("codex", sha(b"its older generation")), came)
                ledger = twin.keyring.load_ledger()
                self.assertEqual((ledger.hw, ledger.main, set(ledger.held)), (
                    twin.hw, self.main.identity().mac, {account_ref("codex", name) for name in ("New", "Late")}))
                self.assertEqual(set(ledger.out) | set(ledger.held), {account_ref("codex", name) for name in links} | (
                    set() if folder is None else {account_ref("codex", "Back")}))   # the item knew more than that folder
                self.assertEqual((twin.keyring.copied(twin.store), twin.store.meta("copied")), (False, None))
                self.assertEqual([row["message"] for row in twin.deck.events()][:2], [                  # the newest first
                    f"The sign-ins that came from {'another Mac' if mac is alone else mac._name} were put away.",
                    "Linked to Mac Studio."])
                # The Mac it came from has not noticed, also when it is the Main Mac that let this one in.
                self.assertEqual(before, (
                    self.links(self.main), [(row["label"], row["owner"]) for row in self.main.deck.accounts()]))
                if mac is not self.main:
                    self.assertEqual([self.security.items[key] for key in self.security.items
                                      if key[2] == mac.keyring.account], theirs)

    def test_a_copied_mac_stays_one_until_its_link_is_written(self):
        """A join that comes to nothing changes nothing there, and neither does a power cut before the new link is in the
        database (§6.11, J1 to J3). After that it is no copy any more, and the start has what it needs to do the rest."""
        self.main.sign_in("Own")
        self.main.pairing.setup(RELAY, SETUP)
        dead = RuntimeError("power cut")
        for n, (owner, name, data) in enumerate((
                (None, None, None), (keychain, "set", None), (Mac, "copy_away", None), (LinkStore, "add_peer", None),
                (Mac, "raise_ledger", "ahead"), (keychain, "set_bytes", "ahead"), (Mac, "copy_gone", "current"),
                (Mac, "open_carrier", "current"))):
            with self.subTest(name):
                twin = self.copy_of(self.main)
                _text, code = self.to_code(joiner=twin)
                if owner is None:
                    self.main.pairing.cancel_invite()
                    pump(self.main, twin)
                    self.assertEqual(twin.view()["join"]["state"], "failed")
                    with twin.pairing.no_join():                                    # both ways are open as before
                        pass
                else:
                    self.main.pairing.confirm(code)
                    with mock.patch.object(owner, name, side_effect=dead), self.assertRaises(RuntimeError):
                        twin.turn()
                twin.restart()
                standing, marked = twin.keyring.check(twin.store), [row["label"] for row in twin.deck.accounts() if
                                                                    keyring.came_along(row)]
                if data is None:
                    self.assertEqual((standing.keys, twin.role, standing.ledger.hw, marked), (
                        "copied", "standalone", self.main.hw, ["Own"]))
                    self.assertEqual(twin.store.meta("copied")["mac"], "Mac Studio")
                    self.assertEqual(twin.store.meta("mac"), self.main.identity().mac)      # the copied link, as it was
                    self.link(twin)
                    self.assertEqual(twin.epoch_of(twin.deck.find("codex", "Own")), None)
                else:
                    self.assertEqual((standing.keys, standing.data, twin.role), ("ok", data, "linked"))
                    self.assertEqual((marked, twin.store.meta("copied")), ([] if name == "open_carrier" else ["Own"], None))
                    twin.keyring.record(twin.store)
                    self.assertEqual(twin.keyring.check(twin.store).data, "current")
                self.assertEqual(self.retired(twin), {"Own of Mac Studio": "Mac Studio"})   # once, also after a second try
                self.assertEqual(self.links(twin)["Own"][:2], (None, "retired"))


class CarrierTests(LinkTestCase):
    """Pairing over the carriers themselves: what the service opens is what pairing expects, and the other way round."""

    def over(self, settings, carrier, *, folder=None):
        """Two new Macs linked over `carrier(settings, group=, member=, token=)`; returns the Main Mac and the other."""
        main, pro = self.mac("Mac Studio"), self.mac("MacBook Pro")
        for mac in (main, pro):
            mac.open_carrier = carrier
            self.addCleanup(mac.connect, None)
        main.pairing.setup(settings, SETUP)
        pro.pairing.join(main.pairing.invite()["text"], folder=folder)
        self.settle(main, pro)
        self.assertEqual(main.pairing.confirm(pro.view()["join"]["code"]), {"ok": True, "tries_left": 5})
        self.settle(main, pro)
        self.assertEqual((pro.role, pro.view()["join"]["state"], main.dropped + pro.dropped), ("linked", "done", []))
        for mac, other in ((main, pro), (pro, main)):
            peer, identity = mac.store.peer(other.identity().mac), other.identity()
            self.assertEqual((peer["x25519"], peer["ed25519"]), (identity.x25519_public, identity.ed25519_public))
            self.assertIn("ctl" if mac is main else "welcome", peer["seq_in"])
        return main, pro

    def settle(self, *macs):
        for _ in range(6):
            for mac in macs:
                mac.turn()

    def test_a_swapped_invite_links_nobody_over_any_carrier(self):
        """As in PairingTests: the one who sent it knows everything but the part of the code only a screen shows."""
        shared, relay, hub = self.paths.temp_root / "shared", FakeRelay(setup_token=SETUP, clock=self.clock), MemoryHub()
        shared.mkdir()
        url = relay.start()
        self.addCleanup(relay.stop)
        for settings, carrier in (
                (RELAY, lambda settings, *, group, member, token: MemoryCarrier(hub, group, member)),
                ({"kind": "folder", "path": str(shared)}, lambda settings, *, group, member, token: FolderCarrier(
                    Path(settings["path"]), group, member)),
                ({"kind": "relay", "url": url}, lambda settings, *, group, member, token: RelayCarrier(
                    settings["url"], group, member, token))):
            for knows in (False, True):
                with self.subTest(settings=settings, knows=knows):
                    thief, pro = self.mac("Mac Studio"), self.mac("MacBook Pro")
                    for mac in (thief, pro):
                        mac.open_carrier = carrier
                        self.addCleanup(mac.connect, None)
                    thief.pairing.setup(settings, SETUP)
                    pro.pairing.join(thief.pairing.invite()["text"], folder=str(shared))
                    self.settle(thief, pro)
                    secret = pro.view()["join"]["code"][5:]
                    thief.pairing._link(thief.pairing._invited, thief.carrier, secret if knows else wrong(secret))
                    self.settle(thief, pro)
                    self.assertEqual((pro.role, pro.view()["join"]["state"]), (
                        ("linked", "done") if knows else ("standalone", "failed")))
                    if not knows:
                        self.assertIn("doesn’t know the code", pro.view()["join"]["text"])
                        self.assertEqual((pro.carrier, thief.store.peers()[0]["seq_in"].keys()), (None, {"join"}))

    def test_memory_also_when_notes_come_twice_or_out_of_order(self):
        for seed in range(12):
            hub = MemoryHub(seed=seed)
            if seed:
                hub.duplicate(0.5)
                hub.reorder(3)
            started = time.perf_counter()
            self.over(RELAY, lambda settings, *, group, member, token: MemoryCarrier(hub, group, member))
            self.assertLess(time.perf_counter() - started, 10)  # as in PairingTests: nothing waits

    def test_a_shared_folder(self):
        shared = self.paths.temp_root / "shared"
        shared.mkdir()
        self.over({"kind": "folder", "path": str(shared)}, lambda settings, *, group, member, token: FolderCarrier(
            Path(settings["path"]), group, member), folder=str(shared))

    def test_the_relay(self):
        relay = FakeRelay(setup_token=SETUP, clock=self.clock)
        settings = {"kind": "relay", "url": relay.start()}
        self.addCleanup(relay.stop)
        main, pro = self.over(settings, lambda settings, *, group, member, token: RelayCarrier(
            settings["url"], group, member, token))
        self.assertEqual(main.pairing.relay_again(SETUP), {"missing": []})           # it knows the link already
        for gone in (self.over(settings, main.open_carrier)[0], self.mac("Mac mini")):      # with and without other Macs
            if gone.store.role() == "standalone":
                gone.open_carrier = main.open_carrier
                self.addCleanup(gone.connect, None)
                gone.pairing.setup(settings, SETUP)
            gone.carrier.delete_group()
            self.refused("This link was deleted at the relay. Stop linking, then set it up again.",
                         gone.pairing.relay_again, SETUP)
            self.refused("didn’t accept this setup token", gone.pairing.relay_again, "wrong")
        with mock.patch.object(RelayCarrier, "add_member", side_effect=CarrierError("auth", status=401)):
            self.refused("doesn’t expect", main.pairing.relay_again, SETUP)          # no fault of the setup token
        for _ in range(3):                                                          # it takes two invites at most
            text = main.pairing.invite()["text"]
        late = self.mac("MacBook Air")
        late.open_carrier = main.open_carrier
        late.pairing.join(text)
        main.pairing.cancel_invite()
        late.turn()                                                                 # its token is refused from now on
        self.assertEqual(late.view()["join"]["text"], "The Main Mac closed this invite. Make a new one there.")
        self.refused("closed this invite", late.pairing.join, text)
        self.refused("didn’t accept this setup token", late.pairing.setup, settings, "wrong")
        pro.send_soon()
        pro.turn()                                                                  # the link itself goes on
        self.assertTrue(main.carrier.fetch(0))


class KeyringTests(LinkTestCase):
    """The two keychain items, and the data folder against them."""
    IDENTITY = crypto.Identity("a1" * 16, *(kind.from_private_bytes(bytes([n]) * 32) for kind, n in (
        (crypto.X25519PrivateKey, 0x11), (crypto.Ed25519PrivateKey, 0x12))))
    PRO, AIR = "b2" * 16, "d4" * 16

    def ring(self, mac):
        """The Mac's keyring as after a restart."""
        return Keyring(mac.folder, keychain=self.keychain, hw=mac.hw)

    def linked(self, mac, *, role="main", ledger=1):
        """A link by hand: the Main Mac is IDENTITY with PRO and AIR; a Linked Mac is IDENTITY with the Main Mac PRO."""
        own = self.IDENTITY.mac
        mac.keyring.save(KeyringDoc.of(self.IDENTITY, relay_token=b"\x66" * 32, group="e5" * 16, role=role, carrier=RELAY))
        mac.store.set_meta(group="e5" * 16, role=role, mac=own, name="This Mac", main=own if role == "main" else self.PRO,
                           carrier=RELAY, status="active", created=self.now, ledger=ledger)
        for peer, name in ((self.PRO, "MacBook Pro"), (self.AIR, "MacBook Air"))[:2 if role == "main" else 1]:
            mac.store.add_peer(peer, name=name, role="linked" if role == "main" else "main", x25519=b"\x21" * 32,
                               ed25519=b"\x22" * 32, pv_min=1, pv_max=1)
            mac.store.update_peer(peer, info={"token_sha256": "77" * 32})
        return mac

    def test_the_agreed_bytes(self):
        doc = KeyringDoc.of(self.IDENTITY, relay_token=b"\x66" * 32, group="e5" * 16, role="main", carrier=RELAY, hw=HW)
        ledger = LedgerDoc(self.IDENTITY.mac, self.IDENTITY.mac, 7, 2_000_000, 5, {
            self.PRO: PeerMark("MacBook Pro", b"\x21" * 32, b"\x22" * 32, "77" * 32),
            self.AIR: PeerMark("Büro", b"\x23" * 32, b"\x24" * 32)}, {
            "0123456789abcdef": OutMark(self.PRO, 5, MOVE, "0f1e2d3c4b5a6978"), "0123456789abcde0": OutMark(None, 2, None)}, {
            "fedcba9876543210": HeldMark(self.AIR, 4, OTHER, "held")}, HW)
        for value, write, read, stored in ((doc, keyring._doc_bytes, keyring._read_doc, DOC),
                                           (ledger, keyring._ledger_bytes, keyring._read_ledger, LEDGER)):
            self.assertEqual(read(stored), value)
            self.assertEqual(read(write(value)), value)
        # Since §0A A18 a `held` entry says whether its account waits for the owner. LEDGER, from before, has none that does.
        waits = replace(ledger, held={"fedcba9876543210": HeldMark(self.AIR, 4, OTHER, "held", True),
                                      "fedcba9876543211": HeldMark(None, 3, None, "adopted")})
        for stored in (LEDGER_WAITS, keyring._ledger_bytes(waits)):
            self.assertEqual(keyring._read_ledger(stored), waits)
        self.assertEqual([mark.waits for mark in keyring._read_ledger(LEDGER).held.values()], [False])
        self.assertEqual(keyring._doc_bytes(doc), DOC)
        self.assertEqual((keyring.SERVICE, keyring.LEDGER_SERVICE), ("AccountDeck2 link", "AccountDeck2 link ledger"))
        self.assertEqual(account_ref("codex", "acct-1"), hashlib.sha256(b"codex|acct-1").hexdigest()[:16])
        for secret in (self.IDENTITY.x25519, self.IDENTITY.ed25519):
            self.assertNotIn(secret.private_bytes_raw().hex(), repr(doc) + repr(doc.identity))
            self.assertNotIn(repr(secret.private_bytes_raw())[2:-1], repr(doc) + repr(doc.identity))
        self.assertNotIn("ffffffff", repr(doc))                                     # the relay token

    def test_the_item_says_which_accounts_wait_for_the_owner(self):
        """The sixth element of a `held` entry (§3.4; §0A A18 point 1, A21, A23): 1 while another Mac brought the account and
        nobody has accepted it here, as the row's `flags.brought` says (`accepted` a time, or null); else null. The item
        says it so that a database put back from before cannot make an accepted one of it. An entry of an account this
        folder doesn't have keeps what the item said, also when the link ends. Any other value makes no sense."""
        mac, own = self.linked(self.main), self.IDENTITY.mac
        marks = {"waits": {"accepted": None}, "unsaid": {}, "refused": {"accepted": False}, "accepted": {"accepted": self.now},
                 "said so": {"accepted": True}, "odd": True, "own": None}
        for epoch, (name, mark) in enumerate(marks.items(), 1):
            key = mac.deck.save_account("codex", name, name, f"{name}@example.test")
            if mark is not None:
                brought = {"mac": self.PRO, "name": "MacBook Pro", "at": self.now, **mark} if mark is not True else mark
                mac.deck.update(key, flags={"brought": brought})
            mac.store.set_account("codex", name, holder=own, status="held", epoch=epoch)
        waiting = {account_ref("codex", name) for name in ("waits", "unsaid", "refused")}

        def said(ledger):
            return {ref for ref, mark in ledger.held.items() if mark.waits}

        ledger = mac.keyring.record(mac.store)
        self.assertEqual((said(ledger), len(ledger.held)), (waiting, len(marks)))
        stored = next(value for key, value in self.security.items.items() if key[1] == keyring.LEDGER_SERVICE)
        entries = keyring.json.loads(keyring.zlib.decompress(keyring._unpadded(stored.decode())))["held"]
        self.assertEqual({entry[0]: entry[5:] for entry in entries},
                         {ref: [1 if ref in waiting else None] for ref in ledger.held})
        self.assertEqual(self.ring(mac).load_ledger(), ledger)

        row = mac.deck.find("codex", "waits")                                       # accepted here since
        mac.deck.update(row["id"], flags={"brought": {**row["flags"]["brought"], "accepted": self.now}})
        ledger = mac.keyring.record(mac.store)
        ledger.held["fedcba9876543210"] = HeldMark(self.PRO, 3, MOVE, "held", True)  # an account this folder doesn't have
        mac.keyring._store_ledger(ledger)
        waiting = waiting - {account_ref("codex", "waits")} | {"fedcba9876543210"}
        self.assertEqual(said(mac.keyring.record(mac.store)), waiting)
        mac.keyring.forget(mac.store)
        self.assertEqual(said(self.ring(mac).load_ledger()), waiting)

        good = keyring.zlib.decompress(LEDGER_WAITS)
        for odd in (b"2", b"true", b"false", b"0", b"1.0", b'"1"', b"[1]", b"{}", b"1,1", b"1,null", b"null,null"):
            with self.subTest(odd=odd), self.assertRaises(ValueError):
                keyring._read_ledger(keyring.zlib.compress(good.replace(b'"held",1]', b'"held",' + odd + b"]")))

    def test_the_main_macs_own_add_is_known_once_it_is_decided(self):
        """N73, §0A A24 point 3. The Main Mac's own Add is a delivery to itself. Once its sign-in has its place (§6.5) it
        ends `aborted` with the epoch the row got then, and `held` names it: a `link-out` of it that a start finds is one
        the item knows. One that ended without a place has an epoch no row has, another Mac's delivery is no Add, and an
        item written before this names none: such a `link-out` is decided as A23 point 1 says."""
        mac, own, third = self.linked(self.main), self.IDENTITY.mac, "e6" * 16
        self.save(mac, "Added", "Lent")
        mac.store.set_account("codex", "Added", holder=own, status="held", epoch=4)
        mac.store.set_account("codex", "Lent", holder=self.PRO, status="lent", epoch=2)
        for move, name, giver, receiver, epoch, state in (
                (MOVE, "Added", own, own, 4, "aborted"), (OTHER, "Added", self.PRO, own, 4, "aborted"),
                (third, "Added", own, own, 3, "aborted"), ("f7" * 16, "Lent", own, self.PRO, 5, "sent")):
            mac.store.add_move(move, kind="deliver" if name == "Added" else "lend", provider="codex", identity=name,
                               giver=giver, receiver=receiver, epoch=epoch, side="giver", state="freezing")
            mac.store.set_move(move, state)
        ledger = mac.keyring.record(mac.store)
        ref = account_ref("codex", "Added")
        self.assertEqual(ledger.held[ref], HeldMark(None, 4, MOVE, "held"))
        self.assertEqual([ledger.knows(move) for move in (MOVE, "f7" * 16, OTHER, third)], [True, True, False, False])
        mac.keyring._store_ledger(replace(ledger, held={**ledger.held, ref: HeldMark(None, 4, None, "held")}))
        self.assertFalse(self.ring(mac).load_ledger().knows(MOVE))                  # as an item from before has it

    def test_the_keys_of_a_join_go_only_while_no_link_has_them(self):
        """Keyring.delete_unused (§4.7, §0A A18 point 9): the keys of that Mac id, while they have no group, or the group
        that the caller knows no link was written with. Another join's keys stay, and so do a link's."""
        mac, other = self.main, crypto.new_identity()
        self.assertFalse(mac.keyring.delete_unused(self.IDENTITY.mac))                      # there are none
        for group, named, gone in ((None, None, True), (None, "e5" * 16, True), ("e5" * 16, None, False),
                                   ("e5" * 16, "f6" * 16, False), ("e5" * 16, "e5" * 16, True)):
            with self.subTest(group=group, named=named):
                doc = KeyringDoc.of(self.IDENTITY, relay_token=b"\x66" * 32, **(
                    {"group": group, "role": "linked", "carrier": RELAY} if group else {}))
                mac.keyring.save(doc)
                self.assertFalse(mac.keyring.delete_unused(other.mac, group=group))         # another join's
                self.assertEqual(mac.keyring.delete_unused(self.IDENTITY.mac, group=named), gone)
                self.assertEqual(self.ring(mac).load(), None if gone else replace(doc, hw=mac.hw))
                mac.keyring.delete()

    def test_no_secret_is_ever_on_a_command_line(self):
        mac = self.linked(self.main)
        mac.keyring.record(mac.store)
        doc = mac.keyring.load()
        secrets = [form for raw in (doc.x25519, doc.ed25519, doc.relay_token, keyring._doc_bytes(doc)) for form in (
            raw.hex(), base64.b64encode(raw).decode().rstrip("="), base64.urlsafe_b64encode(raw).decode().rstrip("="))]
        self.assertTrue(any(form in str(self.security.calls) for form in secrets))      # it did travel, on stdin
        for argv, *_stdin in self.security.calls:
            for form in secrets:
                self.assertNotIn(form, " ".join(argv))
        calls = len(self.security.calls)
        long = KeyringDoc.of(self.IDENTITY, carrier={"kind": "folder", "path": "/" + "x" * 3000})
        with self.assertRaises(KeychainError) as caught:
            mac.keyring.save(long)
        self.assertEqual((caught.exception.reason, len(self.security.calls)), ("unsupported", calls))    # nothing ran
        self.assertEqual(self.ring(mac).load(), doc)
        # The ledger item may be long: there is nothing secret in it.
        ledger = keyring._ledger_bytes(mac.keyring.load_ledger())
        for raw in (doc.x25519, doc.ed25519, doc.relay_token):
            self.assertNotIn(keyring._b64(raw).encode(), keyring.zlib.decompress(ledger))
        crowd = LedgerDoc(uuid.uuid4().hex, uuid.uuid4().hex, 12_345, 98_000_000, 4_321, {
            uuid.uuid4().hex: PeerMark(f"Somebody's MacBook Pro {n}", crypto.os.urandom(32), crypto.os.urandom(32),
                                       crypto.os.urandom(32).hex()) for n in range(8)})
        macs = list(crowd.peers)
        crowd.out.update({uuid.uuid4().hex[:16]: OutMark(macs[n % 8], 4_000 + n, uuid.uuid4().hex) for n in range(16)})
        crowd.held.update({uuid.uuid4().hex[:16]: HeldMark(macs[n % 8], 4_000 + n, uuid.uuid4().hex, "held")
                           for n in range(34)})
        self.assertLess(len(keyring._ledger_bytes(crowd)), 3_100)                       # 50 accounts, 8 Linked Macs
        self.assertTrue(keychain.fits_line(keyring.LEDGER_SERVICE, mac.keyring.account, keyring._b64(
            keyring._ledger_bytes(crowd)), keychain=None))

    def test_an_item_that_makes_no_sense_counts_as_none_and_a_newer_one_stays(self):
        """Waiting makes neither of them better (§6.11); a locked keychain does get better."""
        mac = self.linked(self.main)
        mac.keyring.record(mac.store)
        short, odd, text = DOC.replace(b"ERERERER" * 5, b"ERER"), DOC.replace(b"a1a1a1", b"zzzzzz"), keyring._b64
        half, fax = DOC.replace(b'"role":"main"', b'"role":null'), DOC.replace(b'"kind":"relay"', b'"kind":"fax"')
        keyless, whose = DOC.replace(b'"' + b"ERER" * 10 + b'ERE"', b"null"), DOC.replace(b'"hw":"5f', b'"hw":"zz')
        check, record, forget, reserve, delete, save = (
            lambda ring: ring.check(mac.store), lambda ring: ring.record(mac.store), lambda ring: ring.forget(mac.store),
            lambda ring: ring.reserve(mac.store, 5), Keyring.delete, lambda ring: ring.save(KeyringDoc.of(self.IDENTITY)))
        for service, name, pack, standing, calls in (
                (keyring.SERVICE, "secrets", lambda data: data, ("missing", "current"), (check, forget, reserve, delete, save)),
                (keyring.LEDGER_SERVICE, "ledger", keyring.zlib.compress, ("ok", "ahead"), (check, record, forget, reserve))):
            key = next(key for key in self.security.items if key[1] == service)
            kept = self.security.items[key].decode()
            good = DOC if service == keyring.SERVICE else keyring.zlib.decompress(keyring._unpadded(kept))
            for stored in ("AAAA", kept[:9] + "!" + kept[9:], "\xff", text(b"{}"), text(short), text(odd), text(half),
                           text(fax), text(keyless), text(whose), text(pack(b'{"v":true}')), text(pack(b'{"v":"2"}')),
                           text(pack(b"[" * 100_000)),
                           text(pack(good.replace(b'"v":1', b'"v":0'))), text(keyring.zlib.compress(b" " * (1 << 20) + good))):
                self.security.items[key] = stored.encode("latin-1")
                with mock.patch.object(diagnostics, "log") as log:
                    found = self.ring(mac).check(mac.store)
                self.assertEqual((found.keys, found.data), standing, stored[:40])
                self.assertEqual(log.call_args_list, [mock.call("link.item_damaged", lvl="error", item=name)])
            self.security.items[key] = text(pack(b'{"v":2}')).encode()
            before = dict(self.security.items), mac.store.all_meta()
            for call in calls:
                with self.assertRaises(keyring.NewerItem) as caught:
                    call(self.ring(mac))
                self.assertIn("newer AccountDeck", str(caught.exception))
            self.assertEqual((self.security.items, mac.store.all_meta()), before)
            self.security.items[key] = kept.encode()
        self.security.answer = 36
        self.assertEqual(self.refused("locked", self.ring(mac).check, mac.store).reason, "locked")

    def test_a_step_is_settled_once_the_ledger_item_has_it(self):
        mac = self.linked(self.main)
        self.assertFalse(mac.keyring.settled(mac.store))
        mac.keyring.record(mac.store)
        self.assertTrue(mac.keyring.settled(mac.store))
        calls = len(self.security.calls)
        mac.keyring.record(mac.store)
        self.assertEqual(len(self.security.calls), calls)                           # nothing new: the keychain is not asked
        mac.store.bump_ledger()
        self.assertFalse(mac.keyring.settled(mac.store))
        self.security.answer = 36
        self.refused("locked", mac.keyring.record, mac.store)
        self.assertFalse(mac.keyring.settled(mac.store))
        self.security.answer, calls = None, len(self.security.calls)
        self.assertEqual(mac.keyring.load_ledger().ledger, 1)                       # what a failed write left is read again
        self.assertGreater(len(self.security.calls), calls)
        mac.keyring.record(mac.store)
        self.assertTrue(mac.keyring.settled(mac.store))
        ring, calls = self.ring(mac), len(self.security.calls)
        self.assertEqual((ring.settled(mac.store), ring.load_ledger().ledger, ring.settled(mac.store)), (False, 2, False))
        self.assertEqual(len(self.security.calls), calls + 1)                       # it never asks the keychain itself
        mac.store.set_meta(mac="99" * 16)                                           # another link with the same number
        self.assertFalse(mac.keyring.settled(mac.store))
        mac.store.forget_link()
        with self.assertRaises(ValueError):
            mac.keyring.record(mac.store)

    def test_the_ledger_item_says_who_has_each_sign_in(self):
        """`record` at each step of a move, on both Macs (§6.3-6.5, §0A A2)."""
        own, ref = self.IDENTITY.mac, account_ref("codex", "acct-1")
        main = self.linked(self.main)
        main.deck.save_account("codex", "acct-1", "Work", "work@example.test")

        def says(mac):
            ledger = mac.keyring.record(mac.store)
            self.assertEqual(self.ring(mac).load_ledger(), ledger)
            return ledger.out.get(ref), ledger.held.get(ref)

        def begin(mac, move_id, kind, epoch, *, giver=own, receiver=self.PRO, **account):
            side = "giver" if giver == own else "receiver"
            mac.store.add_move(move_id, kind=kind, provider="codex", identity="acct-1", giver=giver, receiver=receiver,
                               epoch=epoch, side=side, state="freezing" if side == "giver" else "taking",
                               fingerprint=move_id * 2)
            return step(mac, **account)

        def go(mac, move_id, state, **account):
            mac.store.set_move(move_id, state)
            return step(mac, **account)

        def step(mac, **account):
            if account:
                mac.store.set_account("codex", "acct-1", **account)
            mac.store.bump_ledger()
            return says(mac)

        self.assertEqual(says(main), (None, None))                                  # never moved: not the link's business
        here = HeldMark(None, 0, None, "held")
        self.assertEqual(begin(main, MOVE, "lend", 1, holder=own, status="held"), (None, here))     # nothing was sent yet
        out = OutMark(self.PRO, 1, MOVE)
        self.assertEqual(go(main, MOVE, "sent"), (replace(out, fingerprint=MOVE[:16]), None))       # which one went, until
        self.assertEqual(go(main, MOVE, "took", holder=self.PRO, status="lent", epoch=1), (out, None))      # it is answered
        self.assertEqual(keyring._from_database(main.store, None, None).out, {ref: out})    # the same when the item was lost
        main.store._write("DELETE FROM link_moves")                                 # pruned, or a rebuilt database
        self.assertEqual(says(main), (out, None))                                   # the move is still known by its id
        main.store.set_account("codex", "acct-1", epoch=2)
        self.assertEqual(says(main), (OutMark(self.PRO, 2, None), None))            # ... but not taken for a later one
        self.assertEqual(begin(main, OTHER, "return", 3, giver=self.PRO, receiver=own),
                         (OutMark(self.PRO, 2, None), None))                        # not here yet
        self.assertEqual(main.keyring.load_ledger().epoch_floor, 3)                 # its number is used up all the same
        held = HeldMark(self.PRO, 3, OTHER, "held")
        self.assertEqual(go(main, OTHER, "took", holder=own, status="held", epoch=3), (None, held))
        main.store._write("DELETE FROM link_moves")
        self.assertEqual(says(main), (None, held))
        main.store.set_account("codex", "acct-1", epoch=4)                          # a later step, not by a move
        self.assertEqual(says(main), (None, HeldMark(None, 4, None, "held")))
        main.store.set_account("codex", "acct-1", holder=None, status="signin", epoch=5)        # its Mac was removed
        self.assertEqual(says(main), (OutMark(None, 5, None), None))
        self.assertEqual(main.keyring.load_ledger().epoch_floor, 5)
        main.store.raise_epoch_floor(9)                                             # heard from a peer
        self.assertEqual(main.keyring.record(main.store).epoch_floor, 9)
        main.store.set_meta(epoch_floor=None)
        self.assertEqual(main.keyring.record(main.store).epoch_floor, 9)            # it never goes down
        main.store.set_account("codex", "acct-1", holder=own, status="held", epoch=6)
        main.deck.update(main.deck.find("codex", "acct-1")["id"], owner="moved")    # only its link row says it is here
        self.assertEqual(says(main), (OutMark(None, 6, None), None))
        main.deck.remove(main.deck.find("codex", "acct-1")["id"])                   # the owner removed it: an old copy
        self.assertEqual(says(main), (OutMark(None, 6, None), None))                # must not bring it back
        main.store.set_account("codex", "first", holder=own, status="held")         # the same before its first lend:
        self.assertEqual(main.keyring.record(main.store).out[account_ref("codex", "first")], OutMark(None, 1, None))  # not 0
        self.assertEqual(main.keyring.load_ledger().peers[self.AIR], PeerMark("MacBook Air", b"\x21" * 32, b"\x22" * 32,
                                                                              "77" * 32))
        main.store.update_peer(self.AIR, info={"idle_s": 3})                        # the hash is not lost with the info
        self.save(main, "lent", "back")
        for move_id, name, giver, receiver in ((MOVE, "lent", own, self.PRO), (OTHER, "back", self.PRO, own)):
            side = "giver" if giver == own else "receiver"
            main.store.add_move(move_id, kind="lend", provider="codex", identity=name, giver=giver, receiver=receiver,
                                epoch=6, side=side, state="freezing" if side == "giver" else "taking")
            main.store.set_account("codex", name, holder=receiver, status="lent", epoch=6)
        main.store.set_move(MOVE, "sent")
        main.store.set_move(OTHER, "took")
        main.store.remove_peer(self.PRO)                                            # nobody is known to hold "lent" now
        ledger = main.keyring.record(main.store)
        self.assertEqual([(mac, peer.token_sha256) for mac, peer in ledger.peers.items()], [(self.AIR, "77" * 32)])
        self.assertEqual((ledger.out[account_ref("codex", "lent")], ledger.held[account_ref("codex", "back")]),
                         (OutMark(None, 6, MOVE), HeldMark(None, 6, OTHER, "lent")))
        main.store.set_account("codex", "back", status="adopted", epoch=7)           # signed in here since: not that move
        self.assertEqual(main.keyring.record(main.store).held[account_ref("codex", "back")], HeldMark(None, 7, None, "adopted"))
        main.store.set_move(MOVE, "took")
        main.store.set_account("codex", "lent", holder=self.AIR, epoch=8)           # and that one went on, by another move
        self.assertEqual(main.keyring.record(main.store).out[account_ref("codex", "lent")], OutMark(self.AIR, 8, None))

        pro = self.linked(self.pro, role="linked")
        self.assertEqual(begin(pro, MOVE, "lend", 1, giver=self.PRO, receiver=own), (None, None))
        row = pro.deck.save_account("codex", "acct-1", "Work", "work@example.test")
        self.assertEqual(says(pro), (None, HeldMark(None, 0, None, "unmerged")))    # usable here: always named
        held = HeldMark(self.PRO, 1, MOVE, "held")
        self.assertEqual(go(pro, MOVE, "took", holder=own, status="held", epoch=1), (None, held))
        self.assertEqual(begin(pro, OTHER, "return", 2), (None, held))
        pro.deck.update(row, owner="moved")
        self.assertEqual(go(pro, OTHER, "sent"), (OutMark(self.PRO, 2, OTHER, OTHER[:16]), None))
        given = (OutMark(self.PRO, 2, None), None)                                  # it stays named, with nothing to offer
        self.assertEqual(go(pro, OTHER, "took", holder=self.PRO, status="lent", epoch=2), given)
        pro.deck.update(row, owner="v2")                                            # signed in by hand; its row follows
        self.assertEqual(says(pro), (None, HeldMark(None, 2, None, "unmerged")))
        pro.deck.update(row, owner="moved")
        third = "e6" * 16                       # a delivery: the new sign-in was never an account here
        self.assertEqual(begin(pro, third, "deliver", 3), given)
        self.assertEqual(go(pro, third, "sent"), (OutMark(self.PRO, 3, third, third[:16]), None))
        pro.store._write("DELETE FROM link_moves")                                  # a folder put back that knows neither the
        pro.store.drop_account("codex", "acct-1")                                   # account nor the move has nothing to offer
        self.assertEqual(says(pro), (OutMark(self.PRO, 3, third), None))

        # Until it is sent, a sign-in is still here, whatever its rows say by then: a crash undoes the move.
        names = {account_ref("codex", name): name for name in ("a link row", "no link row")}
        for mac, holder, held in ((main, None, {"a link row": "signin"}),           # the rest is no business of the link
                                  (pro, self.PRO, {"a link row": "held", "no link row": "unmerged"})):
            self.save(mac, *names.values(), owner="moved")
            mac.store.set_account("codex", "a link row", holder=holder, status=held["a link row"])
            for number, name in enumerate(names.values()):
                mac.store.add_move(f"{number:032x}", kind="lend" if mac is main else "return", provider="codex", identity=name,
                                   giver=own, receiver=self.PRO, epoch=12, side="giver", state="freezing")
            ledger = mac.keyring.record(mac.store)
            self.assertEqual({names[ref]: mark.status for ref, mark in ledger.held.items() if ref in names}, held)
            self.assertFalse(set(names) & set(ledger.out))

    def test_a_sign_in_being_put_away_is_still_where_it_was(self):
        """Two kinds of it (§6.14): this Mac's own, which is here again if that comes to nothing, and a login typed by hand for
        an account that another Mac has. While they are under way, nothing has changed hands."""
        own, names = self.IDENTITY.mac, ("never moved", "here", "elsewhere", "nobody's")
        for mac, role, other in ((self.main, "main", self.AIR), (self.pro, "linked", self.PRO)):
            self.linked(mac, role=role)
            self.save(mac, *names[:2])
            self.save(mac, *names[2:], owner="moved")
            for name, holder, status in zip(names[1:], (own, other, None), ("held", "lent", "signin")):
                mac.store.set_account("codex", name, holder=holder, status=status, epoch=2)
            before = mac.keyring.record(mac.store)
            self.assertEqual({ref: mark.to for ref, mark in before.out.items()},
                             {account_ref("codex", "elsewhere"): other, account_ref("codex", "nobody's"): None})
            for number, name in enumerate(names):
                mac.deck.update(mac.deck.find("codex", name)["id"], owner="moved")
                mac.store.add_move(f"{number:032x}", kind="retire", provider="codex", identity=name, giver=own, receiver=own,
                                   epoch=2, side="giver", state="freezing")
            self.assertEqual(mac.keyring.record(mac.store), before)

    def test_a_folder_put_back_is_told_from_a_crash(self):
        mac = self.linked(self.main)
        ids = {name: mac.deck.save_account("codex", name, name, f"{name}@example.test")
               for name in ("lent", "back", "lost", "own", "gone")}
        desk = mac.deck.save_account("claude", "desk", "Desk", "desk@example.test")
        check = lambda: self.ring(mac).check(mac.store)                              # noqa: E731
        self.assertEqual((check().keys, check().data), ("ok", "ahead"))              # linked, and the ledger item not written
        mac.keyring.record(mac.store)
        self.assertEqual((check().keys, check().data, check().rows), ("ok", "current", {}))
        for name, holder, status in (("lent", self.PRO, "lent"), ("back", self.IDENTITY.mac, "held"), ("lost", None, "signin"),
                                     ("gone", self.IDENTITY.mac, "held")):
            mac.store.set_account("codex", name, holder=holder, status=status, epoch=1)
        mac.store.bump_ledger()
        self.assertEqual(check().data, "ahead")                                      # a crash before the second write
        mac.keyring.record(mac.store)
        self.assertEqual(check().data, "current")

        mac.store.set_account("codex", "own", holder=self.AIR, status="lent", epoch=2)     # a step that forgot its number
        self.assertEqual(check().data, "ahead")
        mac.store.drop_account("codex", "own")
        self.assertEqual(check().data, "current")

        mac.store.set_meta(ledger=1)                                                 # an older copy of the database
        mac.store.drop_account("codex", "gone")                                      # from before this one came
        mac.deck.remove(ids["gone"])
        standing = check()
        self.assertEqual((standing.keys, standing.data, standing.ledger.ledger), ("ok", "restored", 2))
        self.assertEqual(standing.rows, {ids["lent"]: "away", ids["back"]: "here", ids["lost"]: "signin"})
        self.assertEqual((standing.lost, standing.removed), ([account_ref("codex", "gone")], []))
        mac.store.set_meta(status="leaving")                                         # also one from the link's last moment
        self.assertEqual(check().data, "restored")
        before = dict(self.security.items)
        for act in (mac.keyring.record, mac.keyring.forget, lambda store: (store.bump_ledger(), self.ring(mac).record(store))):
            mac.store.set_meta(ledger=0)
            self.refused("restored from a copy", act, mac.store)                     # never written over what was put back
        self.assertEqual((self.security.items, mac.store.role()), (before, "main"))

        mac.store.add_peer("f7" * 16, name="Removed since", role="linked", x25519=b"\1" * 32, ed25519=b"\2" * 32, pv_min=1,
                           pv_max=1)
        self.assertEqual(check().removed, ["f7" * 16])
        mac.store.set_meta(mac="99" * 16, ledger=1)                                  # a copy from an earlier link
        self.assertEqual((check().keys, check().data, check().removed), ("ok", "restored", []))
        self.refused("restored from a copy", self.ring(mac).record, mac.store)
        mac.store.forget_link()                                                      # a copy from before any link
        standing.rows[ids["back"]] = "old"
        self.assertEqual((check().keys, check().data, check().rows), ("ok", "restored", standing.rows))
        mac.keyring.delete()                                                         # ... and the keys gone as well
        self.assertEqual((check().keys, check().data, check().rows), ("missing", "restored", standing.rows))
        self.assertNotIn(desk, standing.rows)

        pro = self.linked(self.pro, role="linked", ledger=3)
        given, kept = (pro.deck.save_account("claude_cli", name, name, f"{name}@example.test") for name in ("given", "kept"))
        pro.deck.update(given, owner="moved")
        pro.keyring.record(pro.store)
        pro.deck.update(given, owner="v2")                                           # usable again in an older copy
        other = pro.deck.save_account("codex", "other", "Other", "other@example.test")  # so is one the item doesn't name
        pro.store.set_meta(ledger=2)
        self.assertEqual(self.ring(pro).check(pro.store).rows, {given: "away", kept: "here", other: "away"})

    def test_every_order_of_making_and_ending_a_link_is_told_apart(self):
        mac = self.linked(self.main)
        mac.keyring.record(mac.store)
        self.assertEqual(self.ring(mac).check(mac.store).data, "current")
        for service, keys, data in ((keyring.LEDGER_SERVICE, "ok", "ahead"), (keyring.SERVICE, "missing", "current")):
            key = next(key for key in self.security.items if key[1] == service)
            kept = self.security.items.pop(key)
            standing = self.ring(mac).check(mac.store)
            self.assertEqual((standing.keys, standing.data), (keys, data))
            self.security.items[key] = kept
        # A link made over one whose keys are gone: until its second write the old one stands, after it the new one.
        key = next(key for key in self.security.items if key[1] == keyring.SERVICE)
        kept, new = self.security.items[key], KeyringDoc.of(crypto.new_identity(), group="f6" * 16, role="main", carrier=RELAY)
        ring = self.ring(mac)
        ring._store_ledger(LedgerDoc(**{**vars(ring.load_ledger()), "seq_block": 5, "epoch_floor": 6}))
        ring.save(new)
        standing = self.ring(mac).check(mac.store)
        self.assertEqual((standing.keys, standing.data), ("missing", "current"))
        mac.store.set_meta(group="f6" * 16, mac=new.mac, main=new.mac, ledger=2)
        standing = self.ring(mac).check(mac.store)
        self.assertEqual((standing.keys, standing.data), ("ok", "ahead"))
        ledger = self.ring(mac).record(mac.store)
        self.assertEqual((ledger.mac, ledger.seq_block, ledger.epoch_floor), (new.mac, 5, 6))     # counters never go down
        self.assertEqual(self.ring(mac).check(mac.store).data, "current")

        # Ending it, cut short before each write: a link to end again, or none, but never a folder put back.
        for owner, name, keys, data, steps in ((keychain, "set_bytes", "ok", "current", 2),
                                               (LinkStore, "forget_link", "ok", "current", 3),
                                               (Keyring, "delete", "none", "none", 3), (None, None, "none", "none", 3),
                                               (None, None, "none", "none", 3)):      # once more: nothing left, no error
            with self.subTest(name):
                if owner is None:
                    self.ring(mac).forget(mac.store)
                else:
                    with mock.patch.object(owner, name, side_effect=RuntimeError("power cut")), (
                            self.assertRaises(RuntimeError)):
                        self.ring(mac).forget(mac.store)
                standing = self.ring(mac).check(mac.store)
                self.assertEqual((standing.keys, standing.data, standing.ledger.ledger), (keys, data, steps))
                self.assertEqual(mac.store.meta("status"), "leaving" if keys == "ok" else None)
                self.assertEqual(self.ring(mac).stamped(), owner is None)       # its last step is the barrier (A27)
                # What a new link would go on from, should the keys be gone by now: the old one's end, done or not.
                self.assertEqual(self.ring(mac).ended(mac.store).ledger, 3)
        self.assertEqual([key[1] for key in self.security.items], [keyring.LEDGER_SERVICE])
        self.assertEqual(mac.store.all_meta(), {"ledger": 3, "epoch_floor": 6})
        self.assertEqual((standing.ledger.main, standing.ledger.peers, standing.ledger.seq_block), (None, {}, 5))
        self.refused("keychain has no such item", NoteCounter(self.ring(mac), mac.store).next)
        self.linked(mac, ledger=4)              # a new link, ended before the item has heard of it
        mac.store.set_account("codex", "lent", holder=self.PRO, status="lent", epoch=7)
        self.ring(mac).forget(mac.store)
        ledger = self.ring(mac).load_ledger()
        self.assertEqual((ledger.ledger, ledger.out), (5, {account_ref("codex", "lent"): OutMark(None, 7, None)}))

    def test_the_end_of_a_link_ends_with_the_barrier(self):
        """`forget` ends with core.full_sync, given the number that the ledger item and the database then share, after
        its commit and never inside a transaction (§0A A27 points 2 and 3); where they share none, the stamp stays. A
        barrier that fails leaves the stamp behind, which is too careful, never wrong: it is logged, the link has ended
        all the same, and `forget` again writes it."""
        mac, seen = self.linked(self.pro, role="linked"), []

        def barrier(folder, ledger=None):
            seen.append((Path(folder), ledger, mac.deck.db.in_transaction, mac.store.ledger()))
            raise OSError(errno.EIO, "the disk")
        with mock.patch.object(core, "full_sync", barrier), mock.patch.object(diagnostics, "log_exception") as log:
            mac.keyring.forget(mac.store)
        number = self.ring(mac).load_ledger().ledger
        self.assertEqual(seen, [(mac.folder, number, False, number)])
        self.assertEqual([call.args[0] for call in log.call_args_list], ["link.barrier_failed"])
        self.assertEqual((mac.store.role(), self.ring(mac).load(), self.ring(mac).stamped()), ("standalone", None, False))
        mac.keyring.forget(mac.store)
        self.assertEqual((keyring.stamp(mac.folder), self.ring(mac).stamped()), (number, True))
        mac.store.set_meta(ledger=number + 3)               # as a set-up's undo leaves it while the keychain is locked
        mac.keyring.forget(mac.store)
        self.assertEqual(keyring.stamp(mac.folder), number)

    def test_the_barrier_writes_the_number_whole(self):
        """core.full_sync, given the database's `ledger`, leaves it in `link-sync` whole, as ASCII digits and a newline: a
        shorter number written over a longer one reads as the shorter one (§0A A27). It is given the number, and opens
        no file but that one: closing a second handle on the database's file would drop SQLite's locks on it."""
        folder = self.paths.temp_root / "a data folder"
        folder.mkdir()
        path = folder / keyring.STAMP
        for number in (123456789, 42, 1000, 999, 7, 0, 10 ** 40, 12):
            with mock.patch.object(os, "open", wraps=os.open) as opened:
                core.full_sync(folder, number)
            self.assertEqual((path.read_bytes(), keyring.stamp(folder)), (b"%d\n" % number, number))
            self.assertEqual([Path(call.args[0]) for call in opened.call_args_list], [path])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for odd in (-1, True, 1.0, "12", b"12"):
            with self.subTest(odd=odd), self.assertRaises(ValueError):
                core.full_sync(folder, odd)
        self.assertEqual(path.read_bytes(), b"12\n")

    def test_a_barrier_given_no_number_keeps_the_stamp(self):
        """Given no number, core.full_sync leaves `link-sync` as it is, and still writes before the disk's flush, so that
        no filesystem skips it: the file's first byte again, or a newline into a file that has none, which holds no
        number either (§0A A27)."""
        folder = self.paths.temp_root / "a data folder"
        folder.mkdir()
        path, real = folder / keyring.STAMP, fcntl.fcntl
        for before, after in ((None, b"\n"), (b"4321\n", b"4321\n"), (b"", b"\n"), (b"7", b"7"), (b" 12\r\n", b" 12\r\n"),
                              (b"x" * 80, b"x" * 80)):
            with self.subTest(before=before):
                path.unlink(missing_ok=True)
                if before is not None:
                    path.write_bytes(before)
                with (mock.patch.object(os, "pwrite", wraps=os.pwrite) as wrote,
                      mock.patch.object(fcntl, "fcntl", wraps=real) as flushed):
                    core.full_sync(folder)
                self.assertEqual(path.read_bytes(), after)
                self.assertEqual([call.args[1:] for call in wrote.call_args_list], [(after[:1], 0)])
                self.assertEqual([call.args[1] for call in flushed.call_args_list], [fcntl.F_FULLFSYNC])
        core.full_sync(folder, 4321)
        core.full_sync(folder)
        self.assertEqual(keyring.stamp(folder), 4321)

    def test_two_barriers_at_once(self):
        """One with no number writes back the first byte it has just read, and one with a number may come in between:
        they take turns, or a digit of the older number would be written into the newer one."""
        folder = self.paths.temp_root / "a data folder"
        folder.mkdir()
        core.full_sync(folder, 1000)
        real, other = os.pread, threading.Thread(target=core.full_sync, args=(folder, 99))

        def pread(fd, size, offset):
            data = real(fd, size, offset)
            other.start()
            other.join(0.5)                     # in vain while this one has its turn
            return data
        with mock.patch.object(os, "pread", pread):
            core.full_sync(folder)
        other.join()
        self.assertEqual(keyring.stamp(folder), 99)

    def test_what_the_item_says_once_a_link_is_over(self):
        """Who has what, with no Mac named (§3.4): so an older copy never brings back what is elsewhere."""
        mac, own = self.linked(self.pro, role="linked"), self.IDENTITY.mac
        self.save(mac, "adopted", "declined", "sent", "given", "removed", "by hand", "delivered")
        for name, holder, status, epoch in (("adopted", own, "adopted", 1), ("declined", own, "held", 2),
                                            ("sent", own, "held", 3), ("given", self.PRO, "lent", 4),
                                            ("removed", own, "unmerged", 0)):
            mac.store.set_account("codex", name, holder=holder, status=status, epoch=epoch)
        for move, name, epoch in ((MOVE, "declined", 5), (OTHER, "sent", 6), ("e6" * 16, "delivered", 2)):
            mac.store.add_move(move, kind="return", provider="codex", identity=name, giver=own, receiver=self.PRO, epoch=epoch,
                               side="giver", state="freezing")
            mac.store.set_move(move, "sent")
        ledger = mac.keyring.record(mac.store)
        ledger.out["0123456789abcdef"] = OutMark(self.PRO, 3, None)     # this data folder doesn't know the accounts
        ledger.held["fedcba9876543210"] = HeldMark(self.PRO, 3, MOVE, "held")
        del ledger.out[account_ref("codex", "delivered")]               # and the item hasn't heard of these two
        mac.keyring._store_ledger(ledger)
        mac.store.set_move(MOVE, "returned", reason="capacity")
        mac.deck.remove(mac.deck.find("codex", "removed")["id"])
        mac.keyring.forget(mac.store)
        ledger = mac.keyring.load_ledger()
        self.assertEqual(ledger.held, {account_ref("codex", "adopted"): HeldMark(None, 1, None, "adopted"),
                                       account_ref("codex", "declined"): HeldMark(None, 2, None, "held"),
                                       "fedcba9876543210": HeldMark(None, 3, None, "held")})
        self.assertEqual(ledger.out, {account_ref("codex", "sent"): OutMark(None, 6, None),
                                      account_ref("codex", "delivered"): OutMark(None, 2, None),
                                      account_ref("codex", "given"): OutMark(None, 4, None),
                                      account_ref("codex", "removed"): OutMark(None, 1, None),      # 0: no link took it
                                      "0123456789abcdef": OutMark(None, 3, None)})
        self.assertEqual((ledger.epoch_floor, self.ring(mac).load_ledger()), (6, ledger))

    def test_which_mac_this_is(self):
        """A hash of the id that macOS has for the hardware. The real one is never asked for here."""
        uuid_, expected = bytes(range(16)), hashlib.sha256(b"AD2 link hw v1" + bytes(range(16))).hexdigest()

        def answers(raw, failed=0):
            def gethostuuid(into, wait):
                self.assertEqual((wait._obj.tv_sec, wait._obj.tv_nsec), (2, 0))     # with 0 it would wait for ever
                ctypes.memmove(into, raw, 16)
                return failed
            return mock.patch.object(hwid, "_gethostuuid", return_value=gethostuuid)

        with mock.patch.object(hwid, "safe_mode", return_value=False):
            for asked, hw in ((answers(uuid_), expected), (answers(uuid_, -1), None), (answers(bytes(16)), None),
                              (mock.patch.object(hwid, "_gethostuuid", side_effect=AttributeError("no such function")), None)):
                with asked:
                    self.assertEqual(hwid.hardware_hash(), hw)
        with mock.patch.object(hwid, "_gethostuuid", side_effect=AssertionError("the real one")):       # in safe mode
            self.assertEqual((hwid.hardware_hash(), Keyring(self.main.folder, keychain=self.keychain).hw), (hwid.MADE_UP,) * 2)

    def test_a_copied_mac_is_told_by_what_is_left_of_its_items(self):
        """The same folder and the same keychain on another Mac (§3.4, §0A A12, A13). An item that is gone, or one without
        `hw`, must not make an ordinary Mac of it, and a Mac that can't say which it is must not be taken for a copy."""
        mac, other, unknown = self.linked(self.main), "0e" * 32, object()
        mac.keyring.record(mac.store)
        own, items = mac.hw, dict(self.security.items)
        with mock.patch.object(hwid, "hardware_hash", return_value=None):
            nameless = Keyring(mac.folder, keychain=self.keychain)
            nameless.save(nameless.load())
            nameless._store_ledger(replace(nameless.load_ledger(), hw=None))
        without, mark = dict(self.security.items), {"mac": "Mac Studio", "hw": other}
        self.ring(mac).save(KeyringDoc.of(self.IDENTITY))
        joining = dict(self.security.items)

        def found(hw, *, secrets=items, ledger=items, copied=None):
            """(keys, data) there, with these two items (None: gone) and `link_meta.copied`."""
            self.security.items = {key: kept[key] for service, kept in ((keyring.SERVICE, secrets), (
                keyring.LEDGER_SERVICE, ledger)) if kept for key in kept if key[1] == service}
            mac.store.set_meta(copied=copied)
            before = dict(self.security.items), mac.store.all_meta()
            with mock.patch.object(hwid, "hardware_hash", return_value=None):
                ring = Keyring(mac.folder, keychain=self.keychain, hw=None if hw is unknown else hw)
            standing = ring.check(mac.store)
            self.assertEqual(ring.copied(mac.store), standing.keys == "copied")
            if standing.keys == "copied":
                self.assertFalse(ring.settled(mac.store))
                with self.assertRaises(ValueError):                                 # as this Mac's, it would hide the copy
                    ring.record(mac.store)
            self.assertEqual((self.security.items, mac.store.all_meta()), before)
            return standing.keys, standing.data

        for expected, hw, kept in (
                (("ok", "current"), own, {}), (("copied", "current"), other, {}),
                (("ok", "current"), own, {"copied": mark}),             # a folder from before its owner decided, put back
                (("copied", "ahead"), other, {"ledger": None}), (("copied", "current"), other, {"secrets": None}),
                (("missing", "ahead"), other, {"secrets": None, "ledger": None}),           # nothing says it any more ...
                (("ok", "ahead"), other, {"secrets": joining, "ledger": None}),             # (a join is in no link yet)
                (("copied", "ahead"), other, {"secrets": None, "ledger": None, "copied": mark}),            # ... but this
                (("copied", "current"), other, {"ledger": without}), (("copied", "current"), other, {"secrets": without}),
                (("ok", "ahead"), other, {"secrets": without, "ledger": without}),
                (("ok", "ahead"), unknown, {}), (("copied", "current"), unknown, {"copied": mark})):
            with self.subTest(hw="unknown" if hw is unknown else hw[:2], kept={name: value and "there" for name, value in
                                                                              kept.items()}):
                self.assertEqual(found(hw, **kept), expected)

        # Another Mac's folder, put here by hand over this one's: both items are this Mac's. With more steps than they
        # know it looks like a link whose last write is missing; but the keys of that one would be here already.
        for main, ledger in ((self.IDENTITY.mac, 3), (None, 3)):                    # this Mac is in a link, or was in one
            self.security.items = dict(items)
            ring = self.ring(mac)
            ring._store_ledger(replace(ring.load_ledger(), main=main))
            kept, there = dict(self.security.items), crypto.new_identity()
            mac.store.set_meta(mac=there.mac, main=there.mac, ledger=ledger, copied=None)
            self.assertEqual(found(own, secrets=kept, ledger=kept), ("copied", "ahead"))
            self.assertEqual(found(own, secrets=None, ledger=kept), ("copied", "ahead"))
            self.ring(mac).save(KeyringDoc.of(there, group="e5" * 16, role="main", carrier=RELAY))
            self.assertEqual(found(own, secrets=dict(self.security.items), ledger=kept), ("ok", "ahead"))
            self.assertEqual(found(other, secrets=dict(self.security.items), ledger=kept), ("copied", "ahead"))
            mac.store.set_meta(ledger=0)                                            # with fewer steps it is an older copy
            self.assertEqual(found(own, secrets=kept, ledger=kept)[1], "restored")

    def test_a_copied_mac_is_one_until_its_owner_decides(self):
        """What a join writes there changes nothing about it (§3.4). `forget` ends it, the last step of Use Them Here: also
        where the copied link had ended, and cut short after any of its writes."""
        for ended in (False, True):
            mac = self.linked(self.pro if ended else self.main, role="linked" if ended else "main", ledger=3)
            mac.store.set_account("codex", "lent", holder=self.PRO, status="lent", epoch=7)
            mac.keyring.record(mac.store)
            if ended:
                mac.keyring.forget(mac.store)
            theirs, mac.hw = mac.keyring.load_ledger(), "0e" * 32
            mac.restart()
            self.assertEqual((mac.keyring.check(mac.store).keys, mac.role), ("copied", "standalone"))
            mac.first_start()
            mac.keyring.save(KeyringDoc.of(crypto.new_identity()))                  # P2 of a join
            mac.keyring.reserve(mac.store, 5_000_000)
            mac.restart()
            self.assertEqual(mac.keyring.load_ledger(), replace(theirs, seq_block=5_000_000))
            self.assertEqual(mac.keyring.check(mac.store).keys, "copied")
            mac.keyring.delete()                                                    # ... that came to nothing
            mac.store.set_meta(copied={**mac.store.meta("copied"), "decided": True}, ledger=theirs.ledger - 1)
            self.refused("restored from a copy", mac.keyring.forget, mac.store)     # an older folder is put right first (C2)
            mac.store.set_meta(ledger=theirs.ledger)                                # C3 of §6.11, and then:
            for owner, name in ((keychain, "set_bytes"), (LinkStore, "forget_link"), (Keyring, "delete")):
                with mock.patch.object(owner, name, side_effect=RuntimeError("power cut")), self.assertRaises(RuntimeError):
                    mac.keyring.forget(mac.store)
                mac.restart()
                # Until its link tables are empty the start looks at `decided` and calls `forget` once more.
                self.assertEqual("copied" in mac.store.all_meta(), owner is not Keyring)
            mac.keyring.forget(mac.store)
            mac.restart()
            standing = mac.keyring.check(mac.store)
            self.assertEqual((standing.keys, standing.data, standing.doc), ("none", "none", None))
            self.assertEqual(standing.ledger, LedgerDoc(theirs.mac, None, theirs.ledger + 1, 5_000_000, 7, {}, {
                account_ref("codex", "lent"): OutMark(None, 7, None)}, {}, mac.hw))
            self.assertEqual(mac.store.all_meta(), {"ledger": theirs.ledger + 1, "epoch_floor": 7})

        mac.store.set_meta(copied={"mac": None, "hw": mac.hw})                      # only the database says so, and no link
        self.security.items.clear()
        mac.restart()
        self.assertEqual(mac.keyring.check(mac.store).keys, "copied")
        mac.keyring.forget(mac.store)
        self.assertEqual((mac.keyring.check(mac.store).keys, self.security.items), ("none", {}))

    def test_what_came_with_a_copied_mac_is_not_put_right_there(self):
        """The folder that came to another Mac was an older one itself. Its first start there needs to know which sign-ins
        are out of date; after that each one with the mark waits for the owner, and one made there since is left alone.
        Put back once the owner has decided, the mark says nothing any more, and the item does (§6.11, §0A A13)."""
        for mac, role in ((self.main, "main"), (self.pro, "linked")):
            self.linked(mac, role=role, ledger=5)
            own, ids = mac.store.meta("mac"), {name: mac.sign_in(name) for name in ("Back", "Away", "Own")}
            mac.store.set_account("codex", "Back", holder=own, status="held", epoch=2)
            mac.store.set_account("codex", "Away", holder=self.PRO, status="lent", epoch=3)
            mac.deck.update(ids["Away"], owner="moved")
            mac.keyring.record(mac.store)
            ids["Older"] = mac.sign_in("Older")         # removed since, so no item names it
            mac.deck.update(ids["Away"], owner="v2")
            mac.store.set_meta(ledger=4)
            right = {"Back": "here", "Away": "away", **({} if role == "main" else {"Own": "here", "Older": "away"})}
            check = lambda: mac.keyring.check(mac.store, mac.epoch_of)              # noqa: E731
            self.assertEqual((check().keys, self.rows(mac, check())), ("ok", right))
            mac.hw = "0e" * 32
            mac.restart()
            mac.store.set_meta(copied={"mac": "Old Mac", "hw": "1d" * 32})          # it was a copy itself, undecided
            self.assertEqual((check().keys, check().data, self.rows(mac, check())), ("copied", "restored", right))
            mac.first_start()
            mac.deck.update(ids["Away"], flags={"copied": None})                    # no mark
            mac.deck.update(ids["Back"], owner="v2", flags={})                      # signed in to there since
            mac.sign_in("New")
            self.assertEqual((check().data, self.rows(mac, check())), ("restored", {"Away": "away"}))
            ledger = mac.keyring.load_ledger()          # the owner decides, Own goes, and then this folder is put back
            mac.keyring._store_ledger(replace(ledger, hw=mac.hw, held={account_ref("codex", "Back"): ledger.held[
                account_ref("codex", "Back")]}))
            mac.deck.update(ids["Back"], owner="moved", flags={"copied": True})
            self.assertEqual((check().keys, self.rows(mac, check())), ("ok", {"Back": "here", "Away": "away", **(
                {"Own": "here", "Older": "here"} if role == "main" else {"Own": "away", "New": "away"})}))

    def test_what_a_linked_mac_is_believed(self):
        """Epochs only go up, so a Mac that names one far ahead could use them all up (§4.3, §0A A10, A12)."""
        store, step = self.linked(self.main).store, protocol.EPOCH_STEP_MAX
        store.raise_epoch_floor(100)

        def says(floor, **epochs):
            parts = {part: [{"epoch": epochs[part]}] if part in epochs else [] for part in ("moves", "answers", "holdings")}
            return keyring.believable(store, self.PRO, {"floor": floor, **parts})

        for heard, most in ((None, protocol.FLOOR_FIRST_MAX), (self.now, 100 + step)):      # a new one, once: its last
            store.update_peer(self.PRO, heard=heard)                                        # Main Mac may have got that far
            self.assertEqual([says(floor) for floor in (0, 100 + step, most, most + 1)], [True, True, True, False])
            for part in ("moves", "answers", "holdings"):
                above = max(100, most if heard is None else 0) + step                       # measured from the same note
                said = most if heard is None else 100
                self.assertEqual([says(said, **{part: epoch}) for epoch in (above, above + 1)], [True, False], part)
        self.assertEqual(store.epoch_floor(), 100)

    def test_a_note_number_never_repeats(self):
        mac, block = self.linked(self.main), protocol.SEQ_BLOCK
        counter = NoteCounter(mac.keyring, mac.store)
        self.security.answer = 36
        self.refused("locked", NoteCounter(self.ring(mac), mac.store).next)          # no block reserved, no number
        self.security.answer = None
        with mock.patch.object(LinkStore, "raise_seq_block", side_effect=RuntimeError("power cut")):
            with self.assertRaises(RuntimeError):
                counter.next()
        self.assertEqual((self.ring(mac).load_ledger().seq_block, mac.store.seq_block()), (block, 0))      # the item first
        self.assertEqual(self.ring(mac).record(mac.store).seq_block, block)          # and it never goes down
        self.assertEqual([counter.next(), counter.next()], [1, 2])
        self.assertEqual((self.ring(mac).load_ledger().seq_block, mac.store.seq_block()), (block, block))
        calls = len(self.security.calls)
        for _ in range(50):
            last = counter.next()
        self.assertEqual(len(self.security.calls), calls)                            # the keychain is asked once a block
        mac.store.set_meta(seq_block=None)                                           # an older copy of the database
        after = NoteCounter(self.ring(mac), mac.store)
        self.assertGreater(after.next(), last)
        after.jump(last)                                                             # an echo below: nothing
        self.assertEqual(after.next(), block + 2)
        after.jump(7 * block)                                                        # this Mac was put back whole
        self.assertEqual((after.next(), self.ring(mac).load_ledger().seq_block), (7 * block + 1, 8 * block))
        self.ring(mac).reserve(mac.store, 5)
        self.assertEqual(self.ring(mac).load_ledger().seq_block, 8 * block)
        most = 7 * block + 1 + (1 << 32)
        self.assertEqual([after.believes(echo) for echo in (0, most, most + 1, 1 << 62)], [True, True, False, False])
        for echo in (most + 1, 1 << 62, 1 << 80):                                    # nobody can use the numbers up
            after.jump(echo)
        self.assertEqual(after.next(), 7 * block + 2)
        after.jump(most)
        last = after.next()
        self.assertEqual(last, most + 1)
        with mock.patch.object(after, "_last", protocol.SEQ_MAX - 5):                # what the database can keep ends there
            self.assertEqual([after.believes(protocol.SEQ_MAX + n) for n in (0, 1)], [True, False])
        key = next(key for key in self.security.items if key[1] == keyring.LEDGER_SERVICE)
        del self.security.items[key]                                                 # only the database knows now
        self.assertGreater(self.ring(mac).record(mac.store).seq_block, last)
        del self.security.items[key]
        self.assertGreater(NoteCounter(self.ring(mac), mac.store).next(), last)


class RestoreTests(LinkTestCase):
    """Copies of the data folder, put back by hand (§6.11, §0A A9). What `check` says then is all that Moves.restore gets,
    and after the end of a link `forget` is its last step."""

    def copies(self):
        return [mac.copied() for mac in (self.main, self.pro)]

    def found(self, mac, copy, keys, **rows):
        """That copy is put back, and it is an older one, with these rows to put right."""
        standing = mac.put_back(copy)
        self.assertEqual((standing.keys, standing.data, self.rows(mac, standing)), (keys, "restored", rows))
        return standing

    def part(self, *kept):
        """MacBook Pro unlinks and keeps those accounts. Then Stop Linking, as no Linked Mac is left (§6.8). Answers copies
        made in the middle of it."""
        self.main.store.remove_peer(self.pro.store.meta("mac"))
        for name in kept:
            self.main.store.set_account("codex", name, holder=None, status="kept")
        self.main.raise_ledger()
        for mac in (self.main, self.pro):
            mac.connect(None)
            mac.store.set_meta(status="leaving")
        copies = self.copies()
        for mac in (self.main, self.pro):
            mac.end_rows()
            mac.keyring.forget(mac.store)
        return copies

    def test_a_copy_from_before_the_end_of_a_link(self):
        """MacBook Pro keeps Kept, the link ends, and in an older copy Kept is usable on the Main Mac as well."""
        self.save(self.main, "Work", "Kept", "Own")
        self.save(self.pro, "Mine")
        unlinked = self.copies()
        self.link()
        for name in ("Work", "Kept"):
            self.moved(name, self.main, self.pro)
        lent = self.copies()
        self.moved("Work", self.pro, self.main)
        self.save(self.pro, "Later")            # signed in by hand, and the link ends before it has a link row
        last, leaving = self.copies(), self.part("Kept")
        self.assertEqual([self.ring(mac).stamped() for mac in (self.main, self.pro)], [True, True])    # forget's barrier
        ended, items, kept = self.copies(), dict(self.security.items), account_ref("codex", "Kept")
        self.assertEqual([self.main.deck.find("codex", name)["owner"] for name in ("Work", "Kept", "Own")], ["v2"] * 3)

        away = {"Work": "old", "Kept": "signin"}        # Own was never lent: it is as it was in the copy, on either role
        for mac, copy, lost, rows in (
                (self.main, unlinked[0], [], away), (self.main, lent[0], [], away),
                (self.main, last[0], [], {"Work": "here", "Kept": "signin"}),
                (self.pro, unlinked[1], [kept], {"Mine": "here"}),
                (self.pro, lent[1], [], {"Work": "signin", "Kept": "here", "Mine": "here"}),
                (self.pro, last[1], [], {"Work": "signin", "Kept": "here", "Mine": "here"}),
                (self.main, None, [account_ref("codex", "Work")], {})):             # a new, empty folder
            standing = self.found(mac, copy, "none", **rows)
            self.assertEqual((standing.lost, standing.removed), (lost, []))
            mac.keyring.forget(mac.store)
            standing = mac.keyring.check(mac.store)
            self.assertEqual((standing.keys, standing.data), ("none", "none"))
            self.assertEqual(mac.store.all_meta(), {"ledger": standing.ledger.ledger, "epoch_floor": 3})
        for mac, n in ((self.main, 0), (self.pro, 1)):
            standing = mac.put_back(leaving[n])         # "leaving", so the start ends that link once more
            self.assertEqual((standing.data, standing.rows), ("current", {}))
            mac.keyring.forget(mac.store)
            self.assertEqual(mac.keyring.check(mac.store).data, "none")
            self.assertEqual((mac.put_back(ended[n]).data, self.security.items), ("none", items))

        # AccountDeck put the database back itself: the vault beside it is today's, and so is each sign-in in it. Only
        # `link-sync` with the item's number says so (N62), which the end of a link writes as well (A27): a whole folder
        # put back by hand has the copy's own.
        self.main.put_back(lent[0])
        self.main.deck.set_setting(DB_RESTORED, {"at": 1})
        self.assertEqual(self.rows(self.main, self.main.keyring.check(self.main.store)), away)
        self.main.keyring.forget(self.main.store)                                   # the last step of putting it right
        self.assertTrue(self.ring(self.main).stamped())
        self.assertEqual(self.rows(self.main, self.main.put_back_database(lent[0])), away)        # the mark isn't in it
        self.main.deck.set_setting(DB_RESTORED, {"at": 1})
        self.assertEqual(self.rows(self.main, self.main.keyring.check(self.main.store)), dict.fromkeys(away, "here"))

    def test_the_next_link_knows_what_the_last_one_gave_away(self):
        """MacBook Pro keeps Kept and Gone, the owner removes Gone from the Main Mac, and the two are linked again."""
        self.save(self.main, "Work", "Kept", "Gone", "Own")
        self.save(self.main, "PC", owner="on_pc")
        self.save(self.pro, "Mine")
        self.link()
        for name in ("Work", "Kept", "Gone"):
            self.moved(name, self.main, self.pro)
        self.moved("Work", self.pro, self.main)
        copies, before = self.copies(), [mac.keyring.load_ledger() for mac in (self.main, self.pro)]
        leaving = self.part("Kept", "Gone")
        self.main.deck.remove(self.main.deck.find("codex", "Gone")["id"])
        kept = self.main.deck.find("codex", "Kept")["id"]
        self.main.deck.update(kept, owner="moved")                                  # whatever froze it since
        self.main.vault.put(kept, {"login": "the one that MacBook Pro has"})
        self.main.pairing.setup(RELAY, SETUP)
        self.assertFalse(self.main.vault.path(kept).exists())
        self.assertEqual(self.main.store.seq_block(), self.main.keyring.load_ledger().seq_block)
        self.link()
        # Its accounts have their rows at once, each at an epoch that no older copy has. PC was never the link's business.
        self.assertEqual(self.links(self.main), {"Work": ("main", "held", 5), "Kept": (None, "signin", 2)})
        self.assertEqual(self.links(self.pro), {"Mine": ("pro", "unmerged", 5), "Kept": ("pro", "unmerged", 6),
                                                "Gone": ("pro", "unmerged", 7)})
        work = self.main.store.account("codex", "Work")
        self.assertEqual(work["main_id"], self.main.deck.find("codex", "Work")["id"])
        self.main.raise_ledger()                                                    # and a step later ...
        ledger = self.main.keyring.load_ledger()
        self.assertEqual({ref: mark.epoch for ref, mark in ledger.out.items()},                     # ... Gone is not forgotten
                         {account_ref("codex", name): epoch for name, epoch in (("Gone", 3), ("Kept", 2), ("PC", 0))})
        for mac, old in zip((self.main, self.pro), before):
            new = mac.keyring.load_ledger()
            self.assertGreater(new.ledger, old.ledger + 1)
            self.assertGreaterEqual((new.seq_block, new.epoch_floor), (old.seq_block, old.epoch_floor))
        now, rows = self.copies(), (dict(Work="old", Kept="signin", Gone="signin"),
                                    dict(Work="signin", Kept="old", Gone="old", Mine="old"))
        for mac, copy, found in zip((self.main, self.pro), copies, rows):
            self.found(mac, copy, "ok", **found)
        self.assertEqual([mac.put_back(copy).data for mac, copy in zip((self.main, self.pro), now)], ["current"] * 2)
        # MacBook Pro has no account Work, so no link row for it either, but knows that it gave it away. A new sign-in of it
        # made there goes to the Main Mac, and until that has an answer, the item has to say by which move.
        macs, ref = [mac.store.meta("mac") for mac in (self.pro, self.main)], account_ref("codex", "Work")
        self.pro.raise_ledger()
        self.assertEqual(self.pro.keyring.load_ledger().out, {ref: OutMark(None, 4, None)})
        self.pro.store.add_move(MOVE, kind="deliver", provider="codex", identity="Work", giver=macs[0], receiver=macs[1],
                                epoch=9, side="giver", state="freezing")
        self.pro.store.set_move(MOVE, "sent")
        self.pro.raise_ledger()
        self.assertEqual(self.pro.keyring.load_ledger().out, {ref: OutMark(macs[1], 9, MOVE)})
        self.part()                             # and a copy from the last moment of the first link, after the second one
        self.found(self.main, leaving[0], "none", **rows[0])

    def test_a_copy_from_before_an_account_changed_hands(self):
        """The copy has Work with sign-in A. Work goes to MacBook Pro, which is removed and still has A. Here it is signed
        in again. The item says that Work is here, and so it is, but not with A."""
        self.save(self.main, "Work", "Back", "Lost")
        self.link()
        self.moved("Back", self.main, self.pro)
        self.moved("Back", self.pro, self.main)
        copy, pro = self.main.copied(), self.pro.store.meta("mac")
        store = self.main.store
        for name in ("Work", "Lost"):
            self.moved(name, self.main, self.pro)
            store.set_account("codex", name, holder=None, status="signin")
        store.remove_peer(pro)
        self.main.raise_ledger()
        self.main.deck.update(self.main.deck.find("codex", "Work")["id"], owner="v2")
        store.set_account("codex", "Work", holder=store.meta("mac"), status="held", epoch=store.next_epoch())
        self.main.raise_ledger()
        today = (self.main.folder / keyring.STAMP).read_bytes()
        standing = self.found(self.main, copy, "ok", Work="old", Back="here", Lost="signin")
        self.assertEqual((standing.lost, standing.removed), ([], [pro]))
        self.main.deck.set_setting(DB_RESTORED, {"at": 1})                          # in a folder put back by hand
        self.assertEqual(self.rows(self.main, self.main.keyring.check(self.main.store)),
                         {"Work": "old", "Back": "here", "Lost": "signin"})
        (self.main.folder / keyring.STAMP).write_bytes(today)                       # only the database is old
        self.assertEqual(self.rows(self.main, self.main.keyring.check(self.main.store)),
                         {"Work": "here", "Back": "here", "Lost": "signin"})

    def test_a_sign_in_is_asked_itself_which_holding_it_is_from(self):
        """Often only the database is put back, beside today's vault (§6.11, §0A A11). So the epoch beside the sign-in counts,
        and the link row only where an older AccountDeck has saved one without it."""
        work = self.main.sign_in("Work")
        self.link()
        copy = self.main.copied()
        for giver, receiver in ((self.main, self.pro), (self.pro, self.main)):
            self.moved("Work", giver, receiver)                                     # here again, at epoch 2
        vault = shutil.copytree(self.main.folder / "vault", self.paths.temp_root / "today's vault")
        today = (self.main.folder / keyring.STAMP).read_bytes()
        self.found(self.main, copy, "ok", Work="old")
        shutil.copytree(vault, self.main.folder / "vault", dirs_exist_ok=True)
        (self.main.folder / keyring.STAMP).write_bytes(today)                       # the folder is today's
        self.assertEqual(self.main.keyring.check(self.main.store, self.main.epoch_of).rows, {work: "here"})
        for saved, linked, put_back, what in (
                (2, 1, False, "here"), (1, 2, False, "old"), (1, 2, True, "old"), (3, 2, False, "old"),
                (None, 2, False, "here"), (None, 1, False, "old"), (None, 3, False, "old"), (None, None, False, "old"),
                (None, None, True, "here")):
            with self.subTest(saved=saved, linked=linked, put_back=put_back):
                self.main.store.drop_account("codex", "Work")
                if linked is not None:
                    self.main.store.set_account("codex", "Work", status="held", epoch=linked)
                self.main.deck.set_setting(DB_RESTORED, {"at": 1} if put_back else None)
                self.assertEqual(self.main.keyring.check(self.main.store, lambda row: saved).rows, {work: what})
        (self.main.folder / keyring.STAMP).write_bytes(b"1\n")                     # a folder put back by hand after all
        self.assertEqual(self.main.keyring.check(self.main.store, lambda row: None).rows, {work: "old"})

    def test_the_mark_of_a_database_put_back_counts_beside_todays_folder_only(self):
        """`db_restored` says that the vault beside the database is today's. A start believes it only when the number in
        `link-sync` is the ledger item's (§6.11; N62, §0A A19 point 5): a folder put back by hand whose database
        AccountDeck then replaced has an older one. A file that is missing, empty or unreadable, or holds anything but
        ASCII digits and the white space around them, is behind. `stamped` says so to the moves (A23 point 1)."""
        self.save(self.main, "Work")
        self.link()
        copy = self.main.copied()
        self.moved("Work", self.main, self.pro)
        self.moved("Work", self.pro, self.main)
        path, number = self.main.folder / keyring.STAMP, self.main.keyring.load_ledger().ledger
        self.assertEqual((path.read_bytes(), keyring.stamp(self.main.folder), self.main.keyring.stamped()),
                         (f"{number}\n".encode(), number, True))
        self.found(self.main, copy, "ok", Work="old")
        self.main.deck.set_setting(DB_RESTORED, {"at": 1})
        for content, believed in (
                (None, True), (f"{number}\n", True), (f"{number}", True), (f" {number}\r\n", True), (f"0{number}", True),
                (f"{number - 1}\n", False), (f"{number + 1}\n", False), (b"", False), (b"\n", False), (b"-0", False),
                (f"+{number}", False), (f"{number}\n\n{number}", False), (f"{number}.0", False), (f"{number}\x00", False),
                ("٣", False), (f"{number}".rjust(keyring._STAMP_MAX, "0"), False), (b"\xff\xfe", False), ("gone", False),
                ("folder", False)):
            with self.subTest(content=content):
                if path.is_dir():
                    path.rmdir()
                if content == "gone":
                    path.unlink(missing_ok=True)
                elif content == "folder":
                    path.unlink(missing_ok=True)
                    path.mkdir()                                                    # open() fails: unreadable
                elif content is not None:
                    path.write_bytes(content if isinstance(content, bytes) else content.encode())
                else:
                    path.write_text(f"{number}\n")
                self.assertEqual(self.ring(self.main).stamped(), believed)
                self.assertEqual(self.rows(self.main, self.main.keyring.check(self.main.store)),
                                 {"Work": "here" if believed else "old"})
        path.rmdir()
        self.main.deck.set_setting(DB_RESTORED, None)
        path.write_text(f"{number}\n")
        self.assertEqual(self.rows(self.main, self.main.keyring.check(self.main.store)), {"Work": "old"})  # no mark
        alone = self.mac("Mac mini")
        (alone.folder / keyring.STAMP).write_text("0\n")
        self.assertEqual((keyring.stamp(alone.folder), alone.keyring.stamped()), (0, False))        # no item

    def ring(self, mac):
        return Keyring(mac.folder, keychain=self.keychain, hw=mac.hw)

    def test_a_linked_mac_remembers_what_it_gave_back(self):
        """MacBook Pro has given Work back. One copy of its folder is from before Work, Mine and New came, in the other one
        Work is still there, and that copy's link row says so too. They are put back in turn, and once more after the link's
        end. Whatever the wrong copy doesn't know is here again with the right one."""
        self.save(self.main, "Work")
        self.save(self.pro, "PC", owner="on_pc")
        first, store = self.pro.copied(), self.pro.store
        self.pro.deck.remove(self.pro.deck.find("codex", "PC")["id"])
        self.link()
        store.set_account("codex", "Mine", holder=None, status="signin", epoch=store.next_epoch())      # an earlier link's
        before = self.pro.copied()
        self.save(self.pro, "Mine", "New")
        store.set_account("codex", "Mine", holder=store.meta("mac"), status="adopted", epoch=store.next_epoch())
        self.main.store.raise_epoch_floor(store.epoch_floor())
        self.moved("Work", self.main, self.pro)
        during = self.pro.copied()
        self.moved("Work", self.pro, self.main)
        work, main = account_ref("codex", "Work"), self.main.store.meta("mac")
        self.found(self.pro, first, "ok")       # the item doesn't know PC: its sign-in may be on its way from there
        for copy in (before, during, during, before):
            right = {} if copy is before else {"Work": "away", "Mine": "here", "New": "here"}
            standing = self.found(self.pro, copy, "ok", **right)
            self.assertEqual(standing.ledger.out, {work: OutMark(main, 4, None)})
            self.assertEqual(standing.lost, [] if right else [account_ref("codex", name) for name in ("Mine", "New")])
            if right:
                self.pro.deck.update(self.pro.deck.find("codex", "Work")["id"], owner="moved")
                self.pro.store.set_account("codex", "Work", holder=main, epoch=4)
            self.pro.store.set_meta(ledger=standing.ledger.ledger)
            self.pro.raise_ledger()
        self.part()
        self.found(self.pro, during, "none", Work="signin", Mine="here")

    def test_an_account_removed_between_two_links_is_not_forgotten(self):
        """MacBook Pro kept Work, and the Main Mac signed in to it again. Removed there once the link is over, it has no row
        when the two are linked again, and an old copy still has the sign-in that MacBook Pro has."""
        self.save(self.main, "Work")
        self.link()
        copy = self.main.copied()
        self.moved("Work", self.main, self.pro)
        self.part("Work")
        self.main.pairing.setup(RELAY, SETUP)
        self.main.raise_ledger()
        self.assertEqual(self.links(self.main), {"Work": ("main", "held", 2)})
        self.assertEqual(self.main.epoch_of(self.main.deck.find("codex", "Work")), 2)
        last = self.main.copied()
        self.main.store.set_meta(status="leaving")
        self.main.connect(None)
        self.main.keyring.forget(self.main.store)
        self.main.deck.remove(self.main.deck.find("codex", "Work")["id"])
        self.link()
        self.main.raise_ledger()
        self.assertEqual(self.found(self.main, copy, "ok", Work="old").ledger.held,
                         {account_ref("codex", "Work"): HeldMark(None, 2, None, "held")})
        self.found(self.main, last, "ok", Work="here")

    def test_what_is_away_stays_known_after_a_copy_that_is_too_old(self):
        """The first copy is from before Work was added, the second one has it. MacBook Pro has it all the time."""
        too_old = self.main.copied()
        self.save(self.main, "Work")
        self.link()
        better = self.main.copied()
        self.moved("Work", self.main, self.pro)
        standing = self.found(self.main, too_old, "ok")
        doc, ledger, store = standing.doc, standing.ledger, self.main.store         # the last step of Moves.restore:
        store.set_meta(group=doc.group, role=doc.role, mac=doc.mac, main=ledger.main, carrier=doc.carrier, status="active",
                       seq_block=ledger.seq_block, epoch_floor=ledger.epoch_floor, ledger=ledger.ledger)
        for mac, peer in ledger.peers.items():
            store.add_peer(mac, name=peer.name, role="linked", x25519=peer.x25519, ed25519=peer.ed25519, pv_min=1, pv_max=1)
        self.assertEqual(self.main.keyring.check(store).data, "current")
        self.main.raise_ledger()
        self.assertEqual(self.main.keyring.load_ledger().out, ledger.out)
        self.found(self.main, better, "ok", Work="away")
        self.main.put_back(too_old)
        self.save(self.main, "Work")            # a new sign-in of it here ends that
        store = self.main.store
        store.set_meta(group=doc.group, role=doc.role, mac=doc.mac, main=ledger.main, ledger=99)
        store.set_account("codex", "Work", holder=doc.mac, status="held", epoch=9)
        self.assertEqual(self.main.keyring.record(store).out, {})

    def test_an_account_still_on_a_pc_is_left_alone(self):
        """Such a row has no sign-in until the PC hands it over (move_import.py), which no link knows of: what is in the
        vault for it may have come after the copy, or just before the row was to say so."""
        self.save(self.main, "PC", "Removed", owner="on_pc")
        self.link()
        copy, marks = self.main.copied(), {account_ref("codex", name): OutMark(None, 0, None) for name in ("PC", "Removed")}
        self.main.raise_ledger()
        self.assertEqual(self.main.keyring.load_ledger().out, marks)
        now = self.main.copied()
        self.found(self.main, copy, "ok")
        self.main.put_back(now)
        row, removed = self.main.deck.find("codex", "PC")["id"], account_ref("codex", "Removed")
        for owner, out in (("v2", {removed: marks[removed]}), ("on_pc", marks)):    # once it has come, it is no business of
            self.main.deck.update(row, owner=owner)                                 # the link's: no copy takes it away
            self.main.raise_ledger()
            self.assertEqual(self.main.keyring.load_ledger().out, out)
        self.main.keyring.forget(self.main.store)                                   # nor does the end of the link change that
        self.assertEqual(self.main.keyring.load_ledger().out, marks)
        self.found(self.main, copy, "none")
        self.main.deck.update(row, owner="v2")                                      # usable in the copy, frozen since: that
        self.assertEqual(self.main.keyring.check(self.main.store).rows, {row: "away"})          # was an earlier link
        self.main.keyring.forget(self.main.store)
        self.main.deck.remove(self.main.deck.find("codex", "Removed")["id"])
        self.main.pairing.setup(RELAY, SETUP)                                       # its sign-in has come, the other's not
        self.assertEqual(list(self.main.keyring.load_ledger().out), [removed])


class ReviewTests(RigTestCase):
    """§7.4 K1 on the made-up Macs of tests/link_rig.py, with the real LinkService, whose ctl says `review` while the plan
    waits, and the real Moves, which read it on the Main Mac. RigLink's ctl says nothing of it."""
    service = LinkService

    def test_a_mac_whose_plan_waits_is_lent_nothing_until_it_is_confirmed(self):
        """A lend to it is refused, "Review this Mac’s accounts first.", and goes once the owner has confirmed the plan
        there."""
        rig = self.rig(moves=Moves)
        main, air = rig.mac("Main"), rig.mac("Air")
        main.add("claude_cli", "home@example.test", live=True)
        work = main.add("claude_cli", "work@example.test")
        rig.link(main, air, review=True)                # the Air has no account of its own: its plan has no rows
        self.assertIn(air.link.store.meta("merge")["state"], ("waiting", "ready"))
        self.assertIs(main.link.store.peer(air.id)["info"]["review"], True)        # its ctl said so
        self.assertEqual(rig.lend(work, air), {"refused": REVIEW})
        rig.run()
        self.assertEqual(rig.where(work)["on"], ["Main"])
        merge.confirm(air.link, merge.rows(air.link, air.link.deck))       # as the owner does on the Air
        rig.run()
        self.assertIs(main.link.store.peer(air.id)["info"]["review"], False)
        self.assertIn("move", rig.lend(work, air))
        rig.run()
        air.tick()
        self.assertEqual(rig.where(work)["on"], ["Air"])
        rig.nothing_lost()


class RealKeychainTests(unittest.TestCase):
    """Both items through /usr/bin/security, in a keychain file made for this test."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        procs.register_test_root(self.root)
        self.keychain, password = self.root / "test.keychain-db", uuid.uuid4().hex
        self.before = self.security("list-keychains", "-d", "user")
        for args in (["create-keychain", "-p", password], ["set-keychain-settings"], ["unlock-keychain", "-p", password]):
            self.security(*args, str(self.keychain), check=True)
        self.addCleanup(self.clean)

    @staticmethod
    def security(*args, check=False):
        return subprocess.run([keychain.SECURITY, *args], capture_output=True, text=True, timeout=30, check=check).stdout

    def clean(self):
        self.security("delete-keychain", str(self.keychain))
        self.assertEqual(self.security("list-keychains", "-d", "user"), self.before, "the search list must not change")

    def test_both_items_come_back_as_written(self):
        ring = Keyring(self.root / "data", keychain=self.keychain, hw=HW)
        self.assertEqual((ring.load(), ring.load_ledger()), (None, None))
        doc = KeyringDoc.of(crypto.new_identity(), relay_token=b"\x66" * 32, group="e5" * 16, role="linked",
                            carrier={"kind": "folder", "path": "/Users/me/Büro \"x\" \\ y"}, hw=HW)
        ring.save(replace(doc, hw=None))        # whose it is says the keyring, not the caller
        # More than one stdin line holds, so the route through `-X` is taken too.
        ledger = LedgerDoc(doc.mac, "b2" * 16, 3, 1_000_000, 9, {"b2" * 16: PeerMark("Büro", b"\1" * 32, b"\2" * 32)}, {}, {
            uuid.uuid4().hex[:16]: HeldMark("b2" * 16, n, uuid.uuid4().hex, "held") for n in range(120)})
        ring._store_ledger(ledger)
        again = Keyring(self.root / "data", keychain=self.keychain)
        self.assertEqual((again.load(), again.load_ledger()), (doc, ledger))
        self.assertEqual(again.load().identity.ed25519_public, doc.identity.ed25519_public)
        self.assertEqual(Keyring(self.root / "other", keychain=self.keychain).load(), None)      # each data folder its own
        again.delete()
        again.delete()
        again = Keyring(self.root / "data", keychain=self.keychain)
        self.assertEqual((again.load(), again.load_ledger()), (None, ledger))       # nothing deletes the ledger item


if __name__ == "__main__":
    unittest.main()
