"""A sign-in moving between two Macs: lend, give back, deliver (SPEC §6). P3 fills it; P0 fixes the names.

"Freeze, then send; take, then confirm" (§6.1): the giver writes the move `freezing`, keeps the newest good record as
the vault record `link-out-<move id>` ({"v": 1, "provider", "identity", "record"}), freezes its copy (owner "moved",
`vault.remove`, a live login taken out under the switch locks), writes `sent` and raises the ledger; only then does the
move ride in its ctl, sealed to the receiver's one-time key. The receiver writes `taking`, stores the sign-in, then in
one transaction (LinkStore.transaction with update_account) owner "v2", its link row and `took`; only then does it
answer. The giver restores its copy only on an authenticated "declined"; silence is never an answer. Recovery from
`freezing` always undoes, except a delivery, which has no usable copy to restore and carries on.

The states and their order are protocol.FIRST_STATES and NEXT_STATES; LinkStore.add_move and set_move refuse any
other. A move id is decided once (add_move answers False for a known id); an account never has two open moves.

P3 also adds, outside this package: `CredStore.clear(tx)` in platform/credstore.py (both stores: deletes the keychain
item and the fallback file, recorded for rollback) and `CLITransaction.clear_account()` in switch_cli.py (removes
`oauthAccount` from `.claude.json`, document saved first), used by §6.4 G3; the enrollment hand-off of a delivery in
cli_accounts.py and switch_codex.py.
"""
from __future__ import annotations


class Moves:
    """The moves of one LinkService (`service.store` is its LinkStore, `service.engine` the engine; what else it may
    use is listed on LinkService). A move never sends a note itself: it calls `service.raise_ledger()` after each
    durable step and `service.send_soon()` once; the ctl then takes `offered` and `answers`."""

    def __init__(self, service):
        self.service = service

    def recover(self) -> None:
        """At start, before any note is read: undoes every move this Mac left in `freezing` (record back from
        link-out, owner "v2", state `aborted`), finishes every `taking` that stored its sign-in (R5) and re-offers
        every `sent`. A delivery in `freezing` carries on instead (§6.5 D1-D2)."""
        raise NotImplementedError("Moves.recover: P3")

    def lend(self, peer: str, request: dict) -> dict:
        """The Main Mac lends to Linked Mac `peer` for its link-borrow request {"provider", "account"?, "swap_for"?}:
        checks (§7.2, §6.1, §6.10), picks the account and runs G1-G5. Both name accounts by the Main Mac's ids:
        `account` is the row chosen (§6.3 calls it `main_id`), `swap_for` the account it replaces. {"move": <id>} once
        sent, or {"refused": <reason>} (a MOVE_REASONS code; the text comes from words)."""
        raise NotImplementedError("Moves.lend: P3")

    def give_back(self, provider: str, identity: str, *, reason: str) -> dict:
        """A Linked Mac gives a held account back (§6.4): G1-G5. `reason` says what started it: "manual", "idle",
        "recall", "swap" or "unlink". {"move": <id>}, {"waiting": <why>} while a session uses it, or
        {"refused": <reason>}."""
        raise NotImplementedError("Moves.give_back: P3")

    def deliver(self, provider: str, record: dict) -> dict:
        """A Linked Mac sends a new sign-in (Add, Sign In Again) to the Main Mac instead of saving it (§6.5): D1-D3.
        {"move": <id>}."""
        raise NotImplementedError("Moves.deliver: P3")

    def retire(self, provider: str, identity: str) -> None:
        """Retires this Mac's copy of an account (§7.4 merge): owner "moved" and vault.remove, a live login taken out
        first under §6.4 G1-G3. Nothing is sent and the provider is never told."""
        raise NotImplementedError("Moves.retire: P3")

    def forget(self, move_id: str) -> None:
        """Forget This Move (§6.9): the giver deletes link-out without restoring; the move becomes `forgotten` and the
        account ends at Sign In Again here."""
        raise NotImplementedError("Moves.forget: P3")

    def receive_key(self) -> dict:
        """This Mac's current one-time receive key {"id", "pub"} for its ctl's `otk` and the welcome's (§4.4): a new one
        once a taken move used the last, its private half the vault record `link-otk-<id>`. At most MAX_OTKS are kept,
        and one an open move names is never deleted."""
        raise NotImplementedError("Moves.receive_key: P3")

    def offered(self, peer: str) -> list[dict]:
        """This Mac's moves to `peer` still `sent`, as ctl.moves items (protocol.MOVE), each sealed to `peer`'s latest
        one-time key, which its `otk` names."""
        raise NotImplementedError("Moves.offered: P3")

    def answers(self, peer: str) -> list[dict]:
        """This Mac's decisions on `peer`'s moves, as ctl.answers items (protocol.ANSWER), kept until `peer`'s moves no
        longer list them."""
        raise NotImplementedError("Moves.answers: P3")

    def on_moves(self, peer: str, moves: list[dict]) -> None:
        """The moves in a ctl from `peer`: each new id is decided once (R1-R5, or written straight as declined);
        a known id changes nothing. The service calls this and `on_answers` after the transaction that accepted the
        note, not inside it: a take is several durable steps of its own (§6.1), and what a crash leaves undone comes
        again with the next ctl, which lists every open move and answer."""
        raise NotImplementedError("Moves.on_moves: P3")

    def on_answers(self, peer: str, answers: list[dict]) -> None:
        """The answers in a ctl from `peer`: "took" closes the move (G7), "declined" restores this Mac's copy (G7')."""
        raise NotImplementedError("Moves.on_answers: P3")

    def tick(self, now: float, machine) -> None:
        """Once per engine tick: idle counting of borrowed accounts (§6.10), automatic returns, recalls, swaps' old
        accounts (§6.6), unknown moves. `machine` is the tick's ProcessSet."""
        raise NotImplementedError("Moves.tick: P3")
