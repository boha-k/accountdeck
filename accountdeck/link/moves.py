"""A sign-in moving between two Macs: lend, give back, deliver, put away (SPEC §6). P3 fills it; here are the names.

"Freeze, then send; take, then confirm" (§6.1): the giver writes the move `freezing`, keeps the newest good record as
the vault record `link-out-<move id>` (§3.3), freezes its copy (owner "moved", `vault.remove`, a live login taken out
under the switch locks), writes `sent` and raises the ledger; only then does the move ride in its ctl, sealed to the
receiver's one-time key. The receiver writes `taking`, keeps what came as `link-in-<move id>`, proves a Claude Code
login with one renewal, stores it, then in one transaction (LinkStore.transaction with update_account) owner "v2", its
link row and `took`; only then does it answer. The giver restores its copy only on an authenticated "declined"; silence
is never an answer. Recovery from `freezing` always undoes, except a delivery, which has no usable copy to restore and
carries on.

The states and their order are protocol.FIRST_STATES and NEXT_STATES; LinkStore.add_move and set_move refuse any
other. A move id is decided once (add_move answers False for a known id); an account never has two open moves. Holder
and epoch of a link row change when the move closes, never while it is open: the ledger item is worked out from them.

P3 also adds, outside this package: `CLIAccounts.renew_now`, `prove` and `touch` in cli_accounts.py (§6.1);
`CredStore.clear(tx)` in platform/credstore.py (both stores: writes back only `shared(credentials)`, which keeps this
Mac's MCP sign-ins, and never deletes the keychain item, recorded for rollback) and `CLITransaction.clear_account()` in
switch_cli.py (removes `oauthAccount` from `.claude.json`, document saved first), used by §6.4 B3; the enrollment
hand-off of a delivery in cli_accounts.py, accounts.py and switch_codex.py (§6.5).
"""
from __future__ import annotations


class Moves:
    """The moves of one LinkService (`service.store` is its LinkStore, `service.engine` the engine; what else it may
    use is listed on LinkService). A move never sends a note itself: it calls `service.raise_ledger()` after each
    durable step and `service.send_soon()` once; the ctl then takes `offered`, `answers` and the other parts below."""

    def __init__(self, service):
        self.service = service

    # ---- a start (§6.11) ----
    def recover(self) -> None:
        """The open moves at a start, before any note is read: undoes every lend, return and retire this Mac left in
        `freezing` (record back from link-out, owner "v2", state `aborted`), finishes every `taking` that has a
        `link-in` (R4b, R5), offers every `sent` again and deletes what a closed move left. A delivery in `freezing`
        carries on instead (§6.5 D1-D3)."""
        raise NotImplementedError("Moves.recover: P3")

    def restore(self, standing) -> dict:
        """Puts a data folder right that is older than the ledger item. `standing` is Keyring.check's answer with
        `data` "restored", and its docstring says what each row asks for. The database's `ledger` is raised last, so a
        crash makes the next start do it all again; after a link's end that last step is Keyring.forget(store).
        {"away": [labels put away], "signin": [labels that ask for a sign-in]}, for the event, the alert and the
        notice."""
        raise NotImplementedError("Moves.restore: P3")

    # ---- moves ----
    def lend(self, peer: str, request: dict) -> dict:
        """The Main Mac lends to Linked Mac `peer` for its link-borrow request {"provider", "account"?, "swap_for"?,
        "again"?}: checks (§7.2, §6.1, §6.10), picks the account and runs G0-G5. Both name accounts by the Main Mac's
        row ids: `account` is the one chosen, `swap_for` the one it replaces. {"move": <id>} once sent, or {"refused":
        <text>}."""
        raise NotImplementedError("Moves.lend: P3")

    def give_back(self, provider: str, identity: str, *, reason: str) -> dict:
        """A Linked Mac gives an account to the Main Mac (§6.4). `reason` says what started it: "manual", "idle",
        "recall", "swap", "unlink", or "own" for a sign-in that did not come by a move (§7.4). {"move": <id>},
        {"waiting": <text>} while a session uses it (the wish stays in the link row's `back`), or {"refused":
        <text>}."""
        raise NotImplementedError("Moves.give_back: P3")

    def deliver(self, provider: str, record: dict, *, discard) -> dict:
        """A new sign-in made on a Linked Mac (Add, Sign In Again), §6.5: {"kept": True} when this Mac holds the account
        and the record here was replaced; else it goes to the Main Mac, D1-D4, and the answer is {"move": <id>}.
        `discard()` is the caller's clean-up of the sign-in folder, called once the sign-in is stored. Runs on the
        caller's thread, under `cli.mutex`."""
        raise NotImplementedError("Moves.deliver: P3")

    def retire(self, provider: str, identity: str) -> dict:
        """Puts a Linked Mac's own sign-in away without sending it, for RETIRED_DAYS (§6.14): {"move": <id>}, a move of
        protocol.LOCAL_KINDS, or {"waiting": <text>} while a session uses it. The provider is never told."""
        raise NotImplementedError("Moves.retire: P3")

    def adopt(self, provider: str, record: dict) -> None:
        """A login made by hand for an account whose row is frozen here (§7.4): the record is stored while the row is
        still frozen, then in one transaction owner "v2" and the link row `adopted`, held here, at
        LinkStore.next_epoch()."""
        raise NotImplementedError("Moves.adopt: P3")

    def ghost(self, live) -> bool:
        """Claude Code holds a login of an account that is frozen here. One of LinkStore.given is an old one that a
        session wrote back: it is replaced by the login of the account this Mac holds, or taken out (§6.1 rule 3).
        False, changing nothing, when the login is a new one."""
        raise NotImplementedError("Moves.ghost: P3")

    # ---- the owner's decisions on a move or a Mac ----
    def forget_plan(self, move_id: str) -> dict:
        """The plan of Forget This Move: {"plan_id", "expires", "move", "account", "label", "mac", "since"} (§8.3)."""
        raise NotImplementedError("Moves.forget_plan: P3")

    def forget(self, move_id: str) -> None:
        """Forget This Move (§6.9): the giver gives up on an answer. The move becomes `forgotten` and the account
        nobody's, at the move's epoch; then `link-out` is deleted without restoring. It asks for a sign-in here."""
        raise NotImplementedError("Moves.forget: P3")

    def remove_plan(self, mac: str) -> dict:
        """The plan of Remove This Mac: {"plan_id", "expires", "mac", "holds", "lately", "moves"} (§6.9, §8.3).
        `lately`: what that Mac had in the last LATELY_DAYS and has no more."""
        raise NotImplementedError("Moves.remove_plan: P3")

    def remove(self, mac: str) -> None:
        """Remove This Mac, M1-M4 (§6.9)."""
        raise NotImplementedError("Moves.remove: P3")

    def stop_plan(self) -> dict:
        """The plan of Stop Linking with Linked Macs left: {"plan_id", "expires", "macs", "moves"} (§6.8, §8.3)."""
        raise NotImplementedError("Moves.stop_plan: P3")

    def stop(self) -> None:
        """Stop Linking on the Main Mac, X1-X4 (§6.8). It ends with Keyring.forget(store)."""
        raise NotImplementedError("Moves.stop: P3")

    # ---- the end of a link ----
    def unlink(self, *, anyway: bool = False) -> None:
        """Unlink on a Linked Mac, U1-U6 (§6.8), one step after another from `tick`. `anyway` is Unlink Anyway: a move
        that nobody answers is forgotten instead of waited for."""
        raise NotImplementedError("Moves.unlink: P3")

    def was_removed(self) -> None:
        """A fresh note of the Main Mac says `removed` (§6.9): this Mac keeps what it holds and leaves the link."""
        raise NotImplementedError("Moves.was_removed: P3")

    def finish_leaving(self) -> None:
        """What is left to do when a start finds link_meta.status "leaving": U6 on a Linked Mac, X2-X4 on the Main
        Mac."""
        raise NotImplementedError("Moves.finish_leaving: P3")

    def end_rows(self) -> None:
        """The account rows as the end of this link leaves them: on the Main Mac each row the link froze becomes "v2"
        without a record (X3); on a Linked Mac each frozen row with a link row and no record goes (U6,
        LinkStore.remove_account). Joins the caller's transaction and needs the link's tables as they were:
        Pairing._start_link calls it just before LinkStore.forget_link(), when a new link replaces one whose keys were
        lost (§6.11). It must do no I/O but the database's."""
        raise NotImplementedError("Moves.end_rows: P3")

    # ---- the parts of a ctl ----
    def receive_key(self) -> dict:
        """This Mac's current one-time receive key {"id", "pub"} for its ctl's `otk` and the welcome's (§4.4): a new one
        once a taken move used the last, its private half the vault record `link-otk-<id>`. At most MAX_OTKS are kept,
        and one an open move names is never deleted. Also called while a code is confirmed, outside any transaction."""
        raise NotImplementedError("Moves.receive_key: P3")

    def offered(self, peer: str) -> list[dict]:
        """This Mac's moves to `peer` still `sent`, as ctl.moves items (protocol.MOVE), each sealed to `peer`'s latest
        one-time key, which its `otk` names."""
        raise NotImplementedError("Moves.offered: P3")

    def answers(self, peer: str) -> list[dict]:
        """This Mac's decisions on `peer`'s moves, as ctl.answers items (protocol.ANSWER), kept until `peer`'s moves no
        longer list them."""
        raise NotImplementedError("Moves.answers: P3")

    def holdings(self) -> list[dict]:
        """A Linked Mac: what it holds, as ctl.holdings items (protocol.HOLDING); an empty email, plan or org is
        null."""
        raise NotImplementedError("Moves.holdings: P3")

    def accounts_for(self, peer: str) -> list[dict]:
        """The Main Mac: who has each account with a link row, as ctl.accounts items (protocol.ACCOUNT_STATE). One with
        an open move is left out: a "took" may still be on its way (§6.11)."""
        raise NotImplementedError("Moves.accounts_for: P3")

    def recalls(self, peer: str) -> list[dict]:
        """The Main Mac: what it asks `peer` to give back, as ctl.recall items (protocol.RECALL, §6.7)."""
        raise NotImplementedError("Moves.recalls: P3")

    # ---- what a ctl brought ----
    # The service calls these after the transaction that accepted the note, not inside it, in the order of §4.3 step 8:
    # a take is several durable steps of its own (§6.1), and what a crash leaves undone comes again with the next ctl,
    # which lists every open move and answer.
    def on_moves(self, peer: str, moves: list[dict]) -> None:
        """The moves in a ctl from `peer`: each new id is decided once (R1-R5, or written straight as declined);
        a known id changes nothing."""
        raise NotImplementedError("Moves.on_moves: P3")

    def on_answers(self, peer: str, answers: list[dict]) -> None:
        """The answers in a ctl from `peer`: "took" closes the move (G7), "declined" restores this Mac's copy (G7')."""
        raise NotImplementedError("Moves.on_answers: P3")

    def on_holdings(self, peer: str, holdings: list[dict]) -> None:
        """The Main Mac: what Linked Mac `peer` says it holds. The highest epoch wins (§6.11)."""
        raise NotImplementedError("Moves.on_holdings: P3")

    def on_accounts(self, accounts: list[dict]) -> None:
        """A Linked Mac: who has each account, as the Main Mac says. The highest epoch wins (§6.11)."""
        raise NotImplementedError("Moves.on_accounts: P3")

    def on_recall(self, recall: list[dict]) -> None:
        """A Linked Mac: what the Main Mac asks for; an account no longer listed is no longer asked for (§6.7)."""
        raise NotImplementedError("Moves.on_recall: P3")

    def tick(self, now: float, machine) -> None:
        """Once per engine tick: idle time of borrowed accounts (§6.10), automatic returns, recalls, swaps' old accounts
        (§6.6), tries again after a "declined" (§6.2), retired sign-ins that are over. `machine` is the tick's
        ProcessSet."""
        raise NotImplementedError("Moves.tick: P3")
