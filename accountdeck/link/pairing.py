"""Setting up linking, inviting a Mac and joining (SPEC §4.6-4.7). P1 fills it.

Steps P1-P8 of §4.7: the Main Mac makes an invite (kept in memory only: a restart cancels it) and registers the relay
member `invite-<id>`; the new Mac commits to its nonce in join step 1; the Main Mac answers with its nonce in welcome
step 1; the new Mac reveals its nonce in join step 2 and shows the code; the owner types it on the Main Mac (5 tries,
then the invite is burned); on a match the Main Mac adds the peer and sends welcome step 2; the new Mac writes its
link data and sends its first ctl with its inventory; the Main Mac deletes the invite member and builds the merge
plan (§7.4). Payload shapes: protocol.JOIN and protocol.WELCOME.

Answers are the `link-*` actions' (contract.ACTIONS); refusals are DeckError with the texts of §9 ("This invite has
expired. Make a new one on Mac Studio.", "Too many wrong codes. Make a new invite on Mac Studio.").
"""
from __future__ import annotations


class Pairing:
    """The pairing side of one LinkService; what it may use there is listed on LinkService. It seals its own join and
    welcome notes (crypto.seal_note with `service.next_seq()`) and puts them itself: on the Main Mac through
    `service.carrier`, on the new Mac through the carrier it opens as the invite's member and hands to
    `service.connect`. The service's link thread fetches: it asks `keys` how to open a join or welcome note, opens and
    checks it, and calls `on_note`. Neither side has a peer row for the other before P6 and P7, so the seq check of
    these notes is Pairing's, in memory."""

    def __init__(self, service):
        self.service = service

    def setup(self, carrier: dict, setup_token: str | None) -> dict:
        """link-setup on the Main Mac. `carrier` is {"kind": "relay", "url": "https://<host>"} or {"kind": "folder",
        "path": <abs path>}; `setup_token` (relay only) creates the group with POST /v1/groups and is never stored.
        Makes this Mac's identity and keychain item, writes link_meta (role "main"). Answers {}."""
        raise NotImplementedError("Pairing.setup: P1")

    def invite(self) -> dict:
        """link-invite: {"text": <the invite, a secret: only in this answer>, "expires_at": <unix>}. Refused when
        linking is not set up, this Mac does not own the sign-ins (read-only) or it has MAX_LINKED Linked Macs."""
        raise NotImplementedError("Pairing.invite: P1")

    def cancel_invite(self) -> None:
        """link-invite-cancel: forgets the open invite and deletes its relay member."""
        raise NotImplementedError("Pairing.cancel_invite: P1")

    def join(self, text: str, *, folder: str | None = None) -> dict:
        """link-join on the new Mac with the pasted invite: checks it, makes this Mac's identity and relay token, sends
        join step 1. Answers {"state": "waiting"}; the code follows in the state's `link.join`. `folder` is where the
        shared folder is on this Mac: an invite for the folder carrier holds only its name, so it is refused
        without."""
        raise NotImplementedError("Pairing.join: P1")

    def confirm(self, code: str) -> dict:
        """link-confirm on the Main Mac with the code typed: on a match the new Mac becomes a peer. Answers
        {"ok": bool, "tries_left": int}."""
        raise NotImplementedError("Pairing.confirm: P1")

    def view(self, now: float) -> dict:
        """{"invite": ..., "join": ...}: the state's `link.invite` (Main Mac) and `link.join` (new Mac), each in the
        shape of §8.1 or None. Never the invite itself."""
        raise NotImplementedError("Pairing.view: P1")

    def keys(self, header) -> tuple[bytes, bytes | None] | None:
        """(key, verify_key) for crypto.open_note on a join or welcome note with this crypto.NoteHeader, or None when
        no pairing here expects it (the note is dropped). `verify_key` is None only for join step 1, whose signing key
        is in its payload."""
        raise NotImplementedError("Pairing.keys: P1")

    def on_note(self, header, payload: dict) -> None:
        """A join (Main Mac) or welcome (new Mac) note, opened and checked against protocol.JOIN or protocol.WELCOME;
        `header` is the crypto.NoteHeader. While an invite is open the Main Mac's service hands it every accepted ctl
        too: the first from the Mac just added closes the invite (P8)."""
        raise NotImplementedError("Pairing.on_note: P1")
