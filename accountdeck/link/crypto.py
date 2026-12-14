"""Sealed notes, one-time receive keys, invites and the pairing code (SPEC §4.2-4.7). P1 fills it; P0 fixes the names,
arguments and return shapes. `cryptography` only: X25519 for agreement, Ed25519 for signatures, HKDF-SHA256 (32-byte
output) for every key, AES-256-GCM for every seal, `os.urandom` for nonces and ids.

Keys (§4.2), all HKDF-SHA256 (input keying material; salt; info):
    direction key K(a→b)   X25519(priv_a, pub_b); group (16 bytes); NOTE_INFO + mac_a + mac_b
    join key K_join        invite_token; group; JOIN_INFO + invite_id + mac_new
    sign-in key K_s        X25519(eph_priv, otk_pub); move id (16 bytes);
                           SIGNIN_INFO + giver + receiver + otk_id + epoch (8 bytes big-endian)
    pairing code (5 bytes) nonce_new + nonce_main (2 x 32 bytes); invite_token; CODE_INFO + transcript
Ids go into infos as raw bytes (16 for Macs, groups and moves, 8 for one-time keys and invites).
§4.2 also puts X25519(priv_new, pub_main) into K_join, but the Main Mac cannot compute that: the new Mac's public key
is inside the note K_join seals. The invite token alone is enough. Only the two Macs have it (the relay never gets it),
the join notes carry no secret, and what proves who joined is the pairing code, not this key.

A note (§4.3, offsets in protocol): magic, wire version, slot, flags, reserved, group, sender, recipient, seq (u64),
nonce, ciphertext length (u32), AES-256-GCM(key, nonce, payload JSON, aad = bytes 0-63), then an Ed25519 signature
over SIGNATURE_CONTEXT + every byte before it. Every failure to read or open raises LinkCryptoError, whose `reason`
is the code link.note_dropped logs; the message never carries key, token or note bytes.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..core import DeckError

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

NOTE_INFO = b"AD2 link note v1"
JOIN_INFO = b"AD2 link join v1"
SIGNIN_INFO = b"AD2 link signin v1"
CODE_INFO = b"AD2 link code v1"
PAIR_TRANSCRIPT = b"AD2 link pair v1"          # transcript = SHA-256(PAIR_TRANSCRIPT + group + ... + commit), §4.7
SIGNATURE_CONTEXT = b"AD2 link sig v1"
SIGNIN_AAD = b"AD2S"                           # aad of a sealed sign-in: SIGNIN_AAD + move id + otk id + epoch (8 BE)
INVITE_VERSION = 1
INVITE_CARRIERS = {1: "relay", 2: "folder"}    # the invite's carrier byte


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
    invite_id: str         # 16 hex
    invite_token: bytes    # 32 bytes; a secret
    main_mac: str
    main_x25519: bytes
    main_ed25519: bytes
    expires: float
    pv: tuple[int, int]
    carrier: dict


@dataclass(frozen=True)
class Identity:
    """This Mac's identity (§4.1): its 32-hex id and private keys. Lives only in the keychain item (keyring.py)."""
    mac: str
    x25519: X25519PrivateKey
    ed25519: Ed25519PrivateKey


class LinkCryptoError(DeckError):
    """A note, sealed sign-in, invite or code that does not read, open or verify. `reason` is a short code for the
    log ("length", "magic", "wire_version", "signature", "aead", "too_large", "checksum", "expired", ...)."""

    def __init__(self, message, reason, code="invalid"):
        super().__init__(message, code)
        self.reason = reason


def new_identity() -> Identity:
    """A new Mac id (16 random bytes) with fresh X25519 and Ed25519 key pairs."""
    raise NotImplementedError("crypto.new_identity: P1")


def direction_key(own: Identity, peer_x25519: bytes, *, group: str, sender: str, recipient: str) -> bytes:
    """K(sender→recipient), 32 bytes. Either Mac computes both directions from its own private key and the other's
    public key; K(a→b) != K(b→a), so a note can never be reflected back to its sender."""
    raise NotImplementedError("crypto.direction_key: P1")


def join_key(invite: Invite, joiner: str) -> bytes:
    """K_join, 32 bytes: seals and opens the join notes (slot 3) that Mac `joiner` sends for `invite`. `joiner` is the
    new Mac's id: its own there, the note's `header.sender` on the Main Mac."""
    raise NotImplementedError("crypto.join_key: P1")


def seal_note(signer: Identity, key: bytes, *, group: str, recipient: str, slot: int, seq: int, payload: dict) -> bytes:
    """The note bytes: payload as UTF-8 JSON, zlib level 6 when smaller (flag bit 0), sealed with `key` under a random
    nonce and signed by `signer`. LinkCryptoError("too_large") past protocol.NOTE_MAX."""
    raise NotImplementedError("crypto.seal_note: P1")


def read_header(note: bytes) -> NoteHeader:
    """The header without opening the note (length, magic and layout checked); it says which key opens it and which
    peer's key verifies it. LinkCryptoError("wire_version") for a wire version this build does not know: the caller
    remembers that the peer is newer (§4.8)."""
    raise NotImplementedError("crypto.read_header: P1")


def open_note(note: bytes, *, key: bytes, verify_key: bytes | None) -> tuple[NoteHeader, dict]:
    """(header, payload dict) of a note: the signature checked first with the sender's Ed25519 public key
    `verify_key`, then AES-GCM opened, then decompressed to at most protocol.PAYLOAD_MAX and parsed. `verify_key` is
    None only for a join note (slot 3), whose signing key is inside its payload (§4.3): the caller then opens it again
    with that key as `verify_key`, so the signature is still checked before anything in the payload is used. The seq
    check and protocol.check are the caller's. The keys for a join or welcome note come from Pairing.keys."""
    raise NotImplementedError("crypto.open_note: P1")


def new_otk() -> tuple[str, bytes, bytes]:
    """A one-time receive key: (16-hex id, 32-byte private key, 32-byte public key)."""
    raise NotImplementedError("crypto.new_otk: P1")


def seal_signin(signin: dict, *, otk_id: str, otk_pub: bytes, move_id: str, giver: str, receiver: str,
                epoch: int) -> bytes:
    """eph_pub (32) | nonce (12) | AES-256-GCM(K_s, nonce, json(signin), aad) for the receiver's one-time key (§4.4).
    `signin` is {"provider", "identity", "record", "fingerprint", "login_ends_at"}."""
    raise NotImplementedError("crypto.seal_signin: P1")


def open_signin(sealed: bytes, *, otk_id: str, otk_private: bytes, move_id: str, giver: str, receiver: str,
                epoch: int) -> dict:
    """The sign-in dict of `sealed`; LinkCryptoError("unreadable") when it does not open (the move is declined with
    reason "unreadable")."""
    raise NotImplementedError("crypto.open_signin: P1")


def encode_invite(invite: Invite) -> str:
    """protocol.INVITE_PREFIX + upper-case Crockford base32 (no padding) of the invite's bytes (§4.6), checksum
    included."""
    raise NotImplementedError("crypto.encode_invite: P1")


def decode_invite(text: str, *, now: float) -> Invite:
    """The invite in `text` (spaces and line breaks ignored); LinkCryptoError for a wrong prefix, version, length or
    checksum ("checksum") and for one past its expiry ("expired": "This invite has expired. Make a new one on
    Mac Studio.")."""
    raise NotImplementedError("crypto.decode_invite: P1")


def pairing_code(*, nonce_new: bytes, nonce_main: bytes, invite_token: bytes, transcript: bytes) -> str:
    """The 8-character code "ABCD-EFGH" (40 bits of HKDF, Crockford base32) both Macs show or ask for (§4.7)."""
    raise NotImplementedError("crypto.pairing_code: P1")


def normalize_code(text: str) -> str:
    """A typed code made comparable: upper case, "-" and spaces dropped, I and L read as 1, O as 0. Compared in
    constant time by the caller (hmac.compare_digest)."""
    raise NotImplementedError("crypto.normalize_code: P1")
