"""Linked Macs' cryptography (SPEC §4.2-4.7): the exact bytes of a note, a sealed sign-in, an invite and the pairing
code, and that nothing changed, reflected, meant for another Mac or made to unpack without end is ever opened.

The vectors below were made from the spec's tables by a separate script, not by crypto.py. One that fails means the
format changed: Macs on the version before could no longer read this one's notes."""
from dataclasses import replace
import hashlib
import os
import time
import tracemalloc
import unittest
from unittest import mock
import zlib

os.environ["ACCOUNTDECK_SAFE_MODE"] = "1"

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402

from accountdeck.link import crypto, protocol  # noqa: E402
from accountdeck.link.crypto import Identity, Invite, LinkCryptoError  # noqa: E402

GROUP, OTHER_GROUP, MOVE, OTK_ID = "e5" * 16, "e6" * 16, "c3" * 16, "0f" * 8
CTL, DECK, JOIN = (protocol.SLOT_NUMBERS[name] for name in ("ctl", "deck", "join"))
NONCE = b"\x99" * 12


def identity(mac, x, e):
    return Identity(mac * 16, X25519PrivateKey.from_private_bytes(bytes([x]) * 32),
                    Ed25519PrivateKey.from_private_bytes(bytes([e]) * 32))


MAIN, PRO, AIR = identity("a1", 0x11, 0x12), identity("b2", 0x21, 0x22), identity("d4", 0x23, 0x24)
OTK, EPHEMERAL = (X25519PrivateKey.from_private_bytes(bytes([b]) * 32) for b in (0x31, 0x41))
SIGNIN = {"provider": "codex", "identity": "acct-1", "record": {"token": "made-up"}, "fingerprint": None,
          "login_ends_at": None}
INVITE = Invite(GROUP, "07" * 8, b"\x55" * 32, MAIN.mac, MAIN.x25519_public, MAIN.ed25519_public, 1_800_000_000.0, (1, 1),
                {"kind": "relay", "url": "https://relay.example.test"})

NOTE = bytes.fromhex(                                       # MAIN to PRO, ctl, seq 1,000,001, {"pv": 1, "n": 7}
    "4144324e01010000e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2"
    "00000000000f42419999999999999999999999990000001e961e090ecdad74555238b5d8f28ec246a372a985db7083bf63a7b39b068281c6"
    "749a5aaf0beb2e5354bc15bfdb71e21befcf666792051fcededf22622def89d1f9a93c6f2014dab9b45dec06a0229dec305a73ff9b0dade8"
    "e126199ee90a")
NOTE_ZLIB = bytes.fromhex(                                  # the same, deck, {"pv": 1, "rows": [0] * 400}, compressed
    "4144324e01020100e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2"
    "00000000000f42419999999999999999999999990000003295a0d22ec5bf16cb4282c6c80fdc821a9012d28b636bfe6bd2d68a86713451c1"
    "33d0a4c492e1eba6073e72c504b174a89fc5ba91f66b60d11f7278a1f965b3f4d0cd90863c49902bcd4ddcdec4d5cc4a7c5ad3a1cade19cc"
    "b9b2e8df7145a78c37a9135f6972f92a518f8c99cea951d9180d")
SEALED = bytes.fromhex(                                     # SIGNIN from MAIN to PRO, move MOVE, epoch 3
    "7a1a4e709bf085ac494aba0469b9b1eda0ab1f78b16aabb79ffeda90623e85229999999999999999999999993a533fa874cf6f07d075cf27"
    "efbbd67219fb287e7fb1387e6a453e4676b762cc6ea2bbe5b2bd47b3f756e03d3dcc6723eaca5bfa7b57bf45817c47d7f470434fddf440a3"
    "9aa4f8ffe43a0e28373619a56d559671d13fd4981aa201dfab0b661cf11694808c9cddbea8a0df60d9b93f970fb7b33d257e4d0bd7193d34"
    "f7")
INVITE_TEXT = (
    "AD2LINK1-040EBSF5WQJYBSF5WQJYBSF5WQJYA1R70W3GE1R70XANANANANANANANANANANANANANANANANANANANANANANANANANB8D1M6GT38D1M6"
    "GT38D1M6GT38BV9T89QFKZZS2C8SD2401QTR4EWDC9FMRYZ5SF0ZVMH4PB1XSZ2CG40G73CK0GYAZCKGFYA051SN628Z49TS8A07PQX0PAQA37GXY220"
    "000006PJEJ000G208039M78X3GECX2YBVJCNP62Y9ECNW62VBGDHJJWX35EDT6JNS470")
# PRO joins INVITE, or the same invite for a shared folder, with nonce 61.. against 62.. and the secret X4T2.
IN_FOLDER = replace(INVITE, carrier={"kind": "folder", "name": "AccountDeck2 Link e5e5e5e5"})
PAIRINGS = ((INVITE, "5d09c5c3061f5ae2dd3251ce316d0994170ade9d738551b1b86669864f1fa5f6", "W95W-X4T2",
             "bcd6a3582cfb90481dce706205e5adf722ac2fc6341b34aab2d69981f3a849cc"),
            (IN_FOLDER, "1ad863e25887d6a9fd7c0ee122436960291d631fcfeadd0d3b63496f494f87fb", "B7MX-X4T2",
             "37ce935b28cc3c535f27cef9f9b86f036fd534cc5512fe9b317ab1cbc43516fc"))


def note_key(sender=MAIN, recipient=PRO, group=GROUP):
    return crypto.direction_key(sender, recipient.x25519_public, group=group, sender=sender.mac, recipient=recipient.mac)


def raw_note(data, *, flags=0, signer=MAIN, key=None, slot=CTL):
    """A note around any payload bytes, also ones seal_note would never make."""
    head = crypto._HEADER.pack(protocol.MAGIC, 1, slot, flags, 0, bytes.fromhex(GROUP), bytes.fromhex(signer.mac),
                               bytes.fromhex(PRO.mac), 1)
    sealed = AESGCM(key or note_key()).encrypt(NONCE, data, head)
    return signed(head + crypto._SEALED.pack(NONCE, len(sealed)) + sealed, signer)


def signed(body, signer=MAIN):
    return body + signer.ed25519.sign(crypto.SIGNATURE_CONTEXT + body)


def flipped(data, bit):
    out = bytearray(data)
    out[bit // 8] ^= 1 << bit % 8
    return bytes(out)


class CryptoTestCase(unittest.TestCase):
    def refused(self, call, *reasons):
        with self.assertRaises(LinkCryptoError) as caught:
            call()
        if reasons:
            self.assertIn(caught.exception.reason, reasons)
        return caught.exception


class NoteTests(CryptoTestCase):
    def open(self, note, key=None, verify=MAIN):
        return crypto.open_note(note, key=key or note_key(), verify_key=verify and verify.ed25519_public)

    def test_the_agreed_bytes(self):
        payload = {"pv": 1, "n": 7}
        with mock.patch.object(crypto.os, "urandom", lambda size: NONCE[:size]):
            self.assertEqual(crypto.seal_note(MAIN, note_key(), group=GROUP, recipient=PRO.mac, slot=CTL, seq=1_000_001,
                                              payload=payload), NOTE)
        # The recipient's own half of the agreement gives the same key.
        key = crypto.direction_key(PRO, MAIN.x25519_public, group=GROUP, sender=MAIN.mac, recipient=PRO.mac)
        header, opened = self.open(NOTE, key)
        self.assertEqual((header, opened), (crypto.read_header(NOTE), payload))
        self.assertEqual((header.slot, header.group, header.sender, header.recipient, header.seq),
                         (CTL, GROUP, MAIN.mac, PRO.mac, 1_000_001))
        self.assertEqual(self.open(NOTE_ZLIB, key)[1], {"pv": 1, "rows": [0] * 400})
        self.assertEqual(crypto.join_key(INVITE, PRO.mac).hex(),
                         "d745f11bdaa03aac8d36b542a0266b95cfa69cb32aa22e66272d3c57a774dde6")
        self.assertEqual(crypto.invite_relay_token(INVITE).hex(),
                         "c9afd911f5e4ef15ad59de8bd94748ef977be8c575e7fbbb4df3faf9509e0437")

    def test_one_changed_bit_anywhere_is_refused(self):
        for bit in range(len(NOTE) * 8):
            self.refused(lambda: self.open(flipped(NOTE, bit)))
        for cut in (0, 3, 4, 79, 80, len(NOTE) - 1):
            self.refused(lambda: self.open(NOTE[:cut]), "length", "magic")
        self.refused(lambda: self.open(NOTE + b"\0"), "length")

    def test_the_seal_itself_covers_the_header_and_the_tag(self):
        """Without the signature's help: here the sender signed the changed note itself."""
        body = NOTE[:-protocol.SIGNATURE_SIZE]
        for bit in range(len(body) * 8):
            error = self.refused(lambda: self.open(signed(flipped(body, bit))))
            self.assertNotEqual(error.reason, "signature")
        self.refused(lambda: self.open(signed(NOTE[:5] + bytes([DECK]) + NOTE[6:-64])), "aead")      # another slot
        self.refused(lambda: self.open(signed(NOTE[:4] + b"\2" + NOTE[5:-64])), "wire_version")      # a newer Mac
        self.refused(lambda: self.open(signed(body, AIR)), "signature")                              # another Mac's
        for flags in (2, 3, 128):                            # sealed right, but says something this build doesn't know
            self.refused(lambda: self.open(raw_note(b"{}", flags=flags)), "layout")

    def test_a_note_opens_only_for_its_own_recipient_group_and_direction(self):
        # Handed back to its sender: the key of the other direction never opens it, whoever is said to have signed.
        back = note_key(PRO, MAIN)
        self.assertNotEqual(back, note_key())
        self.refused(lambda: self.open(NOTE, back, PRO), "signature")
        self.refused(lambda: self.open(NOTE, back, MAIN), "aead")
        for key in (note_key(MAIN, AIR), note_key(AIR, MAIN), note_key(group=OTHER_GROUP)):
            self.refused(lambda: self.open(NOTE, key), "aead")
        with self.assertRaises(ValueError):                  # a key between two other Macs is never asked for
            crypto.direction_key(AIR, PRO.x25519_public, group=GROUP, sender=MAIN.mac, recipient=PRO.mac)

    def test_only_a_join_note_opens_without_a_known_signer_and_then_only_with_the_key_inside(self):
        self.refused(lambda: self.open(NOTE, verify=None), "signature")
        key = crypto.join_key(INVITE, PRO.mac)
        for inside, opens in ((PRO, True), (AIR, False)):
            note = crypto.seal_note(PRO, key, group=GROUP, recipient=MAIN.mac, slot=JOIN, seq=1,
                                    payload={"ed25519": inside.ed25519_public.hex()})
            self.assertEqual(self.open(note, key, None)[1], {"ed25519": inside.ed25519_public.hex()})
            if opens:
                self.open(note, key, inside)
            else:
                self.refused(lambda: self.open(note, key, inside), "signature")
        self.refused(lambda: crypto.open_note(note, key=key, verify_key=b"no key"), "signature")
        self.refused(lambda: self.open(note, crypto.join_key(INVITE, AIR.mac), PRO), "aead")

    def test_a_payload_that_unpacks_too_far_or_is_no_object_is_refused(self):
        packer, zeros = zlib.compressobj(9), bytes(1 << 20)
        bomb = raw_note(b"".join(packer.compress(zeros) for _ in range(64)) + packer.flush(), flags=1)      # 64 MiB
        self.assertLess(len(bomb), protocol.NOTE_MAX)
        tracemalloc.start()
        try:
            self.refused(lambda: self.open(bomb), "too_large")
            self.assertLess(tracemalloc.get_traced_memory()[1], 4 * protocol.PAYLOAD_MAX)     # never unpacked in full
        finally:
            tracemalloc.stop()
        packed = zlib.compress(b'{"pv":1}')
        for data, flags in ((packed[:-4], 1), (packed + b"x", 1), (b"not packed", 1), (b"[1]", 0), (b'{"n":NaN}', 0),
                            (b"[" * 200_000, 0), (b'{"n":' + b"9" * 5000 + b"}", 0), (b'"\xff"', 0),
                            (b'{"n":-Infinity}', 0), (b'{"n":1e999}', 0), (b'{"n":9223372036854775808}', 0)):
            self.refused(lambda: self.open(raw_note(data, flags=flags)), "payload")
        self.assertEqual(self.open(raw_note(b'{"n":[0,-3,9223372036854775807,1.5,-2e-9]}'))[1],
                         {"n": [0, -3, 2 ** 63 - 1, 1.5, -2e-9]})
        self.assertEqual(self.open(raw_note(packed, flags=1))[1], {"pv": 1})
        for payload in ({"x": os.urandom(protocol.NOTE_MAX).hex()}, {"x": "0" * protocol.PAYLOAD_MAX}):
            self.refused(lambda: crypto.seal_note(MAIN, note_key(), group=GROUP, recipient=PRO.mac, slot=CTL, seq=1,
                                                  payload=payload), "too_large")
        self.refused(lambda: crypto.read_header(bytes(protocol.NOTE_MAX + 1)), "too_large")

    def test_a_public_key_that_cannot_agree_is_refused(self):
        top_bit = PRO.x25519_public[:31] + bytes([PRO.x25519_public[31] | 0x80])     # X25519 itself would not notice
        for public in (bytes(32), b"\1" + bytes(31), top_bit, b"\xff" * 32, PRO.x25519_public[:31], b""):
            self.refused(lambda: crypto.direction_key(MAIN, public, group=GROUP, sender=MAIN.mac, recipient=PRO.mac), "key")


class SigninTests(CryptoTestCase):
    """A sign-in on its way, sealed to the receiver's one-time key (§4.4)."""
    BOUND = {"move_id": MOVE, "giver": MAIN.mac, "receiver": PRO.mac, "epoch": 3, "otk_id": OTK_ID}

    def open(self, sealed=SEALED, private=OTK, **changed):
        return crypto.open_signin(sealed, otk_private=private.private_bytes_raw(), **{**self.BOUND, **changed})

    def test_the_agreed_bytes(self):
        with mock.patch.object(crypto.os, "urandom", lambda size: NONCE[:size]), \
                mock.patch.object(crypto, "_ephemeral", lambda: EPHEMERAL):
            self.assertEqual(crypto.seal_signin(SIGNIN, otk_pub=OTK.public_key().public_bytes_raw(), **self.BOUND), SEALED)
        self.assertEqual(self.open(), SIGNIN)

    def test_it_opens_only_for_its_move_epoch_macs_and_key(self):
        for changed in ({"move_id": "c4" * 16}, {"epoch": 2}, {"epoch": 4}, {"epoch": 1 << 70}, {"giver": AIR.mac},
                        {"receiver": AIR.mac}, {"giver": PRO.mac, "receiver": MAIN.mac}, {"otk_id": "0e" * 8}):
            with self.subTest(changed):
                self.refused(lambda: self.open(**changed), "unreadable")
        for bit in range(len(SEALED) * 8):
            self.refused(lambda: self.open(flipped(SEALED, bit)), "unreadable")
        for cut in (0, 31, 44, 59, len(SEALED) - 1):
            self.refused(lambda: self.open(SEALED[:cut]), "unreadable")

    def test_once_the_one_time_key_is_deleted_nothing_opens_it(self):
        """Not even every long-lived key of both Macs, for someone who kept the notes."""
        otk_id, private, public = crypto.new_otk()
        sealed = crypto.seal_signin(SIGNIN, otk_pub=public, **{**self.BOUND, "otk_id": otk_id})
        self.assertEqual(self.open(sealed, X25519PrivateKey.from_private_bytes(private), otk_id=otk_id), SIGNIN)
        del private
        for left in (MAIN.x25519, PRO.x25519, X25519PrivateKey.from_private_bytes(crypto.new_otk()[1])):
            self.refused(lambda: self.open(sealed, left, otk_id=otk_id), "unreadable")
        # The same sign-in sealed twice to one key looks different: each seal has its own ephemeral key.
        again = crypto.seal_signin(SIGNIN, otk_pub=public, **{**self.BOUND, "otk_id": otk_id})
        self.assertFalse(set(sealed[i:i + 8] for i in range(len(sealed) - 8)) & set(
            again[i:i + 8] for i in range(len(again) - 8)))


class InviteTests(CryptoTestCase):
    NOW = INVITE.expires - 900

    def test_the_agreed_text(self):
        self.assertEqual(crypto.encode_invite(INVITE), INVITE_TEXT)
        self.assertRegex(INVITE_TEXT, protocol.INVITE_TEXT)      # what diagnostics redacts
        wrapped = "\n  ".join(INVITE_TEXT[i:i + 64] for i in range(0, len(INVITE_TEXT), 64)).lower()
        for text in (INVITE_TEXT, wrapped, INVITE_TEXT[:9] + INVITE_TEXT[9:].replace("0", "O").replace("1", "l")):
            self.assertEqual(crypto.decode_invite(text, now=self.NOW), INVITE)
        self.assertEqual(crypto.decode_invite(crypto.encode_invite(IN_FOLDER), now=self.NOW), IN_FOLDER)

    def test_a_miscopied_expired_or_newer_invite_is_refused(self):
        for at in range(len(INVITE_TEXT)):
            other = "2" if INVITE_TEXT[at] != "2" else "3"
            self.refused(lambda: crypto.decode_invite(INVITE_TEXT[:at] + other + INVITE_TEXT[at + 1:], now=self.NOW),
                         "prefix", "checksum")
        for text in ("", "AD2LINK1-", INVITE_TEXT[:-1], INVITE_TEXT + "0", INVITE_TEXT[9:], "AD2LINK1-" + "0" * 5000):
            self.refused(lambda: crypto.decode_invite(text, now=self.NOW), "prefix", "checksum")
        crypto.decode_invite(INVITE_TEXT, now=INVITE.expires - 1)
        self.refused(lambda: crypto.decode_invite(INVITE_TEXT, now=INVITE.expires), "expired")
        raw = crypto._from_crockford(INVITE_TEXT[9:])[:-4]
        for changed in (b"\2" + raw[1:], raw[:1] + b"\1" + raw[2:]):     # a later version, a flag this build lacks
            self.refused(lambda: crypto.decode_invite(self.text(changed), now=self.NOW), "version")
        self.assertEqual(int.from_bytes(raw[138:146], "big"), INVITE.expires)
        for expires, reads in ((2 ** 64 - 1, False), (2 ** 53 + 1, False), (2 ** 64 - 2048, True)):
            changed = self.text(raw[:138] + expires.to_bytes(8, "big") + raw[146:])
            if reads:                               # what was read gives back the same bytes: the code covers them
                self.assertEqual(crypto.encode_invite(crypto.decode_invite(changed, now=self.NOW)), changed)
            else:
                self.refused(lambda: crypto.decode_invite(changed, now=self.NOW), "checksum")
        for name in ("invite_token", "main_x25519", "main_ed25519"):
            with self.subTest(name), self.assertRaises(ValueError):     # never cut or filled up to fit
                crypto.encode_invite(replace(INVITE, **{name: b"x" * 31}))

    @staticmethod
    def text(raw):
        return "AD2LINK1-" + crypto._to_crockford(raw + hashlib.sha256(raw).digest()[:4])

    def test_an_invite_names_no_other_place_than_a_relay_or_the_links_own_folder(self):
        for url in ("http://relay.example.test", "https://relay.example.test/x", "https://a:b@relay.example.test",
                    "https://relay.example.test?x", "https://relay.example.test#x", "file:///etc", "https://", "",
                    "https://Relay.example.test", "https://relay.example.test ", "https://relay.example.test:65536",
                    "https://relay.example.test:0", f"https://{'a' * 64}.example.test"):
            bad = Invite(**{**vars(INVITE), "carrier": {"kind": "relay", "url": url}})
            self.refused(lambda: crypto.decode_invite(crypto.encode_invite(bad), now=self.NOW), "checksum")
        for name in ("../../Library", "/tmp", "AccountDeck2 Link e6e6e6e6", "AccountDeck2 Link e5e5e5e5/..", ""):
            bad = Invite(**{**vars(INVITE), "carrier": {"kind": "folder", "name": name}})
            self.refused(lambda: crypto.decode_invite(crypto.encode_invite(bad), now=self.NOW), "checksum")
        self.assertEqual(crypto.relay_url(" https://Relay.Example.test/ "), "https://relay.example.test")
        for url in ("https://relay.example.test:65535", "https://relay-1.me.workers.dev", f"https://{'a' * 63}.test"):
            self.assertEqual(crypto.relay_url(url), url)
        self.assertEqual(crypto.relay_url("http://127.0.0.1:8123"), "http://127.0.0.1:8123")       # the tests' relay...
        with mock.patch.object(crypto, "safe_mode", lambda: False):
            self.assertIsNone(crypto.relay_url("http://127.0.0.1:8123"))                            # ... and only theirs

    def test_no_secret_shows_in_a_repr_or_an_error(self):
        token = INVITE.invite_token
        shown = [repr(INVITE), repr(MAIN), str(vars(MAIN).keys())]
        for text in (INVITE_TEXT[:-1], INVITE_TEXT[:40] + "U" + INVITE_TEXT[41:]):
            shown.append(repr(self.refused(lambda: crypto.decode_invite(text, now=self.NOW))))
        shown.append(repr(self.refused(lambda: crypto.decode_invite(INVITE_TEXT, now=time.time() + 1e9), "expired")))
        for text in shown:
            for secret in (token.hex(), repr(token)[2:-1], INVITE_TEXT[9:40], MAIN.x25519.private_bytes_raw().hex()):
                self.assertNotIn(secret, text)


class PairingCodeTests(CryptoTestCase):
    """The code's checked and secret part, and the proof that the secret one was typed there (§4.7, §0A A8)."""
    NEW, SHOWN = b"\x61" * 32, b"\x62" * 32

    def seen(self, invite=INVITE, joiner=PRO, commit=None, **changed):
        """What the two Macs saw of a join, as pairing_code and pairing_proof take it."""
        commit = commit or crypto.commitment(self.NEW)
        transcript = crypto.pair_transcript(invite, new_mac=joiner.mac, new_x25519=joiner.x25519_public,
                                            new_ed25519=joiner.ed25519_public, commit=commit)
        return {"nonce_new": self.NEW, "nonce_main": self.SHOWN, "invite_token": invite.invite_token,
                "transcript": transcript, "secret": "X4T2", **changed}

    def test_the_agreed_bytes(self):
        for invite, transcript, code, proof in PAIRINGS:
            seen = self.seen(invite)
            self.assertEqual((seen["transcript"].hex(), crypto.pairing_code(**seen)), (transcript, code))
            self.assertRegex(code, protocol.CODE)
            for own, other in ((MAIN, PRO), (PRO, MAIN)):    # each from its own half of the agreement
                self.assertEqual(crypto.pairing_proof(own, other.x25519_public, **seen).hex(), proof)

    def test_the_code_and_the_proof_depend_on_everything_the_two_macs_saw(self):
        seen = [self.seen(), self.seen(commit="00" * 32), self.seen(nonce_new=b"\x63" * 32),
                self.seen(nonce_main=b"\x63" * 32), self.seen(invite_token=b"\x56" * 32), self.seen(secret="X4T3")]
        seen += [self.seen(joiner=Identity(mac.mac, x.x25519, e.ed25519)) for mac, x, e in (
            (AIR, PRO, PRO), (PRO, AIR, PRO), (PRO, PRO, AIR))]
        for name, value in (("group", OTHER_GROUP), ("invite_id", "08" * 8), ("invite_token", b"\x56" * 32),
                            ("main_mac", AIR.mac), ("main_x25519", AIR.x25519_public),
                            ("main_ed25519", AIR.ed25519_public), ("expires", INVITE.expires + 1),
                            ("pv", (1, 2)), ("pv", (2, 2)),
                            ("carrier", {"kind": "relay", "url": "https://relay.example.test:8443"}),
                            ("carrier", IN_FOLDER.carrier)):
            # An invite changed on purpose, its checksum made right again, still reads...
            changed = replace(INVITE, **{name: value})
            self.assertEqual(crypto.decode_invite(crypto.encode_invite(changed), now=INVITE.expires - 1), changed)
            seen.append(self.seen(changed))                  # ... and gives the new Mac another code than the Main Mac
        self.assertEqual(len({crypto.pairing_code(**one)[:4] for one in seen}), len(seen))      # the checked part alone
        proofs = {crypto.pairing_proof(MAIN, PRO.x25519_public, **one) for one in seen}
        # Nor does it help to know all of that: the proof takes the private key of one of the two Macs.
        proofs |= {crypto.pairing_proof(AIR, other.x25519_public, **self.seen()) for other in (MAIN, PRO)}
        self.assertEqual(len(proofs), len(seen) + 2)
        with self.assertRaises(ValueError):                  # 31 + 33 bytes must never read as 32 + 32
            crypto.pair_transcript(INVITE, new_mac=PRO.mac, new_x25519=b"x" * 31, new_ed25519=b"e" * 33, commit="00" * 32)

    def test_any_changed_byte_of_the_invite_gives_another_code(self):
        """At least the bytes from the group to the expiry still read when changed, but for the four of a group that its
        folder's name repeats."""
        for invite, at_least in ((INVITE, 144), (IN_FOLDER, 140)):
            raw = crypto._from_crockford(crypto.encode_invite(invite)[9:])[:-4]
            code, read = crypto.pairing_code(**self.seen(invite)), 0
            for at in range(len(raw)):
                text = InviteTests.text(raw[:at] + bytes([raw[at] ^ 1]) + raw[at + 1:])
                try:
                    changed = crypto.decode_invite(text, now=0)
                except LinkCryptoError:
                    continue                                 # no invite any more
                read += 1
                self.assertNotEqual(crypto.pairing_code(**self.seen(changed))[:4], code[:4])
            self.assertGreaterEqual(read, at_least)

    def test_the_secret_part_is_drawn_anew_each_time(self):
        drawn = [crypto.new_code_secret() for _ in range(400)]
        places = list(zip(*drawn, strict=True))
        self.assertEqual([len(set(place)) > 24 for place in places], [True] * 4)       # of 32, in each of four places
        for secret in drawn:
            self.assertRegex(crypto.pairing_code(**self.seen(secret=secret)), protocol.CODE)

    def test_a_typed_code_is_read_kindly(self):
        for typed in ("8H3F-WXV4", "8h3fwxv4", " 8H3F - WXV4 ", "8h3f wxv4\n"):
            self.assertEqual(crypto.normalize_code(typed), "8H3FWXV4")
        self.assertEqual(crypto.normalize_code("oil0-ILO1"), "01101101")


if __name__ == "__main__":
    unittest.main()
