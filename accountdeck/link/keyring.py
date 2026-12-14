"""This Mac's link keys and restore marks, in one login-keychain item (SPEC §3.4). P1 fills it.

The item: service "AccountDeck2 link", account `keychain.vault_account(data_dir)`, written with
`keychain.set_bytes` and read with `keychain.get_bytes` as UTF-8 JSON:

    {"v": 1, "mac": "<32 hex>", "x25519": "<b64: 32-byte private key>", "ed25519": "<b64: 32-byte private seed>",
     "relay_token": "<b64: 32 bytes>" | null, "group": "<32 hex>" | null, "ledger": <int>, "seq_block": <int>}

Made at the first link action (Set Up Linking on the Main Mac, Join on a new Mac), deleted by Unlink and by removal.
`ledger` and `seq_block` are the restore guard (§6.11), and they are written in opposite orders:
- `ledger`: the database first, then here. This item is ahead of the database only when the database is an older one
  put back (LinkStore.behind), never because a write was cut short.
- `seq_block`: here first, then link_meta (§4.3), and no note in the new range is sent before this write succeeded. A
  restored or cut-short database can then never make a seq repeat. (§3.4 gives both the first order; §4.3 is the rule
  for `seq_block`.)
The frozen vault key item "AccountDeck2 vault" is never touched. Tests pass `keychain`, a temporary keychain file; in
safe mode `keychain.check_keychain` refuses the login keychain anyway. Nothing from the item is ever logged or put in
the state.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

SERVICE = "AccountDeck2 link"          # frozen once 2.4 is released, like "AccountDeck2 vault"
FORMAT = 1


@dataclass
class KeyringDoc:
    """The item's content, keys as raw bytes."""
    mac: str
    x25519: bytes                       # 32-byte X25519 private key
    ed25519: bytes                      # 32-byte Ed25519 private seed
    relay_token: bytes | None           # this Mac's relay bearer token; None with a folder carrier
    group: str | None                   # None until this Mac is linked (a joining Mac has keys before a group)
    ledger: int
    seq_block: int


class Keyring:
    """The link item of the data folder `data_dir`; `keychain` names a keychain file (tests), else the login
    keychain."""

    def __init__(self, data_dir: Path, *, keychain: str | None = None):
        self.data_dir, self.keychain = Path(data_dir), keychain

    def load(self) -> KeyringDoc | None:
        """The item, or None when there is none. A KeychainError when the keychain cannot be read (locked,
        refused): no move starts then (§9)."""
        raise NotImplementedError("Keyring.load: P1")

    def save(self, doc: KeyringDoc) -> None:
        """Writes the whole item; ledger and seq_block never go down."""
        raise NotImplementedError("Keyring.save: P1")

    def delete(self) -> None:
        """Deletes the item (Unlink, removal); no error when it is already gone."""
        raise NotImplementedError("Keyring.delete: P1")
