"""Sealed notes, one-time receive keys, invites and the pairing code (SPEC §4.2-4.7). `cryptography` only: X25519 for
agreement, Ed25519 for signatures, HKDF-SHA256 (32-byte output) for every key, AES-256-GCM for every seal, `os.urandom`
for nonces and ids. No I/O and no clock; nothing here logs.

Keys (§4.2), all HKDF-SHA256 (input keying material; salt; info):
    direction key K(a→b)   X25519(priv_a, pub_b); group (16 bytes); NOTE_INFO + mac_a + mac_b
    join key K_join        invite_token; group; JOIN_INFO + invite_id + mac_new
    invite's relay token   invite_token; group; INVITE_RELAY_INFO
    sign-in key K_s        X25519(eph_priv, otk_pub); move id (16 bytes);
                           SIGNIN_INFO + giver + receiver + otk_id + epoch (8 bytes big-endian)
    pairing code (5 bytes) nonce_new + nonce_main (2 x 32 bytes); invite_token; CODE_INFO + transcript + secret
    proof of the code      X25519(main, new) + nonce_new + nonce_main; invite_token; PROOF_INFO + transcript + secret
Ids go into infos as raw bytes (16 for Macs, groups and moves, 8 for one-time keys and invites), the secret as its four
characters.
The join key comes from the invite token alone: the Main Mac cannot compute one that needs the new Mac's public key,
which is inside the note the key seals. That is enough. Only the two Macs have the token (the relay gets a value derived
from it, never the token), the join notes carry no secret, and what proves who joined is the pairing code, not this key.

A note (§4.3, offsets in protocol): magic, wire version, slot, flags, reserved, group, sender, recipient, seq (u64),
nonce, ciphertext length (u32), AES-256-GCM(key, nonce, payload JSON, aad = bytes 0-63), then an Ed25519 signature
over SIGNATURE_CONTEXT + every byte before it. Every failure to read or open raises LinkCryptoError, whose `reason`
is the code link.note_dropped logs; the message never carries key, token or note bytes, and no class here shows a
secret in its repr.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
import re
import struct
import zlib

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ..config import safe_mode
from ..core import DeckError
from . import protocol

NOTE_INFO = b"AD2 link note v1"
JOIN_INFO = b"AD2 link join v1"
INVITE_RELAY_INFO = b"AD2 link invite relay v1"
SIGNIN_INFO = b"AD2 link signin v1"
CODE_INFO = b"AD2 link code v1"
PROOF_INFO = b"AD2 link proof v1"
PAIR_TRANSCRIPT = b"AD2 link pair v1"          # transcript = SHA-256(PAIR_TRANSCRIPT + invite + ... + commit), §4.7
SIGNATURE_CONTEXT = b"AD2 link sig v1"
SIGNIN_AAD = b"AD2S"                           # aad of a sealed sign-in: SIGNIN_AAD + move id + otk id + epoch (8 BE)
INVITE_VERSION = 1
INVITE_CARRIERS = {1: "relay", 2: "folder"}    # the invite's carrier byte
LINK_FOLDER = "AccountDeck2 Link "             # ... + the group's first 8 hex: the shared folder's name (§4.12)

KEY_SIZE = 32
TAG_SIZE = 16
# magic, wire version, slot, flags, reserved, group, sender, recipient, seq
_HEADER = struct.Struct(">4sBBBB16s16s16sQ")
_SEALED = struct.Struct(">12sI")               # nonce, ciphertext length
_INVITE = struct.Struct(">BB16s8s32s16s32s32sQBBBH")     # §4.6, up to the carrier text; then the 4-byte check
_CHECK_SIZE = 4
_INVITE_CHARS_MAX = 2000                       # an invite is about 320 characters; no more than this is even decoded
_FIELD_PRIME = 2 ** 255 - 19
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CROCKFORD_VALUES = {**{char: value for value, char in enumerate(_CROCKFORD)}, "I": 1, "L": 1, "O": 0}
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_RELAY = re.compile(rf"https://{_LABEL}(?:\.{_LABEL})*(?::([0-9]{{1,5}}))?")
_TEST_RELAY = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})")    # the tests' loopback relay, in safe mode only

NOT_AN_INVITE = "That isn't an AccountDeck invite. Copy the whole invite from the Main Mac."
DAMAGED_INVITE = "This invite is incomplete or was changed. Copy it again from the Main Mac."
NEWER_INVITE = "This invite was made by a newer AccountDeck. Update AccountDeck on this Mac."
EXPIRED_INVITE = "This invite has expired. Make a new one on the Main Mac."


@dataclass(frozen=True)
class NoteHeader:
    """The authenticated header of a note (bytes 0-63), ids as lower-case hex."""
    version: int
    slot: int              # protocol.SLOT_NUMBERS
    flags: int
    group: str
    sender: str            # for slot 3 (join): the joining Mac's new id
    recipient: str
    seq: int


@dataclass(frozen=True)
class Invite:
    """An invite (§4.6) as decoded: `carrier` is {"kind": "relay", "url": "https://<host>"} or {"kind": "folder",
    "name": <the link folder's name>}; `pv` the Main Mac's (min, max)."""
    group: str
    invite_id: str                              # 16 hex
    invite_token: bytes = field(repr=False)     # 32 bytes; a secret
    main_mac: str
    main_x25519: bytes
    main_ed25519: bytes
    expires: float
    pv: tuple[int, int]
    carrier: dict


@dataclass(frozen=True, repr=False)
class Identity:
    """This Mac's identity (§4.1): its 32-hex id and private keys. Lives only in the keychain item (keyring.py)."""
    mac: str
    x25519: X25519PrivateKey
    ed25519: Ed25519PrivateKey

    @property
    def x25519_public(self) -> bytes:
        return self.x25519.public_key().public_bytes_raw()

    @property
    def ed25519_public(self) -> bytes:
        return self.ed25519.public_key().public_bytes_raw()

    def __repr__(self):
        return f"Identity({protocol.short_ref('mac', self.mac)})"


class LinkCryptoError(DeckError):
    """A note, sealed sign-in, invite or code that does not read, open or verify. `reason` is a short code for the
    log: "length", "magic", "wire_version", "layout", "too_large", "signature", "aead", "payload" and "key" for a note,
    "unreadable" for a sign-in, "prefix", "checksum", "version" and "expired" for an invite."""

    def __init__(self, message, reason, code="invalid"):
        super().__init__(message, code)
        self.reason = reason


# ---- keys ----

def new_identity() -> Identity:
    """A new Mac id (16 random bytes) with fresh X25519 and Ed25519 key pairs."""
    return Identity(os.urandom(16).hex(), X25519PrivateKey.generate(), Ed25519PrivateKey.generate())


def direction_key(own: Identity, peer_x25519: bytes, *, group: str, sender: str, recipient: str) -> bytes:
    """K(sender→recipient), 32 bytes. Either Mac computes both directions from its own private key and the other's
    public key; K(a→b) != K(b→a), so a note can never be reflected back to its sender."""
    if sender == recipient or own.mac not in (sender, recipient):
        raise ValueError("A direction key is between this Mac and another one.")
    return _hkdf(_agree(own.x25519, peer_x25519), salt=_raw(group), info=NOTE_INFO + _raw(sender) + _raw(recipient))


def join_key(invite: Invite, joiner: str) -> bytes:
    """K_join, 32 bytes: seals and opens the join notes (slot 3) that Mac `joiner` sends for `invite`. `joiner` is the
    new Mac's id: its own there, the note's `header.sender` on the Main Mac."""
    return _hkdf(invite.invite_token, salt=_raw(invite.group),
                 info=JOIN_INFO + _raw(invite.invite_id, 8) + _raw(joiner))


def invite_relay_token(invite: Invite) -> bytes:
    """The relay token of the member `invite-<id>` (32 bytes). Derived from the invite token, so the relay never gets
    the secret that seals the join notes and feeds the pairing code."""
    return _hkdf(invite.invite_token, salt=_raw(invite.group), info=INVITE_RELAY_INFO)


def _hkdf(material: bytes, *, salt: bytes, info: bytes, size: int = KEY_SIZE) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=size, salt=salt, info=info).derive(material)


def _agree(private: X25519PrivateKey, public: bytes) -> bytes:
    """X25519 with another Mac's public key. Refuses a key that gives an all-zero secret, and one in any but its
    standard form: X25519 itself ignores the top bit, so two different byte strings would otherwise be one key."""
    public = bytes(public)
    try:
        if int.from_bytes(public, "little") >= _FIELD_PRIME:
            raise ValueError("not in standard form")
        return private.exchange(X25519PublicKey.from_public_bytes(public))
    except ValueError:
        raise LinkCryptoError("The other Mac sent a key that can't be used.", "key") from None


def _raw(identifier: str, size: int = 16) -> bytes:
    """A hex id as its raw bytes."""
    raw = bytes.fromhex(identifier)
    if len(raw) != size:
        raise ValueError(f"An id of {size} bytes is needed here.")
    return raw


# ---- notes (§4.3) ----

def seal_note(signer: Identity, key: bytes, *, group: str, recipient: str, slot: int, seq: int, payload: dict) -> bytes:
    """The note bytes: payload as UTF-8 JSON, zlib level 6 when smaller (flag bit 0), sealed with `key` under a random
    nonce and signed by `signer`. LinkCryptoError("too_large") past protocol.NOTE_MAX."""
    if slot not in protocol.SLOT_NAMES:
        raise ValueError(f"Unknown slot number {slot!r}")
    data, flags = _json(payload), 0
    if len(data) > protocol.PAYLOAD_MAX:
        raise LinkCryptoError("This note is too large to send.", "too_large")
    packed = zlib.compress(data, 6)
    if len(packed) < len(data):
        data, flags = packed, protocol.FLAG_ZLIB
    head = _HEADER.pack(protocol.MAGIC, protocol.WIRE_VERSION, slot, flags, 0, _raw(group), _raw(signer.mac),
                        _raw(recipient), seq)
    nonce = os.urandom(protocol.NONCE_SIZE)
    sealed = AESGCM(key).encrypt(nonce, data, head)
    body = head + _SEALED.pack(nonce, len(sealed)) + sealed
    note = body + signer.ed25519.sign(SIGNATURE_CONTEXT + body)
    if len(note) > protocol.NOTE_MAX:
        raise LinkCryptoError("This note is too large to send.", "too_large")
    return note


def read_header(note: bytes) -> NoteHeader:
    """The header without opening the note (length, magic and layout checked); it says which key opens it and which
    peer's key verifies it. LinkCryptoError("wire_version") for a wire version this build does not know: the caller
    remembers that the peer is newer (§4.8)."""
    if len(note) > protocol.NOTE_MAX:
        raise _dropped("too_large")
    if len(note) <= len(protocol.MAGIC):
        raise _dropped("length")
    if note[:len(protocol.MAGIC)] != protocol.MAGIC:
        raise _dropped("magic")
    if note[len(protocol.MAGIC)] != protocol.WIRE_VERSION:      # before the layout, which another version may change
        raise _dropped("wire_version")
    if len(note) < protocol.HEADER_SIZE + TAG_SIZE + protocol.SIGNATURE_SIZE:
        raise _dropped("length")
    _magic, version, slot, flags, reserved, group, sender, recipient, seq = _HEADER.unpack_from(note)
    _nonce, size = _SEALED.unpack_from(note, protocol.AAD_SIZE)
    if size < TAG_SIZE or len(note) != protocol.HEADER_SIZE + size + protocol.SIGNATURE_SIZE:
        raise _dropped("length")
    if slot not in protocol.SLOT_NAMES or flags & ~protocol.FLAG_ZLIB or reserved:
        raise _dropped("layout")
    return NoteHeader(version, slot, flags, group.hex(), sender.hex(), recipient.hex(), seq)


def open_note(note: bytes, *, key: bytes, verify_key: bytes | None) -> tuple[NoteHeader, dict]:
    """(header, payload dict) of a note: the signature checked first with the sender's Ed25519 public key
    `verify_key`, then AES-GCM opened, then decompressed to at most protocol.PAYLOAD_MAX and parsed. `verify_key` is
    None only for a join note (slot 3), whose signing key is inside its payload (§4.3): the caller then opens it again
    with that key as `verify_key`, so the signature is still checked before anything in the payload is used. The seq
    check and protocol.check are the caller's. The keys for a join or welcome note come from Pairing.keys."""
    note = bytes(note)
    header = read_header(note)
    body, signature = note[:-protocol.SIGNATURE_SIZE], note[-protocol.SIGNATURE_SIZE:]
    if verify_key is not None:
        try:
            Ed25519PublicKey.from_public_bytes(bytes(verify_key)).verify(signature, SIGNATURE_CONTEXT + body)
        except (InvalidSignature, ValueError):          # ValueError: a join note that names something else than a key
            raise _dropped("signature") from None
    elif header.slot != protocol.SLOT_NUMBERS["join"]:
        raise _dropped("signature")
    nonce = body[protocol.AAD_SIZE:protocol.AAD_SIZE + protocol.NONCE_SIZE]
    try:
        data = AESGCM(key).decrypt(nonce, body[protocol.HEADER_SIZE:], body[:protocol.AAD_SIZE])
    except InvalidTag:
        raise _dropped("aead") from None
    if header.flags & protocol.FLAG_ZLIB:
        data = _unpacked(data)
    return header, _parsed(data, "payload")


def _dropped(reason: str) -> LinkCryptoError:
    return LinkCryptoError("A note from another Mac could not be read.", reason)


def _unpacked(data: bytes) -> bytes:
    """The decompressed payload. It stops one byte past the limit, so a small note that would unpack to gigabytes costs
    no more than that."""
    unpacker = zlib.decompressobj()
    try:
        out = unpacker.decompress(data, protocol.PAYLOAD_MAX + 1)
    except zlib.error:
        raise _dropped("payload") from None
    if len(out) > protocol.PAYLOAD_MAX:
        raise _dropped("too_large")
    if not unpacker.eof or unpacker.unused_data:
        raise _dropped("payload")
    return out


def _json(value: dict) -> bytes:
    """Compact JSON in ASCII (which is UTF-8): a name or label with half a surrogate pair still encodes."""
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")


def _parsed(data: bytes, reason: str) -> dict:
    """The JSON object in `data`. Numbers the database could not keep are refused: NaN, infinity (also as 1e999) and
    anything beyond 64 bits."""
    def number(text):
        value = int(text) if text.lstrip("-").isdigit() else float(text)
        if not -2 ** 63 <= value < 2 ** 63:         # false for NaN as well
            raise ValueError("not a number a Mac sends")
        return value
    try:
        value = json.loads(data.decode("utf-8"), parse_constant=number, parse_float=number, parse_int=number)
    except (ValueError, RecursionError):
        raise _dropped(reason) from None
    if not isinstance(value, dict):
        raise _dropped(reason)
    return value


# ---- a sign-in in transit (§4.4) ----

def new_otk() -> tuple[str, bytes, bytes]:
    """A one-time receive key: (16-hex id, 32-byte private key, 32-byte public key)."""
    private = X25519PrivateKey.generate()
    return os.urandom(8).hex(), private.private_bytes_raw(), private.public_key().public_bytes_raw()


def seal_signin(signin: dict, *, otk_id: str, otk_pub: bytes, move_id: str, giver: str, receiver: str,
                epoch: int) -> bytes:
    """eph_pub (32) | nonce (12) | AES-256-GCM(K_s, nonce, json(signin), aad) for the receiver's one-time key (§4.4).
    `signin` is {"provider", "identity", "record", "fingerprint", "login_ends_at"}."""
    ephemeral, nonce = _ephemeral(), os.urandom(protocol.NONCE_SIZE)
    key, aad = _signin_key(_agree(ephemeral, otk_pub), otk_id, move_id, giver, receiver, epoch)
    return ephemeral.public_key().public_bytes_raw() + nonce + AESGCM(key).encrypt(nonce, _json(signin), aad)


def open_signin(sealed: bytes, *, otk_id: str, otk_private: bytes, move_id: str, giver: str, receiver: str,
                epoch: int) -> dict:
    """The sign-in dict of `sealed`; LinkCryptoError("unreadable") when it does not open (the move is declined with
    reason "unreadable")."""
    sealed = bytes(sealed)
    start = KEY_SIZE + protocol.NONCE_SIZE
    try:
        if len(sealed) < start + TAG_SIZE:
            raise ValueError("too short")
        shared = _agree(X25519PrivateKey.from_private_bytes(bytes(otk_private)), sealed[:KEY_SIZE])
        key, aad = _signin_key(shared, otk_id, move_id, giver, receiver, epoch)
        return _parsed(AESGCM(key).decrypt(sealed[KEY_SIZE:start], sealed[start:], aad), "unreadable")
    except (InvalidTag, LinkCryptoError, OverflowError, ValueError):      # OverflowError: an epoch past 8 bytes
        raise LinkCryptoError("A sign-in from another Mac could not be opened.", "unreadable") from None


def _ephemeral() -> X25519PrivateKey:
    return X25519PrivateKey.generate()


def _signin_key(shared: bytes, otk_id: str, move_id: str, giver: str, receiver: str, epoch: int) -> tuple[bytes, bytes]:
    """(K_s, associated data): both bind the move, the one-time key and the epoch, the key the two Macs too."""
    move, otk, count = _raw(move_id), _raw(otk_id, 8), epoch.to_bytes(8, "big")
    return (_hkdf(shared, salt=move, info=SIGNIN_INFO + _raw(giver) + _raw(receiver) + otk + count),
            SIGNIN_AAD + move + otk + count)


# ---- the invite (§4.6) ----

def relay_url(text: str) -> str | None:
    """`text` as the relay address that is stored and put into invites, "https://<host>" with an optional port; None
    when it is anything else (another scheme, a path, a query, a name and password)."""
    url = str(text or "").strip().lower().removesuffix("/")
    match = _RELAY.fullmatch(url) or (_TEST_RELAY.fullmatch(url) if safe_mode() else None)
    return url if match is not None and 0 < int(match[1] or 443) < 65536 else None


def link_folder(group: str) -> str:
    """The name of a link's folder inside the shared folder the owner chose (§4.12)."""
    return LINK_FOLDER + group[:8]


def encode_invite(invite: Invite) -> str:
    """protocol.INVITE_PREFIX + upper-case Crockford base32 (no padding) of the invite's bytes (§4.6), checksum
    included."""
    raw = _invite_bytes(invite)
    return protocol.INVITE_PREFIX + _to_crockford(raw + _check_bytes(raw))


def _invite_bytes(invite: Invite) -> bytes:
    """All that an invite says (§4.6), without the checksum. The pairing code covers these bytes, so every field is in
    them, and an invite that was read gives back exactly the ones it was read from."""
    if any(len(value) != KEY_SIZE for value in (invite.invite_token, invite.main_x25519, invite.main_ed25519)):
        raise ValueError("A token and a public key are 32 bytes.")          # struct would cut or fill up in silence
    kind = invite.carrier["kind"]
    number = next(number for number, name in INVITE_CARRIERS.items() if name == kind)
    text = invite.carrier["url" if kind == "relay" else "name"].encode("utf-8")
    return _INVITE.pack(INVITE_VERSION, 0, _raw(invite.group), _raw(invite.invite_id, 8), invite.invite_token,
                        _raw(invite.main_mac), invite.main_x25519, invite.main_ed25519, int(invite.expires),
                        *invite.pv, number, len(text)) + text


def decode_invite(text: str, *, now: float) -> Invite:
    """The invite in `text` (spaces and line breaks ignored); LinkCryptoError for a wrong prefix, version, length or
    checksum ("checksum") and for one past its expiry ("expired"). The checksum only catches a copying mistake: an
    invite someone changed on purpose is caught by the pairing code."""
    compact = "".join(str(text).split()).upper()
    if not compact.startswith(protocol.INVITE_PREFIX):
        raise LinkCryptoError(NOT_AN_INVITE, "prefix")
    raw = _from_crockford(compact[len(protocol.INVITE_PREFIX):])
    if raw is None or len(raw) <= _CHECK_SIZE or _check_bytes(raw[:-_CHECK_SIZE]) != raw[-_CHECK_SIZE:]:
        raise LinkCryptoError(DAMAGED_INVITE, "checksum")
    if raw[0] != INVITE_VERSION:
        raise LinkCryptoError(NEWER_INVITE, "version")
    if len(raw) < _INVITE.size + _CHECK_SIZE:
        raise LinkCryptoError(DAMAGED_INVITE, "checksum")
    (_version, flags, group, invite_id, token, main_mac, x25519, ed25519, expires, pv_min, pv_max, number,
     size) = _INVITE.unpack_from(raw)
    if flags or number not in INVITE_CARRIERS:                  # something this build does not know how to follow
        raise LinkCryptoError(NEWER_INVITE, "version")
    place = raw[_INVITE.size:-_CHECK_SIZE]
    carrier = _invite_carrier(INVITE_CARRIERS[number], place, group.hex()) if len(place) == size else None
    if carrier is None or not 1 <= pv_min <= pv_max or int(float(expires)) != expires:      # no time a Mac writes
        raise LinkCryptoError(DAMAGED_INVITE, "checksum")
    if now >= expires:
        raise LinkCryptoError(EXPIRED_INVITE, "expired")
    return Invite(group.hex(), invite_id.hex(), token, main_mac.hex(), x25519, ed25519, float(expires),
                  (pv_min, pv_max), carrier)


def _invite_carrier(kind: str, place: bytes, group: str) -> dict | None:
    """The carrier an invite names, or None when it is not one this Mac would use. A folder's name is the one its group
    gives it and nothing else, so an invite can never name a path."""
    try:
        text = place.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if kind == "relay":
        return {"kind": "relay", "url": text} if relay_url(text) == text else None
    return {"kind": "folder", "name": text} if text == link_folder(group) else None


def _check_bytes(raw: bytes) -> bytes:
    return hashlib.sha256(raw).digest()[:_CHECK_SIZE]


def _to_crockford(raw: bytes) -> str:
    spare = -len(raw) * 8 % 5
    number = int.from_bytes(raw, "big") << spare
    return "".join(_CROCKFORD[number >> shift & 31] for shift in range(len(raw) * 8 + spare - 5, -1, -5))


def _from_crockford(text: str) -> bytes | None:
    """The bytes `text` encodes, or None: an unknown character, or bits left over that no encoder writes."""
    number = 0
    if len(text) > _INVITE_CHARS_MAX:
        return None
    for char in text:
        value = _CROCKFORD_VALUES.get(char)
        if value is None:
            return None
        number = number << 5 | value
    spare = len(text) * 5 % 8
    if spare >= 5 or number & ((1 << spare) - 1):
        return None
    return (number >> spare).to_bytes(len(text) * 5 // 8, "big")


# ---- the pairing code (§4.7, §0A A8) ----
# The code has two parts, and each protects one Mac. The checked part, its first four characters, is computed from all
# that both Macs saw: the Main Mac lets in nobody who saw something else. The secret part, the last four, is the new
# Mac's own, shown on its screen and never sent: the Main Mac's welcome proves that it was typed there, and the new Mac
# links to nobody who can't prove it. Each is 20 bits, which stop single guesses but no search, so neither may ever be
# tried twice without the owner: pairing.py sees to that.

def commitment(nonce: bytes) -> str:
    """What the new Mac sends of its nonce before it sees the Main Mac's: its SHA-256, as hex."""
    return hashlib.sha256(nonce).hexdigest()


def new_code_secret() -> str:
    """The secret part of a new Mac's code: 20 random bits. They leave that Mac on its screen only."""
    return _to_crockford(os.urandom(5))[:4]


def pair_transcript(invite: Invite, *, new_mac: str, new_x25519: bytes, new_ed25519: bytes, commit: str) -> bytes:
    """Who pairs with whom, and how (32 bytes): the whole invite, so also the relay's address, the expiry and the
    protocol versions, then the new Mac's id, public keys and commitment. Each Mac makes it from what it saw itself, so
    whoever changed any of it on its way gets two different codes."""
    if len(new_x25519) != KEY_SIZE or len(new_ed25519) != KEY_SIZE:
        raise ValueError("A public key is 32 bytes.")       # joined without separators: every part has a known size
    return hashlib.sha256(PAIR_TRANSCRIPT + _invite_bytes(invite) + _raw(new_mac) + new_x25519 + new_ed25519
                          + _raw(commit, 32)).digest()


def pairing_code(*, nonce_new: bytes, nonce_main: bytes, invite_token: bytes, transcript: bytes, secret: str) -> str:
    """The code "ABCD-EFGH" the new Mac shows: the checked part (20 bits of HKDF), then the secret part. The Main Mac
    makes it from the secret part that was typed there and compares all eight characters. The checked part is computed
    over the secret part too: so a slip in either is noticed there, and nobody can tell from it which one was wrong."""
    code = _to_crockford(_hkdf(nonce_new + nonce_main, salt=invite_token,
                               info=CODE_INFO + transcript + secret.encode("ascii"), size=5))
    return f"{code[:4]}-{secret}"


def pairing_proof(own: Identity, peer_x25519: bytes, *, nonce_new: bytes, nonce_main: bytes, invite_token: bytes,
                  transcript: bytes, secret: str) -> bytes:
    """What the Main Mac's welcome carries to show that the secret part was typed there (32 bytes). Only the two Macs
    can make it, not somebody who has the invite and every nonce, and it fits this one join only. Compared in constant
    time by the caller."""
    return _hkdf(_agree(own.x25519, peer_x25519) + nonce_new + nonce_main, salt=invite_token,
                 info=PROOF_INFO + transcript + secret.encode("ascii"))


def normalize_code(text: str) -> str:
    """A typed code made comparable: upper case, "-" and spaces dropped, I and L read as 1, O as 0. Compared in
    constant time by the caller (hmac.compare_digest)."""
    return "".join(str(text).split()).replace("-", "").upper().translate(str.maketrans("ILO", "110"))
