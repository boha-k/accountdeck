"""Two Macs becoming one link (SPEC §4.6-4.7) and what each keeps in its keychain (§3.4, §0A A2).

Pairing: both end with each other's keys; someone between them, or with a copy of the invite, does not get in; the new Mac
does not link to somebody who put their own invite in the Main Mac's place; a step that fails is finished later or leaves
nothing. Keyring: no secret reaches a command line, no note number repeats, and a data folder put back from a copy is
told from a crash, with what each account must become.

The Macs here are small stand-ins with only the names LinkService offers, over the real Store and the real keychain code;
`security` runs in memory, except in the one test on a keychain file of its own. Most tests use a carrier of their own,
which can fail at any step and shows what the relay would know; CarrierTests uses the real ones."""
import base64
from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

from tests.helpers import SyntheticTestCase
from tests.test_antigravity_store import FakeSecurity

from accountdeck import contract, diagnostics, procs
from accountdeck.config import Settings
from accountdeck.core import DeckError, Store
from accountdeck.link import crypto, keyring, pairing, protocol
from accountdeck.link.carrier import Carrier, CarrierError, FolderCarrier, InboxItem, MemoryCarrier, MemoryHub
from accountdeck.link.fake_relay import FakeRelay
from accountdeck.link.keyring import HeldMark, Keyring, KeyringDoc, LedgerDoc, NoteCounter, OutMark, PeerMark, account_ref
from accountdeck.link.pairing import Pairing
from accountdeck.link.relay import RelayCarrier
from accountdeck.link.store import LinkStore
from accountdeck.platform import keychain
from accountdeck.platform.keychain import KeychainError

SETUP, RELAY = "made-up-setup-token", {"kind": "relay", "url": "https://relay.example.test"}
MOVE, OTHER = "c3" * 16, "d4" * 16
# The two keychain items, made from keyring.py's docstring by a separate script. The second may come out of another zlib
# in other bytes, so it is only read; both must always be readable: they are what a later version finds.
DOC = (b'{"v":1,"mac":"a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1","x25519":"ERERERERERERERERERERERERERERERERERERERERERE",'
       b'"ed25519":"EhISEhISEhISEhISEhISEhISEhISEhISEhISEhISEhI","relay_token":"ZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmZmY",'
       b'"group":"e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5","role":"main","carrier":{"kind":"relay","url":"https://relay.example.test"}}')
LEDGER = base64.b64decode(
    "eNqNkM1uwjAQhF+l2vMe7PyQ4FspqGorEIhyCj4Y2yEUF7cJASHUd8cYiUOjVvbqO6x3dmTPGQ7AKMKnkMDAiueqwwyu483uv7nRaq1rYBlC"
    "o7+BRcQfhNJY6+5ThC+t6wZYUUBTv506rJ3LWMiBtduHaW1d9zIfVYFc1ZvgcmoVh5YEjgXQyfuiw6MzGixbQkp5e/Bp/BGIU78+zbaBAO5a"
    "YzhHsO3eR0hoFCdpL8v7YiWVLgEJuoyP+XTY4eh/8GuD3DwxultX2ijvXWolV6KfZ700iSPqlBQT/DsCv8j5zwV6TLSf")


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
        if invite and mac not in members and sum(name.startswith("invite-") for name in members) >= 2:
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
    """A LinkService of which only the names pairing may use exist, and its link thread's turn."""

    def __init__(self, name, relay, folder, keychain_file, clock):
        self._name, self.relay, self.clock = name, relay, clock
        self.folder, self.keychain_file = folder, keychain_file
        self.deck = Store(folder, clock=clock)
        self.engine = SimpleNamespace(owns_login=True, clock=clock, store=self.deck, bump=lambda: None,
                                      prefs=Settings({}, home=folder))
        self.moves = SimpleNamespace(receive_key=lambda: {"id": "0f" * 8, "pub": base64.b64encode(b"\7" * 32).decode()})
        self.store, self.carrier, self.unsent, self.dropped = LinkStore(self.deck), None, False, []
        self.restart()

    def restart(self):
        """What a restart leaves: the database and the keychain."""
        self.keyring = Keyring(self.folder, keychain=self.keychain_file)
        self.counter, self.pairing, self.role = NoteCounter(self.keyring, self.store), Pairing(self), self.store.role()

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
        self.carrier, self.role = carrier, self.store.role()

    def raise_ledger(self):
        if self.keyring.settled(self.store):
            self.store.bump_ledger()
        self.keyring.record(self.store)

    def send_soon(self):
        self.unsent = True

    def turn(self):
        """One turn of the link thread. True when something came or went."""
        items, before = [], self.relay.version
        if self.unsent and self.carrier is not None:
            self.unsent = False
            for peer in self.store.peers():
                self.carrier.put(peer["mac"], "ctl", self.ctl(peer))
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
            **protocol.base(mac=identity.mac, name=self._name, app="2.4.0"), "pv_range": [1, 1],
            "echo": {"ctl": 0, "deck": 0}, "otk": self.moves.receive_key(), "presence": {"watching": False, "idle_s": None},
            "moves": [], "answers": [], "holdings": []})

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
        self.addCleanup(mac.deck.close)
        return mac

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


class PairingTests(LinkTestCase):
    def test_two_macs_pair_and_each_keeps_the_other(self):
        for provider, identity in (("claude_cli", "u-1"), ("codex", "acct-1"), ("claude", "desk")):
            self.pro.deck.save_account(provider, identity, "Work", "work@example.test")
        self.pro.deck.update(self.pro.deck.save_account("codex", "acct-2", "Gone", "gone@example.test"), owner="moved")
        with mock.patch.object(diagnostics, "log") as log, mock.patch.object(crypto, "new_code_secret", lambda: "X4T2"):
            started = time.perf_counter()
            text, code = self.to_code()
            self.assertEqual(self.main.view()["invite"], {"state": "code_needed", "expires_at": self.now + 900,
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
            self.assertLess(time.perf_counter() - started, 1)
        main, pro = self.main.identity(), self.pro.identity()
        of_pro, of_main = self.main.store.peer(pro.mac), self.pro.store.peer(main.mac)
        for row, identity, name, role in ((of_pro, pro, "MacBook Pro", "linked"), (of_main, main, "Mac Studio", "main")):
            self.assertEqual((row["x25519"], row["ed25519"], row["name"], row["role"], row["pv_min"], row["removed"]),
                             (identity.x25519_public, identity.ed25519_public, name, role, 1, None))
        self.assertEqual((of_main["otk"], of_main["heard"], list(of_main["seq_in"]), sorted(of_pro["seq_in"])),
                         (self.main.moves.receive_key(), self.now, ["welcome"], ["ctl", "join"]))    # its first ctl came
        self.assertEqual(sorted(members), sorted([main.mac, pro.mac]))                         # and ended the invite (P8)
        self.assertEqual(members[pro.mac]["sha256"], of_pro["info"]["token_sha256"])
        group = self.main.store.meta("group")
        for mac, role in ((self.main, "main"), (self.pro, "linked")):
            meta, doc = mac.store.all_meta(), mac.keyring.load()
            self.assertEqual((meta["group"], meta["role"], meta["main"], meta["carrier"], meta["ledger"], meta["status"]),
                             (group, role, main.mac, RELAY, 1, "active"))
            self.assertEqual((doc.group, doc.role, doc.carrier, doc.mac), (group, role, RELAY, meta["mac"]))
            self.assertEqual((mac.keyring.load_ledger().ledger, list(mac.keyring.load_ledger().peers)),
                             (meta["ledger"], [peer["mac"] for peer in mac.store.peers()]))
            self.assertEqual(meta["seq_block"], protocol.SEQ_BLOCK)     # a join has used numbers: they are not lost
        # The new Mac's own sign-ins are entered, not yet merged; the one that belongs elsewhere already is not.
        self.assertEqual([(row["provider"], row["identity"], row["holder"], row["status"]) for row in self.pro.store.accounts()],
                         [("claude_cli", "u-1", pro.mac, keyring.UNMERGED), ("codex", "acct-1", pro.mac, keyring.UNMERGED)])
        self.assertEqual(set(self.pro.keyring.load_ledger().held), {account_ref("claude_cli", "u-1"),
                                                                    account_ref("codex", "acct-1")})
        self.assertEqual(self.pro.view(), {"invite": None, "join": {
            "state": "done", "code": None, "main": "Mac Studio", "text": "Linked. This Mac now shows Mac Studio's deck."}})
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
                "text": "This Mac was not linked. The Mac that answered doesn't know the code shown here, so the invite "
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
            self.assertIn("doesn't know the code", answered(put)["text"])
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
        self.assertIn("doesn't know the code", self.pro.view()["join"]["text"])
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
        self.assertIn("doesn't fit the invite", self.pro.view()["join"]["text"])
        self.assertEqual(self.pro.pairing.join(crypto.encode_invite(joining.invite)), {"state": "waiting"})
        self.assertNotIn(self.pro.pairing._joining.nonce, (joining.nonce, bytes(32)))       # a new try, with new secrets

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
                self.assertEqual(self.main.view()["invite"], {"state": "waiting", "expires_at": invite.expires,
                                                              "tries_left": 5, "joiner": None})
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
                                     ({"kind": "relay", "url": "http://relay.example.test"}, SETUP, "isn't a relay address"),
                                     (RELAY, " ", "Paste the setup token"), (RELAY, "wrong", "didn't accept this setup"),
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
            self.refused("Can't reach the relay", pairing_.invite)
        with mock.patch.object(Wire, "remove_member", side_effect=CarrierError("unreachable")):
            pairing_.invite()
            self.refused("still holds two earlier invites", pairing_.invite)
        self.assertIs(self.main.carrier, carrier)
        for down, text, code in (("rate_limited", "The relay is busy", "rate_limited"), ("auth", "Set up the relay again", "network"),
                                 ("gone", "Set up the relay again", "network"), ("protocol", "doesn't expect", "network")):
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
        for mac in (self.main, self.pro):
            peer = mac.store.peers()[0]
            self.assertEqual((peer["name"], peer["app"]), ("Büro " + "x" * 55, "v" * 60))

    def test_a_data_folder_put_back_does_not_start_a_second_link(self):
        """Put back from before the link, it says this Mac was never linked. The keychain knows better."""
        just_set_up = self.mac("Mac mini")
        just_set_up.pairing.setup(RELAY, SETUP)
        self.assertEqual(just_set_up.keyring.load_ledger().ledger, 0)               # no step has been taken yet
        just_set_up.store.forget_link()
        just_set_up.restart()
        self.refused("restored from a copy", just_set_up.pairing.setup, RELAY, SETUP)
        self.link()
        text, items = self.main.pairing.invite()["text"], dict(self.security.items)
        self.pro.store.forget_link()
        self.pro.restart()
        for call in (lambda: self.pro.pairing.join(text), lambda: self.pro.pairing.setup(RELAY, SETUP)):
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
        self.refused("Can't use the shared folder", self.main.pairing.invite)

    def test_a_set_up_that_fails_leaves_nothing(self):
        for owner, name, error in ((keychain, "set", KeychainError("locked", "locked")),
                                   (Wire, "create_group", CarrierError("protocol", status=500)),
                                   (LinkStore, "set_meta", sqlite3.OperationalError("disk full")),
                                   (keychain, "set_bytes", KeychainError("locked", "locked"))):
            with self.subTest(name), mock.patch.object(owner, name, side_effect=error), self.assertRaises(
                    (DeckError, sqlite3.Error)):
                self.main.pairing.setup(RELAY, SETUP)
            self.assertEqual((self.main.store.all_meta(), self.security.items, self.relay.groups, self.main.carrier),
                             ({}, {}, {}, None))
        self.assertEqual([wire for wire in self.wires if not wire.closed], [])
        self.link()

    def test_a_step_that_fails_is_finished_later_or_leaves_nothing(self):
        down = mock.patch.object(Wire, "put", side_effect=CarrierError("unreachable"))
        self.main.pairing.setup(RELAY, SETUP)
        self.pro.pairing.join(self.main.pairing.invite()["text"])
        text = self.main.pairing.invite()["text"]
        self.relay.down = "unreachable"
        self.refused("Can't reach the relay", self.pro.pairing.join, text)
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
        for mac, removed in ((self.pro, False), (self.mac("MacBook Air"), True)):
            _text, code = self.to_code(joiner=mac)
            self.main.pairing.confirm(code)
            ghost, others = mac.identity().mac, len(self.main.store.peers()) - 1
            self.now += protocol.INVITE_TTL + pairing.INVITE_GRACE
            pump(self.main, mac)
            self.assertEqual((mac.view()["join"]["state"], self.main.pairing._closing), ("failed", []))
            if removed:
                self.main.store.remove_peer(ghost)
            self.link(mac)
            self.assertEqual([peer["mac"] for peer in self.main.store.peers()][others:], [mac.identity().mac])
            members = self.relay.groups[self.main.store.meta("group")]["members"]
            self.assertIn(mac.identity().mac, members)
            self.assertEqual(ghost in members, removed)         # Remove This Mac, not pairing, tells the relay of it
        twin = self.mac("MacBook Pro")                          # another Mac of the same name, when the first was heard
        self.link(twin)
        self.assertEqual([peer["name"] for peer in self.main.store.peers()],
                         ["iMac", "MacBook Pro", "MacBook Air", "MacBook Pro"])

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
        for n, (owner, name) in enumerate(((keychain, "set"), (LinkStore, "add_peer"), (LinkStore, "bump_ledger"),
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

    def test_the_relay_is_set_up_again_from_the_keychain(self):
        air = self.mac("MacBook Air")
        self.link()
        self.link(air)
        macs = {mac.identity().mac: mac for mac in (self.main, self.pro, air)}
        self.relay.groups.clear()               # the relay was deployed anew: it knows nobody
        with self.assertRaises(CarrierError):
            self.pro.carrier.fetch(0)
        self.assertFalse(self.pro.pairing.carrier_failed(CarrierError("auth", status=401)))      # a link is not a join
        self.refused("didn't accept this setup token", self.main.pairing.relay_again, "wrong")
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
        self.refused("didn't accept this setup token", self.main.pairing.relay_again, "wrong")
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
        self.refused("didn't accept this setup token", alone.pairing.relay_again, "wrong")    # with nobody to let in, too
        self.main.store.update_peer(air.identity().mac, info={})
        self.assertEqual(self.main.pairing.relay_again(SETUP), {"missing": []})          # the keychain remembers the hash
        self.refused("already linked", self.pro.pairing.setup, RELAY, SETUP)
        self.refused("Set up linking", self.pro.pairing.relay_again, SETUP)


    def test_a_mac_whose_keys_are_gone_can_link_again(self):
        """Its login keychain lost the secrets. The old link can't be used any more, but what the ledger item knows of who
        has which sign-in stays until the new link is made, and what it must never forget goes into the new one."""
        self.link()
        own, theirs = (mac.deck.save_account("codex", "acct-1", "Work", "work@example.test") for mac in (self.main, self.pro))
        self.main.deck.update(own, owner="moved")                                   # lent to MacBook Pro
        for mac, status in ((self.main, "lent"), (self.pro, "held")):
            mac.store.set_account("codex", "acct-1", holder=self.pro.identity().mac, status=status, epoch=1)
            mac.raise_ledger()
        ref, kept = account_ref("codex", "acct-1"), self.pro.keyring.load_ledger()
        for mac in (self.main, self.pro):
            mac.connect(None)
            mac.keyring.delete(ledger=False)
            mac.restart()
            standing = mac.keyring.check(mac.store)
            self.assertEqual((standing.keys, standing.data), ("missing", "current"))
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
        self.assertEqual(self.main.keyring.load_ledger().out, {ref: OutMark(None, 0, None)})
        self.main.deck.update(own, owner="v2")                                      # usable again in an older copy
        self.main.store.set_meta(ledger=None)
        self.main.store.bump_ledger()
        self.main.keyring._store_ledger(LedgerDoc(**{**vars(self.main.keyring.load_ledger()), "ledger": 2}))
        self.assertEqual(self.main.keyring.check(self.main.store).rows, {own: "away"})
        self.main.deck.update(own, owner="moved")
        self.main.store.set_meta(ledger=2)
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
        pump(self.main, self.pro)
        self.main.pairing.confirm(self.pro.view()["join"]["code"])
        pump(self.main, self.pro)
        standing = self.pro.keyring.check(self.pro.store)
        self.assertEqual((standing.keys, standing.data, standing.ledger.main), ("ok", "current", self.main.identity().mac))
        self.assertEqual(standing.ledger.held, {ref: HeldMark(None, 0, None, keyring.UNMERGED)})
        self.assertGreater(standing.ledger.epoch_floor, 0)                          # epochs go on, they never start over
        self.assertNotIn(theirs, standing.rows)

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
        pump(self.main, self.pro)
        look()
        self.to_code()
        self.now += protocol.INVITE_TTL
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
                        self.assertIn("doesn't know the code", pro.view()["join"]["text"])
                        self.assertEqual((pro.carrier, thief.store.peers()[0]["seq_in"].keys()), (None, {"join"}))

    def test_memory_also_when_notes_come_twice_or_out_of_order(self):
        for seed in range(12):
            hub = MemoryHub(seed=seed)
            if seed:
                hub.duplicate(0.5)
                hub.reorder(3)
            started = time.perf_counter()
            self.over(RELAY, lambda settings, *, group, member, token: MemoryCarrier(hub, group, member))
            self.assertLess(time.perf_counter() - started, 1)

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
            self.refused("didn't accept this setup token", gone.pairing.relay_again, "wrong")
        with mock.patch.object(RelayCarrier, "add_member", side_effect=CarrierError("auth", status=401)):
            self.refused("doesn't expect", main.pairing.relay_again, SETUP)          # no fault of the setup token
        for _ in range(3):                                                          # it takes two invites at most
            text = main.pairing.invite()["text"]
        late = self.mac("MacBook Air")
        late.open_carrier = main.open_carrier
        late.pairing.join(text)
        main.pairing.cancel_invite()
        late.turn()                                                                 # its token is refused from now on
        self.assertEqual(late.view()["join"]["text"], "The Main Mac closed this invite. Make a new one there.")
        self.refused("closed this invite", late.pairing.join, text)
        self.refused("didn't accept this setup token", late.pairing.setup, settings, "wrong")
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
        return Keyring(mac.folder, keychain=self.keychain)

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
        doc = KeyringDoc.of(self.IDENTITY, relay_token=b"\x66" * 32, group="e5" * 16, role="main", carrier=RELAY)
        ledger = LedgerDoc(self.IDENTITY.mac, self.IDENTITY.mac, 7, 2_000_000, 5, {
            self.PRO: PeerMark("MacBook Pro", b"\x21" * 32, b"\x22" * 32, "77" * 32),
            self.AIR: PeerMark("Büro", b"\x23" * 32, b"\x24" * 32)}, {"0123456789abcdef": OutMark(self.PRO, 5, MOVE),
                                                                      "0123456789abcde0": OutMark(None, 2, None)}, {
            "fedcba9876543210": HeldMark(self.AIR, 4, OTHER, "held")})
        for value, write, read, stored in ((doc, keyring._doc_bytes, keyring._read_doc, DOC),
                                           (ledger, keyring._ledger_bytes, keyring._read_ledger, LEDGER)):
            self.assertEqual(read(stored), value)
            self.assertEqual(read(write(value)), value)
        self.assertEqual(keyring._doc_bytes(doc), DOC)
        self.assertEqual((keyring.SERVICE, keyring.LEDGER_SERVICE), ("AccountDeck2 link", "AccountDeck2 link ledger"))
        self.assertEqual(account_ref("codex", "acct-1"), hashlib.sha256(b"codex|acct-1").hexdigest()[:16])
        for secret in (self.IDENTITY.x25519, self.IDENTITY.ed25519):
            self.assertNotIn(secret.private_bytes_raw().hex(), repr(doc) + repr(doc.identity))
            self.assertNotIn(repr(secret.private_bytes_raw())[2:-1], repr(doc) + repr(doc.identity))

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

    def test_an_item_that_cannot_be_read_is_an_error_and_stays(self):
        mac = self.linked(self.main)
        mac.keyring.record(mac.store)
        for service, read in ((keyring.SERVICE, "load"), (keyring.LEDGER_SERVICE, "load_ledger")):
            key = next(key for key in self.security.items if key[1] == service)
            kept = self.security.items[key]
            newer = b'{"v":2}' if service == keyring.SERVICE else keyring.zlib.compress(b'{"v":2}')
            short, odd = DOC.replace(b"ERERERER" * 5, b"ERER"), DOC.replace(b"a1a1a1", b"zzzzzz")
            for stored, text in ((b"AAAA", "cannot read"), (keyring._b64(b"{}").encode(), "cannot read"),
                                 (keyring._b64(short).encode(), "cannot read"), (keyring._b64(odd).encode(), "cannot read"),
                                 (keyring._b64(newer).encode(), "newer AccountDeck")):
                self.security.items[key] = stored
                ring = self.ring(mac)
                self.refused(text, getattr(ring, read))
                for call in (ring.check, ring.record)[:1 if read == "load" else 2]:      # record needs no secrets
                    with self.assertRaises(KeychainError):
                        call(mac.store)
                self.assertEqual(self.security.items[key], stored)
            self.security.items[key] = kept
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
                               epoch=epoch, side=side, state="freezing" if side == "giver" else "taking")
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
        self.assertEqual(begin(main, MOVE, "lend", 1, status="moving"), (None, here))           # nothing was sent yet
        out = OutMark(self.PRO, 1, MOVE)
        self.assertEqual(go(main, MOVE, "sent"), (out, None))
        self.assertEqual(go(main, MOVE, "took", holder=self.PRO, status="lent", epoch=1), (out, None))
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
        main.store._write("INSERT INTO link_meta VALUES('epoch_floor', '9')")       # heard from a peer
        self.assertEqual(main.keyring.record(main.store).epoch_floor, 9)
        main.store._write("DELETE FROM link_meta WHERE k='epoch_floor'")
        self.assertEqual(main.keyring.record(main.store).epoch_floor, 9)            # it never goes down
        self.assertEqual(main.keyring.load_ledger().peers[self.AIR], PeerMark("MacBook Air", b"\x21" * 32, b"\x22" * 32,
                                                                              "77" * 32))
        main.store.update_peer(self.AIR, info={"idle_s": 3})                        # the hash is not lost with the info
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
                         (OutMark(None, 6, MOVE), HeldMark(None, 6, OTHER, "held")))
        main.store.set_account("codex", "back", status="adopted", epoch=7)           # signed in here since: not that move
        self.assertEqual(main.keyring.record(main.store).held[account_ref("codex", "back")], HeldMark(None, 7, None, "adopted"))

        pro = self.linked(self.pro, role="linked")
        self.assertEqual(begin(pro, MOVE, "lend", 1, giver=self.PRO, receiver=own), (None, None))
        row = pro.deck.save_account("codex", "acct-1", "Work", "work@example.test")
        self.assertEqual(says(pro), (None, HeldMark(None, 0, None, keyring.UNMERGED)))          # usable here: always named
        held = HeldMark(self.PRO, 1, MOVE, "held")
        self.assertEqual(go(pro, MOVE, "took", holder=own, status="held", epoch=1), (None, held))
        self.assertEqual(begin(pro, OTHER, "return", 2, status="moving"), (None, held))
        pro.deck.update(row, owner="moved")
        self.assertEqual(go(pro, OTHER, "sent"), (OutMark(self.PRO, 2, OTHER), None))
        self.assertEqual(go(pro, OTHER, "took", holder=self.PRO, status="lent", epoch=2), (None, None))
        third = "e6" * 16                       # a delivery: the new sign-in was never an account here
        self.assertEqual(begin(pro, third, "deliver", 3), (None, None))
        self.assertEqual(go(pro, third, "sent"), (OutMark(self.PRO, 3, third), None))

    def test_a_folder_put_back_is_told_from_a_crash(self):
        mac = self.linked(self.main)
        ids = {name: mac.deck.save_account("codex", name, name, f"{name}@example.test")
               for name in ("lent", "back", "lost", "own")}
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
        standing = check()
        self.assertEqual((standing.keys, standing.data, standing.ledger.ledger), ("ok", "restored", 2))
        self.assertEqual(standing.rows, {ids["lent"]: "away", ids["back"]: "here", ids["lost"]: "signin"})
        self.assertEqual((standing.lost, standing.removed), ([account_ref("codex", "gone")], []))
        before = dict(self.security.items)
        for act in (mac.keyring.record, lambda store: (store.bump_ledger(), self.ring(mac).record(store))):
            mac.store.set_meta(ledger=0)
            self.refused("restored from a copy", act, mac.store)                     # never written over what was put back
        self.assertEqual(self.security.items, before)

        mac.store.add_peer("f7" * 16, name="Removed since", role="linked", x25519=b"\1" * 32, ed25519=b"\2" * 32, pv_min=1,
                           pv_max=1)
        self.assertEqual(check().removed, ["f7" * 16])
        mac.store.set_meta(mac="99" * 16, ledger=50)                                 # a copy from an earlier link
        self.assertEqual((check().keys, check().data, check().removed), ("ok", "restored", []))
        self.refused("restored from a copy", self.ring(mac).record, mac.store)
        mac.store.forget_link()                                                      # a copy from before any link
        self.assertEqual((check().keys, check().data, check().rows), ("ok", "restored", standing.rows))
        mac.keyring.delete(ledger=False)                                             # ... and the keys gone as well
        self.assertEqual((check().keys, check().data, check().rows), ("missing", "restored", standing.rows))
        self.assertNotIn(desk, standing.rows)

        pro = self.linked(self.pro, role="linked", ledger=3)
        given, kept = (pro.deck.save_account("claude_cli", name, name, f"{name}@example.test") for name in ("given", "kept"))
        pro.deck.update(given, owner="moved")
        pro.keyring.record(pro.store)
        pro.deck.update(given, owner="v2")                                           # usable again in an older copy
        pro.store.set_meta(ledger=2)
        self.assertEqual(self.ring(pro).check(pro.store).rows, {given: "away", kept: "here"})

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
        mac.store.set_meta(group="f6" * 16, mac=new.mac, main=new.mac)
        standing = self.ring(mac).check(mac.store)
        self.assertEqual((standing.keys, standing.data), ("ok", "ahead"))
        ledger = self.ring(mac).record(mac.store)
        self.assertEqual((ledger.mac, ledger.seq_block, ledger.epoch_floor), (new.mac, 5, 6))     # counters never go down
        self.assertEqual(self.ring(mac).check(mac.store).data, "current")
        self.security.items[key] = kept
        mac.store.set_meta(group="e5" * 16, mac=self.IDENTITY.mac, main=self.IDENTITY.mac)
        self.ring(mac).record(mac.store)
        mac.keyring = self.ring(mac)

        # Ending it, cut short after each write: a link to end again, or none.
        for owner, name, keys, data in ((LinkStore, "forget_link", "ok", "ahead"), (Keyring, "delete", "none", "none")):
            with mock.patch.object(owner, name, side_effect=RuntimeError("power cut")), self.assertRaises(RuntimeError):
                mac.keyring.forget(mac.store)
            standing = self.ring(mac).check(mac.store)
            self.assertEqual((standing.keys, standing.data), (keys, data))
        mac.keyring.forget(mac.store)
        mac.keyring.forget(mac.store)                                                # nothing left: no error
        self.assertEqual((self.security.items, self.ring(mac).check(mac.store).keys), ({}, "none"))
        self.refused("keychain has no such item", NoteCounter(mac.keyring, mac.store).next)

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
        after.jump(1 << 63)                                                          # nobody can use the numbers up
        self.assertEqual(after.next(), 7 * block + 2)
        after.jump(1 << 62)
        self.assertLess(after.next(), 1 << 63)
        last = after.next()
        key = next(key for key in self.security.items if key[1] == keyring.LEDGER_SERVICE)
        del self.security.items[key]                                                 # only the database knows now
        self.assertGreater(NoteCounter(self.ring(mac), mac.store).next(), last)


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
        ring = Keyring(self.root / "data", keychain=self.keychain)
        self.assertEqual((ring.load(), ring.load_ledger()), (None, None))
        doc = KeyringDoc.of(crypto.new_identity(), relay_token=b"\x66" * 32, group="e5" * 16, role="linked",
                            carrier={"kind": "folder", "path": "/Users/me/Büro \"x\" \\ y"})
        ring.save(doc)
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
        self.assertEqual((Keyring(self.root / "data", keychain=self.keychain).load(), again.load_ledger()), (None, None))


if __name__ == "__main__":
    unittest.main()
