"""A data folder put back, and what only the vault still knows (SPEC §6.11). Moves.restore and Moves.recover call it
at a start, before any pass and any note, so nothing here runs beside a move. What it may call of `moves`, and what it
leaves alone, is in reports/P3.md, "For the lead" 19.

A Time Machine restore brings back an old database and an old vault while the ledger item and the other Macs have moved
on (§3.4). `restore` puts such a folder right from the item before anything else runs: §6.11's steps 0 to 8, or "After
the end of a link" (§0A A30). The database's `ledger` is raised last (§0A A8): until then a crash leaves the next start
saying "restored" again and every step runs again, so each one may run twice. `put_right` is the part that Use Them Here
runs on a copied Mac (C2). `vault_only` runs at every start of a linked Mac, after the undo of open moves.
`given_away` is Engine._readopt's question during AccountDeck's own restore of its database (§0A A33 point 3).

Where the spec leaves a gap this file takes the reading that can't lose a sign-in; reports/P3-restore.md lists each."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import re
import sqlite3

from .. import diagnostics
from ..config import SafetyViolation
from ..core import RESTORED as DB_RESTORED, DeckError, is_frozen
from ..platform.facts_mac import remove_work_directory
from ..platform.keychain import KeychainError
from ..providers import codex
from . import protocol
from .moves import BROUGHT, CLAUDE, CODEX, EPOCH, IN, NEW_HOLDING, OTK, OUT, RETIRED, STASH, _account_of, _fingerprint
from .protocol import account_ref

TRANSACTION = "transaction-"
GIVES = ("lend", "return")                  # the moves whose `link-out` has the record that was in the account's row
FAILS = (DeckError, OSError, ValueError, sqlite3.Error)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")     # a vault key (core._KEY); `<key>.g1` and the like are no records


# ---- the restore (§6.11) ----

def restore(moves, standing) -> dict:
    """§6.11's restore, steps 0 to 8, and "After the end of a link" (§0A A30). `standing` is Keyring.check's answer with
    `data` "restored". Answers {"away": [labels put away], "signin": [labels that ask for a sign-in], "other": the name
    of the Mac that has what was put away when that is one Mac, else None}. Not inside a transaction: the last step
    calls the keyring. KeychainError goes to the caller, and so does any other error: then nothing raised `ledger`, and
    the next start does it all again."""
    return _Restore(moves, standing).run()


def put_right(moves, standing) -> dict:
    """Use Them Here's C2 on a copied Mac whose folder was itself an older copy (`standing.data` "restored", §6.11): the
    restore's steps 1, 2 and 5, and of step 4 the link rows and the three numbers, `ledger` last. Nothing is offered
    again, nothing is told and no move changes: nobody speaks any more. Rows with the mark of a copied Mac stay as they
    are (Keyring.check doesn't list them there), and step 1 takes no record from a `link-out` or `link-in` (F2 has put
    those into marked rows). Answers as `restore` does. Not inside a transaction; reports/P3-restore.md,
    "For the copied-Mac engineer", says what the caller holds and what a crash leaves."""
    return _Restore(moves, standing, copy=True).run()


class _Restore:
    def __init__(self, moves, standing, *, copy=False):
        self.moves, self.standing, self.item, self.copy = moves, standing, standing.ledger, copy
        self.store, self.vault, self.rows, self.engine = moves.store, moves.vault, moves.rows, moves.engine
        self.service, self.keyring = moves.service, moves.service.keyring
        self.me, self.ended, self.main = self.item.mac, self.item.main is None, self.item.main == self.item.mac
        # The stamp says the folder around the database is today's; with `db_restored` AccountDeck put the database back.
        self.stamped = self.keyring.stamped()
        self.today = isinstance(self.rows.setting(DB_RESTORED), dict) and self.stamped
        mac = self.store.meta("mac")
        self.earlier = mac is not None and mac != self.me          # a folder from an earlier link
        self.who = self._accounts()
        self.placed = set()             # refs of takes the item counts, which skip step 1 (§0A A10)
        self.waits = set()              # ... of those, the ones whose move stays `taking` for the first pass
        self.revived = set()            # refs in `standing.lost` that got their row back (§0A A10 point 9)
        self.away, self.signin, self.where = [], [], set()
        self.live = {}                  # {app: the account it is signed in to here}, read when a row first asks

    def run(self):
        if self.ended and not self.copy:
            return self._after_the_end()
        if not self.copy:
            self._finish_takes()        # before step 1 (§0A A10)
            self._keep_offers()         # before step 1 (§0A A11, A14, A15)
        self._tell(say=not self.copy)   # 7, before anything goes: a crash repeats it rather than drop it
        self._put_rows_right()          # 1
        self._clean()                   # 2
        if self.copy:
            self._numbers()             # 4, its link rows and the three numbers; 5 writes nothing
            return self._told()
        self._close_moves()             # 3
        self._last()                    # 4; 5 writes nothing, and 6 is mirror()'s
        self._barrier()                 # 8
        return self._told()

    # ---- what the folder knows of an account ----
    def _accounts(self):
        """{ref: (app, identity)} of each Claude Code and Codex account the folder has a trace of: a row, a link row, a
        move, a `link-out` or a `link-in`, or a record of the account in the vault that no row has (a database put back
        from before the account came, beside today's vault). The item names accounts by their ref alone (§3.4)."""
        from ..engine import _record_account   # here, not at the top: the engine imports the link
        found = {}

        def add(provider, identity):
            if provider in protocol.LINK_PROVIDERS and isinstance(identity, str) and identity:
                found.setdefault(account_ref(provider, identity), (provider, identity))
        for row in self.rows.accounts():
            add(row["provider"], row["identity"])
        for one in (*self.store.accounts(), *self.store.moves()):
            add(one["provider"], one["identity"])
        for prefix in (OUT, IN):
            for name in _names(self.moves, prefix):
                record = self.moves._record(prefix + name)
                if isinstance(record, dict):
                    add(record.get("provider"), record.get("identity"))
        for key in sorted(self.vault.account_keys() - {row["id"] for row in self.rows.accounts()}):
            record = self.moves._record(key)
            account = _record_account(record) if isinstance(record, dict) else None
            if account is not None:
                add(*account[:2])
        return found

    def _ref(self, row):
        return account_ref(row["provider"], row["identity"])

    def _row(self, ref):
        who = self.who.get(ref)
        return self.rows.find(*who) if who else None

    # ---- before step 1 ----
    def _finish_takes(self):
        """§0A A10: a `taking` move that `held` names, whose `link-in` has the proof done, goes through R5 up to its
        transaction without raising `ledger` (Moves.place_restored). The folder was copied between R4b and R5: its account
        reads "old" or "lost", and step 1 would delete its only copy. A row that already has that holding's record
        ("here") is not such a take: R5 wrote it, and step 4 closes the move. When `place_restored` can't place it now
        (or a Moves without it, as in a test), the first pass's R5 does: the row is frozen meanwhile, as R5 fills only
        a frozen one, and the move stays `taking`."""
        for move in self.store.moves(open_only=True):
            if (move["side"], move["state"]) != ("receiver", "taking"):
                continue
            provider, identity = move["provider"], move["identity"]
            ref = account_ref(provider, identity)
            mark = self.item.held.get(ref)
            if mark is None or mark.move != move["id"] or not _proved(provider, self.moves._record(IN + move["id"])):
                continue
            row = self.rows.find(provider, identity)
            if row is not None and self.standing.rows.get(row["id"]) == "here" and self.vault.path(row["id"]).exists():
                continue
            self.placed.add(ref)
            place = getattr(self.moves, "place_restored", None)
            if place is not None:
                try:
                    place(move["id"])
                except KeychainError:
                    raise
                except FAILS as exc:
                    diagnostics.log("link.restore_take_waits", lvl="warning", error_type=type(exc).__name__)
            if self.store.move(move["id"])["state"] == "taking":
                self.waits.add(ref)
                row = self.rows.find(provider, identity)
                if row is not None and not is_frozen(row):
                    self.rows.update(row["id"], owner="moved")
            diagnostics.log("link.restore_take", move=protocol.short_ref("mv", move["id"]), waits=ref in self.waits)

    def _keep_offers(self):
        """§0A A11, A14, A15: an `out` entry whose move had no answer yet has the first 16 hex of what was sent. When the
        folder has no `link-out` of that move and the account's own record is that very sign-in, the `link-out` is
        written from it before step 1 deletes it, with `rebuilt`, and step 3 offers the move again. Any other record is
        never offered: the copy can be much older than the move."""
        for ref, mark in self.item.out.items():
            if not (mark.fingerprint and mark.move and mark.to) or self.vault.path(OUT + mark.move).exists():
                continue
            row = self._row(ref)
            record = self.moves._record(row["id"]) if row is not None else None
            fp = _fingerprint(row["provider"], record) if record is not None else None
            if not fp or fp[:16] != mark.fingerprint:
                continue
            provider, identity, key = row["provider"], row["identity"], row["id"]
            known, link = self.store.move(mark.move), self.store.account(provider, identity)
            out = {"v": 1, "move": mark.move, "record": record, "rebuilt": True,
                   "kind": known["kind"] if known else "lend" if self.main else "return",
                   "provider": provider, "identity": identity,
                   "main_id": known["main_id"] if known else key if self.main else (link or {}).get("main_id"),
                   "receiver": mark.to, "epoch": mark.epoch, "fingerprint": fp,
                   "spent": _older(self.vault, provider, key, fp), "swap_for": None}
            if provider == CODEX:
                out["link_epoch"] = self.moves.epoch_of(row)
            self.vault.put(OUT + mark.move, out, generation=False)
            diagnostics.log("link.restore_rebuilt", move=protocol.short_ref("mv", mark.move))

    def _tell(self, *, say=True):
        """Step 7, said before step 1 changes anything: each row that is `away` and still had a usable sign-in. A crash
        before the last write says it again at the next start rather than never; one after step 1 began says only what
        is left. An event, and the alert (the notice is the service's, from what this answers); in C2 only the answer."""
        for key, verdict in self.standing.rows.items():
            row = self.rows.account(key)
            if verdict != "away" or row is None or is_frozen(row) or self._ref(row) in self.placed or (
                    not self.vault.path(key).exists()):
                continue
            self.away.append(row["label"])
            self.where.add(getattr(self.item.out.get(self._ref(row)), "to", None))
        if self.away and say:
            told = self._told()
            self.engine.store.event("link", _event(told["away"], told["other"]))
            self.moves._alert("restored", mac=self.service.name(), labels=told["away"], other=told["other"])

    # ---- step 1: each row as the item says ----
    def _put_rows_right(self):
        for key, verdict in self.standing.rows.items():
            row = self.rows.account(key)
            if row is None or self._ref(row) in self.placed:
                continue
            if verdict == "away" or verdict == "signin" and not self.ended:
                self._out_of_use(row)
                if verdict == "signin" and self.main:   # on a Linked Mac step 4 makes it `retired`: it doesn't ask
                    self.signin.append(row["label"])
            elif verdict in ("here", "old", "signin"):
                if verdict != "here":           # the sign-in isn't this holding's, or nobody's (after a link's end, X3)
                    _drop(self.vault, row)
                record = self._source(row) if verdict == "here" and not self.copy and not (
                    self.vault.path(key).exists()) else None
                if record is None and self.ended and not self.copy and verdict != "signin" and not (
                        self.vault.path(key).exists()):
                    record = self._named_put_away(row)
                if record is not None:
                    self._fill(row, record, self.item.held[self._ref(row)].epoch)
                else:
                    self._usable(row)
                    if not self.vault.path(key).exists() and row["identity"] != self._live(row["provider"]):
                        self.signin.append(row["label"])
                if verdict == "here" and not self.copy:
                    self._waits_again(key)
        if not self.copy:               # also after the end of a link (§0A A33 point 2)
            for ref in self.standing.lost:
                self._lost(ref)

    def _live(self, provider):
        """The account Claude Code or Codex is signed in to here, read as Engine.sense_active reads it, which runs only
        after the restore. Its row doesn't ask: mirror() or Engine._repair_codex saves that login again at once (§0A A31
        point 2). None when it can't be read, and where this AccountDeck doesn't keep the login."""
        if provider not in self.live:
            self.live[provider] = None
            if self.engine.owns_login:
                try:
                    if provider == CLAUDE:
                        self.live[provider] = self.engine.cli.adapter.active_identity()
                    else:
                        found = self.engine.providers[CODEX].active_identity()
                        self.live[provider] = found.identity if found.status == "ok" else None
                except (*FAILS, KeychainError):
                    pass                # unknown: its row is named as one that asks, which is the safe side
        return self.live[provider]

    def _out_of_use(self, row):
        """"away": another Mac has the sign-in; "signin": nobody is known to. Frozen first, then the record, its stash and
        the epoch beside it go, so that no moment has a usable row without its own sign-in. A row with the mark of a
        copied Mac has its sign-in put away before that (§0A A46)."""
        key, flags = row["id"], dict(row["flags"] or {})
        mark = flags.pop("copied", None) if not self.copy else None
        if mark is not None:
            self._put_copied_away(row, mark)
        if not is_frozen(row) or mark is not None:
            self.rows.update(key, owner="moved", flags=flags)
        _drop(self.vault, row)

    def _put_copied_away(self, row, mark):
        """§0A A46: the sign-in in a row with the mark, which may be the only one that works (N41), as J1 puts it away
        (copied.copy_away): a `link-retired` with the mark, under J1's name for this copy and row, so that a second try
        after a crash writes the same one, and the one J1 wrote, and J2's move, have that name too. The folder is from
        before the join, as J2 takes `link_meta.copied` away: J1's put-away went with it. A folder from after J2 still
        has J1's, and nothing here can make its name."""
        from . import copied                    # here, not at the top: copied.py reads moves' names
        state, provider, key = copied._state(self.moves), row["provider"], row["id"]
        record = self.moves._record(key)
        if state is None or _fingerprint(provider, record) is None:
            return
        self.moves._put_away(copied._away_id(state, key), provider, row["identity"], record, copied=mark)

    def _source(self, row):
        """The record a "here" account without one gets back (§6.11 step 1, §0A A10 point 9): only this holding's
        sign-in, of three kinds (§0A A31 point 5). The `link-out` of the move that `held` names (the Main Mac's own Add,
        §0A A24 point 3); a give's whose own epoch is above the item's and whose sign-in carries the item's epoch
        (Claude Code's in the record, Codex's beside it; one without goes by the folder's link row, as in
        Keyring.check): the give was made from this holding and was declined, or never sent; and a give's whose own
        epoch is the item's: an offer that a restore made again was declined, and the account is held at the move's
        epoch since (step 3). Of several such, the newest. Any other `link-out` stays out, whichever is newest: one left
        over from a give that was taken holds a sign-in that the Mac which took it has renewed, also the first give of
        an account, whose sign-in has no epoch of its own. None for an account the item doesn't hold: then what the
        vault has is all there is."""
        provider, identity = row["provider"], row["identity"]
        mark = self.item.held.get(self._ref(row))
        if mark is None:
            return None
        link, found = self.store.account(provider, identity), []
        for name in _names(self.moves, OUT):
            out = self.moves._record(OUT + name)
            if not _about(out, provider, identity) or _account_of(provider, out["record"]) != identity:
                continue
            epoch = _int(out.get("epoch"))
            if mark.move is not None and out.get("move") == mark.move or out.get("kind") in GIVES and (
                    epoch > mark.epoch and _epoch_in(out, link) == mark.epoch or epoch == mark.epoch):
                found.append((epoch, out["record"]))
        return max(found, key=lambda one: one[0])[1] if found else None

    def _named_put_away(self, row):
        """After the end of a link (§0A A40 point 8): the put-away sign-in that the item's `held` names by its move. U4
        brought it into this account's row at the item's epoch, and no move of the account came after that, as each one
        raises the epoch: it is the sign-in this Mac held when the link ended. None when the folder doesn't have it, or
        for one that U4 never brings back: with the mark of a copied Mac, with `sent_to` (a delivery that was forgotten
        carried it, and the Main Mac may have it), or a Codex one of another account. All the others go, as a put-away
        one from the folder may be one that went to the Main Mac since."""
        provider, identity = row["provider"], row["identity"]
        mark = self.item.held.get(self._ref(row))
        one = self.moves._record(RETIRED + mark.move) if mark is not None and mark.move else None
        if not _about(one, provider, identity) or one.get("copied") or one.get("sent_to") or (
                provider == CODEX and codex.identity_key(one["record"]) != identity):
            return None
        return one["record"]

    def _fill(self, row, record, epoch):
        """The record into a row that has none, as R5 and Sign In Again put one there (Moves._fill): while the row is
        frozen, under R5's locks; then one write makes it `v2`."""
        key, provider = row["id"], row["provider"]
        if not is_frozen(row):
            self.rows.update(key, owner="moved")
        with _locks(self.engine, provider, key):
            fields, digest, saved = self.moves._fill(key, provider, record, epoch=epoch)
            flags = dict(fields.pop("flags"))
            flags.pop("copied", None)
            self.rows.update(key, owner="v2", flags=flags, **fields)
        if digest is not None:
            self.rows.record_generation(key, digest, source="link", health=saved.get("health"))
        diagnostics.log("link.restore_kept", acct=diagnostics.account_ref(key))

    def _usable(self, row):
        """Owner `v2`, without the mark of a copied Mac but in C2; the row then says what its record says, or asks for a
        sign-in when there is none (Engine._follow_record, as after AccountDeck's own restore). An e-mail that is empty
        is taken from the record when it names one, as Engine._readopt takes it: a row that R5 had only begun when the
        folder was copied has none yet, and _follow_record doesn't write one."""
        key, flags = row["id"], dict(row["flags"] or {})
        if not self.copy:
            flags.pop("copied", None)
        changed = row["owner"] != "v2" or flags != (row["flags"] or {})
        if changed:
            self.rows.update(key, owner="v2", flags=flags)
        if changed or not self.vault.path(key).exists():
            self.engine._follow_record(self.rows.account(key))
        if not row["email"]:
            from ..engine import _record_account   # here, not at the top: the engine imports the link
            record = self.moves._record(key)
            account = _record_account(record) if isinstance(record, dict) else None
            if account is not None and account[:2] == (row["provider"], row["identity"]) and account[3]:
                self.rows.update(key, email=account[3])

    def _lost(self, ref):
        """§0A A10 point 9 and A33, for an account that the item holds here and that has no row: when this holding's
        sign-in is here, the row comes back with it and the account is here. In the `link-out` of the move the item
        names (the Main Mac's own Add, made before the copy and decided after it): a row as R5 makes one, with that
        sign-in. In a record in the vault that no row has and whose sign-in carries the item's epoch (a database put
        back alone, from before the take or from between R4b and R5): that record's row (`_adopt`). Any other stays
        lost (step 5): a record with another epoch, or with none of its own, stays as it is. After the end of a link
        only the second (§0A A33 point 2): no `link-out` gives a sign-in then (§0A A30), and no link row is written."""
        mark, who = self.item.held.get(ref), self.who.get(ref)
        if mark is None or who is None or ref in self.placed or self._row(ref) is not None:
            return
        provider, identity = who
        out = self.moves._record(OUT + mark.move) if mark.move and not self.ended else None
        if _about(out, provider, identity) and _account_of(provider, out["record"]) == identity:
            key = _new_row(self.moves, provider, identity, out["record"], owner="moved")
            if key is not None:
                self._fill(self.rows.account(key), out["record"], mark.epoch)
                self.revived.add(ref)
                return
        key = self._this_holdings(provider, identity, mark.epoch)
        if key is not None:
            self._adopt(key, mark)
            self.revived.add(ref)

    def _this_holdings(self, provider, identity, epoch):
        """§0A A33: the key of a record in the vault that no row has, of this account, whose sign-in carries `epoch`
        (Claude Code's in the record, Codex's beside it, as Moves.epoch_of reads them), or None. Only this Mac writes
        an epoch beside a sign-in, and only one of its own holdings (reports/P3-restore.md, "A33"). None when the item
        has no epoch of a link for the account: a sign-in no link took carries none."""
        from ..engine import _record_account   # here, not at the top: the engine imports the link
        if not epoch:
            return None
        for key in sorted(self.vault.account_keys() - {row["id"] for row in self.rows.accounts()}):
            record = self.moves._record(key)
            account = _record_account(record) if isinstance(record, dict) else None
            if account is not None and account[:2] == (provider, identity) and _int(
                    self.moves.epoch_of({"id": key, "provider": provider})) == epoch:
                return key
        return None

    def _adopt(self, key, mark):
        """The row of the record `key`, with that key, as Engine._readopt makes one: the record, with the epoch beside
        it, stays where it is. It is `v2` and says what its record says, as R5 leaves a row; in a link step 4 writes its
        link row. An account the item says waits for the owner waits again (`flags.brought`, §3.1): a restore accepts
        nothing for the owner. Store.adopt_account commits on its own: after a crash right after it, the next start's
        step 1 finds the row `here` and writes the mark (`_waits_again`)."""
        from ..engine import _record_account   # here, not at the top: the engine imports the link
        self.rows.adopt_account(key, *_record_account(self.moves._record(key)))
        if mark.waits:
            self.rows.update(key, flags={**(self.rows.account(key)["flags"] or {}), BROUGHT: self._brought(mark)})
        self.engine._follow_record(self.rows.account(key))
        diagnostics.log("link.restore_kept", acct=diagnostics.account_ref(key), adopted=True)

    def _waits_again(self, key):
        """§0A A33 point 4: a row that is `here` waits for the owner again when the item says that its account waits and
        the row has no mark that waits: a crash right after `_adopt`'s row left it without one. A restore accepts
        nothing for the owner (§3.1). Not in C2, which leaves rows as they are."""
        row = self.rows.account(key)
        mark = self.item.held.get(self._ref(row)) if row is not None else None
        brought = (row["flags"] or {}).get(BROUGHT) if row is not None else None
        if mark is not None and mark.waits and not (isinstance(brought, dict) and not brought.get("accepted")):
            self.rows.update(key, flags={**(row["flags"] or {}), BROUGHT: self._brought(mark)})
            diagnostics.log("link.restore_waits", acct=diagnostics.account_ref(key))

    def _brought(self, mark):
        """`flags.brought` again, waiting (§3.1): by the Mac that `held` names, else, as after the end of a link, by
        another Mac that nothing here names any more (as LinkService._brought_again writes it, §0A A21)."""
        peer = self.item.peers.get(mark.origin) if mark.origin else None
        name = (peer.name if peer else self.moves._name(mark.origin)) if mark.origin else None
        return {"mac": mark.origin, "name": name, "at": self.engine.clock(), "accepted": None}

    # ---- step 2: what Recover, a window or a put-away copy could bring back ----
    def _clean(self):
        """Every transaction record with a login of an account in `out`, or of an "old" one, goes, so that Recover can't
        bring it back. Not with `db_restored` (the window and the vault are today's): a sign-in window that came with the
        folder ends unsaved (N56, §0A A15), and in a link each Codex `link-retired` gets the mark of a copied Mac (N57,
        §0A A16)."""
        old = {self._ref(row) for row in (self.rows.account(key) for key, verdict in self.standing.rows.items()
                                          if verdict == "old") if row}
        gone = set(self.item.out) | old
        for name in _names(self.moves, TRANSACTION):
            doc = self.moves._record(TRANSACTION + name)
            if isinstance(doc, dict) and any(account_ref(*who) in gone for who in _logins_of(doc)):
                self.vault.remove(TRANSACTION + name)
        if self.today:
            return
        _close_windows(self.moves)
        if not self.ended:
            for name in _names(self.moves, RETIRED):
                kept = self.moves._record(RETIRED + name)
                if isinstance(kept, dict) and kept.get("provider") == CODEX and not kept.get("copied"):
                    self.vault.put(RETIRED + name, {**kept, "copied": True}, generation=False)

    # ---- step 3: the open moves ----
    def _close_moves(self):
        """Open moves the item doesn't know end, but deliveries, which go on; in a folder from an earlier link all of
        them, and then its tables go. Then each `out` entry with a move: offered again from its `link-out`, or closed
        `took` without one (§0A A12)."""
        for move in self.store.moves(open_only=True):
            if self.earlier or not self.item.knows(move["id"]):
                self._unknown(move)
        if self.earlier:
            self.store.forget_link()            # before anything below is written
        for ref, mark in self.item.out.items():
            if mark.move is not None and mark.epoch:
                self._out(ref, mark)

    def _unknown(self, move):
        name, side, state = move["id"], move["side"], move["state"]
        if not self.earlier:
            if (side, move["kind"]) == ("giver", "deliver"):
                if move["giver"] == move["receiver"]:
                    if self.stamped:
                        return                  # decided anew, as what only the vault still knows (§0A A23 point 1)
                elif state == "sent" or self.vault.path(OUT + name).exists():
                    self._delivery(move)
                    return
            if side == "receiver" and self._newer_take(move):
                return
        self.vault.remove(OUT + name)
        self.vault.remove(IN + name)
        for key in _transactions_of(self.moves, name):
            self.vault.remove(key)              # rolled back now, it would put an old login back into the app
        new = {"freezing": "aborted", "sent": "returned" if self._came_back(move) else "forgotten",
               "taking": "declined"}[state]
        self.store.set_move(name, new, reason="forgotten" if new == "declined" else None)
        diagnostics.log("link.restore_closed", kind=move["kind"], move=protocol.short_ref("mv", name), state=new)

    def _came_back(self, move):
        """A sent give whose sign-in is in this Mac's usable row now: step 1 took it back from the `link-out` (§0A A10
        point 9), or the row had it. It ends `returned`, as a decline ends it. `forgotten` would say that it was given
        away (Store.ghost_of, `given`), while this Mac uses it."""
        row = self.rows.find(move["provider"], move["identity"])
        if move["kind"] not in GIVES or row is None or is_frozen(row) or not move["fingerprint"]:
            return False
        return _fingerprint(row["provider"], self.moves._record(row["id"])) == move["fingerprint"]

    def _newer_take(self, move):
        """A Claude Code take whose `link-in` was renewed, at an epoch above all the item has of its account: R1 to R5
        don't raise `ledger`, so it may be younger than the item. Declined, its giver would put back the sign-in the
        renewal used up, and the `link-in` has the only one that works. It stays for R5, as at any start. (A Codex one
        isn't renewed here, so the giver's copy works: it is declined as step 3 says.)"""
        provider = move["provider"]
        incoming = self.moves._record(IN + move["id"])
        if provider != CLAUDE or not isinstance(incoming, dict) or incoming.get("proof") != "renewed":
            return False
        ref = account_ref(provider, move["identity"])
        mark = self.item.held.get(ref) or self.item.out.get(ref)
        return mark is None or mark.epoch < move["epoch"]

    def _delivery(self, move):
        """A delivery the item doesn't know goes on, one in `freezing` with its `link-out` and one that is `sent`: it may
        be the only copy of a new sign-in. From now on it is only ever sent and never saved here, so its `link-out` gets
        `rebuilt` (§0A A16), but with `db_restored`."""
        out = self.moves._record(OUT + move["id"])
        if isinstance(out, dict) and not self.today and not out.get("rebuilt"):
            self.vault.put(OUT + move["id"], {**out, "rebuilt": True}, generation=False)

    def _out(self, ref, mark):
        """An `out` entry with a move. A Mac named and the `link-out` there: the move is `sent` again, rebuilt from that
        record if the database lost it, and a give's account that has no row gets one, owner `moved`, as R5 makes it.
        If that Mac decided the move long ago, it gives the same answer again. A Mac named and no `link-out`: it took
        the sign-in, as only "took" deletes it there, so the move closes `took`. Nobody named: the record goes, and so
        does the move."""
        name = mark.move
        out, move = self.moves._record(OUT + name), self.store.move(name)
        if mark.to is None:
            self.vault.remove(OUT + name)
            if move is not None and move["side"] == "giver" and move["state"] in ("freezing", "sent"):
                self.store.set_move(name, "aborted" if move["state"] == "freezing" else "forgotten")
            return
        if isinstance(out, dict) and isinstance(out.get("record"), dict):
            provider, identity = out.get("provider"), out.get("identity")
            if (provider, identity) != self.who.get(ref):
                return
            if out.get("kind") == "deliver" and not self.today and not out.get("rebuilt"):
                out = {**out, "rebuilt": True}
                self.vault.put(OUT + name, out, generation=False)
            if out.get("kind") in GIVES and self.rows.find(provider, identity) is None:
                _new_row(self.moves, provider, identity, out["record"], owner="moved")
            try:
                if move is None:
                    self.store.add_move(name, kind=out["kind"], provider=provider, identity=identity, giver=self.me,
                                        receiver=mark.to, epoch=_int(out.get("epoch")) or mark.epoch, side="giver",
                                        state="freezing", main_id=out.get("main_id"),
                                        fingerprint=out.get("fingerprint"), spent=out.get("spent"),
                                        swap_for=out.get("swap_for"))
                    move = self.store.move(name)
                if (move["side"], move["state"]) == ("giver", "freezing"):
                    self.store.set_move(name, "sent")
            except ValueError as exc:           # another move of the account is open: the `link-out` stays
                diagnostics.log("link.restore_offer_waits", lvl="warning", error=str(exc))
            return
        if move is not None and move["side"] == "giver" and move["state"] in ("freezing", "sent"):
            if move["state"] == "freezing":
                self.store.set_move(name, "sent")
            self.store.set_move(name, "took")

    # ---- step 4: one last transaction ----
    def _last(self):
        """`link_meta`, `link_peers` and `link_accounts` from the two items where they are missing or older; peers in
        `standing.removed` removed; each move that `held` names back as closed `took` (code review F4); the three numbers
        as the item has them, `ledger` last, and `link_meta.copied` gone."""
        store, item, meta = self.store, self.item, self.store.all_meta()
        doc = self.standing.doc if self.standing.keys == "ok" else None
        fields = {key: value for key, value in (("mac", self.me), ("main", item.main),
                                                 ("role", "main" if self.main else "linked")) if meta.get(key) is None}
        if doc is not None:
            fields.update({key: value for key, value in (("group", doc.group), ("carrier", doc.carrier))
                           if meta.get(key) is None and value is not None})
        if meta.get("status") is None or self.earlier:
            fields["status"] = "active"
        with store.transaction():
            if fields:
                store.set_meta(**fields)
            for mac, mark in item.peers.items():
                if store.peer(mac) is None:     # its versions come with its next ctl, this build's until then
                    store.add_peer(mac, name=mark.name, role="main" if mac == item.main else "linked",
                                   x25519=mark.x25519, ed25519=mark.ed25519, pv_min=protocol.PV_MIN,
                                   pv_max=protocol.PV_MAX)
                    if mark.token_sha256:
                        store.note_peer(mac, token_sha256=mark.token_sha256)
            for mac in self.standing.removed:
                store.remove_peer(mac)
            self._link_rows()
            self._took()
            self._numbers()

    def _link_rows(self):
        """A link row for each account the item names, where the folder's is missing or at a lower epoch, or at the
        epoch of a `held` mark while it names another holder: a decline gives the sign-in back to this Mac at the move's
        epoch (Moves._close), so a copy from before its commit names the receiver at that epoch (second code review
        R2-1). Not so for `unmerged`, whose link row names the holder the Main Mac knows, at that holder's epoch. Not
        for one in `standing.lost`: without a link row the item goes on naming it (§3.4, step 5). Not for a take left
        to R5, whose row R5 writes, as in any take. Not for what no link ever took (epoch 0): that stays as the folder
        has it.

        An `out` entry that names no Mac says only that nobody has the account here; the item keeps no status. On the
        Main Mac it is `signin`: its own item says nobody has it, and T7 brings a put-away copy back from that. On a
        Linked Mac it is `retired`, nobody's here, as T4 and the merge's rule 1 leave it: whether anybody has it is the
        Main Mac's deck's to say (T6 reads that), and `signin` would ask the owner here to sign in to an account that
        another Mac may use (reports/P3-restore.md, "Questions")."""
        store, skip = self.store, (set(self.standing.lost) - self.revived) | self.waits
        marks = [(ref, mark, self.me, mark.status if mark.status in protocol.ACCOUNT_STATUSES else "held")
                 for ref, mark in self.item.held.items()]
        nobody = "signin" if self.main else "retired"
        marks += [(ref, mark, mark.to, ("lent" if self.main else "held") if mark.to else nobody)
                  for ref, mark in self.item.out.items()]
        for ref, mark, holder, status in marks:
            who = self.who.get(ref)
            if who is None or ref in skip or not mark.epoch:
                continue
            known = store.account(*who)
            if known is not None and (known["epoch"] > mark.epoch or known["epoch"] == mark.epoch and not (
                    holder == self.me and status != "unmerged" and known["holder"] != self.me)):
                continue
            row = self.rows.find(*who)
            main_id = (known or {}).get("main_id") or (row["id"] if self.main and row is not None else None)
            store.set_account(*who, holder=holder, epoch=mark.epoch, status=status, main_id=main_id, **NEW_HOLDING)

    def _took(self):
        """Each move that `held` names comes back as closed `took`: id, epoch, giver; added as `taking`, then closed.
        Without it a repeated offer of that move would be declined as stale, the giver would put its copy back, and two
        Macs would have one (code review F4). The Main Mac's own Add, whose giver is itself, closes `aborted` as it does
        once decided (§0A A24 point 3); so does a take whose giver the item no longer names (removed since). A take left
        to R5 stays open."""
        store = self.store
        for ref, mark in self.item.held.items():
            who = self.who.get(ref)
            if mark.move is None or who is None or ref in self.waits:
                continue
            move = store.move(mark.move)
            try:
                if move is None and mark.origin is not None:
                    link = store.account(*who) or {}
                    store.add_move(mark.move, kind="return" if self.main else "lend", provider=who[0],
                                   identity=who[1], giver=mark.origin, receiver=self.me, epoch=mark.epoch,
                                   side="receiver", state="taking", main_id=link.get("main_id"))
                    store.set_move(mark.move, "took")
                elif move is None and self.main:
                    store.add_move(mark.move, kind="deliver", provider=who[0], identity=who[1], giver=self.me,
                                   receiver=self.me, epoch=mark.epoch, side="giver", state="freezing")
                    store.set_move(mark.move, "aborted")
                elif move is not None and (move["side"], move["state"]) == ("receiver", "taking"):
                    store.set_move(mark.move, "took")
                elif move is not None and (move["kind"], move["state"], move["giver"]) == (
                        "deliver", "freezing", move["receiver"]):
                    store.note_move(mark.move, epoch=mark.epoch)
                    store.set_move(mark.move, "aborted")
            except ValueError as exc:           # another move of the account is open: a take left to R5
                diagnostics.log("link.restore_took_waits", lvl="warning", error=str(exc))

    def _numbers(self):
        """`epoch_floor` and `seq_block` from the item, `link_meta.copied` gone, and `ledger` last: from here on the
        folder is no older than the item. In C2 also the link rows, and `copied` stays, as C3 decides it."""
        store = self.store
        with store.transaction():
            if self.copy:
                self._link_rows()
            store.raise_epoch_floor(self.item.epoch_floor)
            store.raise_seq_block(self.item.seq_block)
            if not self.copy:
                store.set_meta(copied=None)
            store.set_meta(ledger=self.item.ledger)

    # ---- step 8 ----
    def _barrier(self):
        """Last, the barrier with the database's `ledger` (§6.1; §0A A27 points 2 and 3): through the service, which
        records the item first while it isn't settled. Cut short before it, the stamp stays behind: too careful, never
        wrong."""
        try:
            if self.keyring.settled(self.store):
                self.service.barrier()
            else:
                self.service.raise_ledger()
        except OSError as exc:
            diagnostics.log_exception("link.barrier_failed", exc)

    def _told(self):
        other = None
        if len(self.where) == 1 and None not in self.where:
            mac = next(iter(self.where))
            peer = self.item.peers.get(mac)
            other = peer.name if peer is not None else (self.store.peer(mac) or {}).get("name")
        return {"away": list(self.away), "signin": list(self.signin), "other": other}

    # ---- after the end of a link (§6.11, §0A A30) ----
    def _after_the_end(self):
        """The same steps, with the spec's differences: `signin` is `v2` without a record; every open move of the copy
        ends, and its `link-out`, `link-in`, `link-retired` and `link-otk` records go once step 1 has taken from a
        `link-out` what an account that is "here" was missing (one without a row gets nothing: another Mac may have
        kept it, §6.13). The last write is Keyring.forget: forget_link() with the item's `ledger` and `epoch_floor`,
        then Keyring.delete(), then the barrier with the number both hold (§0A A27, A30). This Mac is standalone then."""
        self._tell()
        self._put_rows_right()
        self._clean()
        for prefix in (OUT, IN, RETIRED, OTK):
            for name in _names(self.moves, prefix, any_name=True):
                self.vault.remove(prefix + name)
        self.keyring.forget(self.store)
        return self._told()


@contextmanager
def _locks(engine, provider, key):
    """The locks R5 holds while it fills a row (Moves._account and Moves._record_lock): the scheduler's lock of the
    account, then Claude Code's mutex and key lock. All three are reentrant."""
    lock = engine.scheduler.account_lock(key)
    if not lock.acquire(timeout=engine.timings.lock_wait):
        raise DeckError("AccountDeck is still reading this account.", "busy")
    try:
        if provider == CLAUDE:
            with engine.cli.mutex, engine.cli.key_lock(key):
                yield
        else:
            yield
    finally:
        lock.release()


# ---- AccountDeck's own restore of its database (§0A A33 point 3) ----

def given_away(link, key, account, record) -> bool:
    """For Engine._readopt: True when AccountDeck's own restore of its database gives the record `key` no row.
    `account` is engine._record_account's answer for its `record`. The ledger item, in a link or after one, has the
    account in `out`: another Mac has it, or it was put away, and a record of it that no row has is left over from
    before. It stays where it is, neither deleted nor put away (reports/P3-restore.md, "What no test can catch"). Not
    the very sign-in that a move is bringing here (Moves.arriving): its row comes back frozen, and the take fills it.
    False where the item holds the account here or doesn't name it, and where there is no item (also in safe mode
    without a keychain of a test): then 2.3's readopt. LinkService._believes_restore has read the item already; a
    keychain that can't be read now raises KeychainError, as the vault's does in `_readopt`, and the readopt waits."""
    keyring = getattr(link, "keyring", None)
    if keyring is None:
        return False
    try:
        item = keyring.load_ledger()
    except SafetyViolation:
        return False
    out = getattr(item, "out", None) or {}      # none without an item; a test's stand-in item may have `held` alone
    if account_ref(account[0], account[1]) not in out or link.moves.arriving(account[0], record):
        return False
    diagnostics.log("link.restore_left", lvl="warning", acct=diagnostics.account_ref(key))
    return True


# ---- what only the vault still knows (§6.11) ----

def vault_only(moves) -> None:
    """"What only the vault still knows" (§6.11; §0A A23 point 1, A24 point 3, A26 point 1, A29 point 4), at every start
    of a linked Mac, after the undo of open moves: each `link-out` and `link-retired` whose move neither the database
    nor the ledger item knows. AccountDeck may have put back its database and not the vault, and a move in `freezing`
    doesn't raise `ledger`, so no restore runs then. A record that can't be decided now is left for the next start;
    KeychainError goes to the caller."""
    store, keyring = moves.store, moves.service.keyring
    if store.role() == "standalone" or keyring.copied(store):
        return
    item = keyring.load_ledger()
    if item is not None:
        _VaultOnly(moves, item, keyring.stamped()).run()


class _VaultOnly:
    def __init__(self, moves, item, stamped):
        self.moves, self.item, self.stamped = moves, item, stamped
        self.store, self.vault, self.rows, self.engine = moves.store, moves.vault, moves.rows, moves.engine

    def run(self):
        for prefix, decide in ((OUT, self._out), (RETIRED, self._retired)):
            for name in _names(self.moves, prefix):
                if self.store.move(name) is not None or self.item.knows(name):
                    continue
                try:
                    decide(name, self.moves._record(prefix + name))
                except KeychainError:
                    raise
                except FAILS as exc:
                    diagnostics.log("link.vault_only_waits", lvl="warning", kind=prefix.rstrip("-"),
                                    error_type=type(exc).__name__)
        # A `link-in` without a move stays for its offer (R4); a fresh ctl of its giver that doesn't list it ends it.

    def _out(self, name, out):
        if not isinstance(out, dict) or not isinstance(out.get("record"), dict) or (
                out.get("provider") not in protocol.LINK_PROVIDERS) or not isinstance(out.get("identity"), str):
            return
        if out.get("kind") == "deliver":
            self._delivery(name, out)
        elif out.get("kind") in GIVES:
            self._give(name, out)

    def _delivery(self, name, out):
        """A delivery becomes a move in `freezing` again. One to the Main Mac gets `rebuilt`: only ever sent, never saved
        here (§6.5, §0A A16); if the Main Mac had taken it, it answers so again. The Main Mac's own Add never gets
        `rebuilt` and is decided by the stamp (§0A A23 point 1): today's vault, and it is written again as it was and
        decided anew, saving with `older()` (§0A A24 point 3); otherwise it ends unsaved, as in a restore's step 3."""
        me, role = self.store.meta("mac"), self.store.role()
        if role == "main" and not self.stamped:
            self.vault.remove(OUT + name)
            diagnostics.log("link.vault_only_add_ended", move=protocol.short_ref("mv", name))
            return
        receiver = me if role == "main" else self.store.meta("main")
        if role != "main" and (not out.get("rebuilt") or out.get("receiver") != receiver):
            self.vault.put(OUT + name, {**out, "rebuilt": True, "receiver": receiver}, generation=False)
        self.store.add_move(name, kind="deliver", provider=out["provider"], identity=out["identity"], giver=me,
                            receiver=receiver, epoch=_int(out.get("epoch")), side="giver", state="freezing",
                            main_id=out.get("main_id"), fingerprint=out.get("fingerprint"), spent=out.get("spent"))
        diagnostics.log("link.vault_only_delivery", move=protocol.short_ref("mv", name))

    def _give(self, name, out):
        """A lend's or give back's (N55, §0A A15). The item has the account in `out`: the sign-in was given away, or its
        move forgotten, and only the record was left behind, so it goes. Otherwise it was never sent: the record goes
        back into its row if that is usable and has none, and an account without a row gets one, `v2`, as `_readopt`
        would make it; then the `link-out` goes. Nothing is put away (§0A A29 point 4): where the row is usable and has
        a record, or the item has the account in `out`, the sign-in has its place, and a copy put away beside it is what
        N77 shows to be dangerous. A frozen row has a move of its account open, or its undo waits: the next start
        decides."""
        provider, identity = out["provider"], out["identity"]
        if account_ref(provider, identity) in self.item.out:
            self.vault.remove(OUT + name)
            return
        if _account_of(provider, out["record"]) != identity:
            return                              # not this account's sign-in: it stays, in transit
        row = self.rows.find(provider, identity)
        if row is None:
            key = _new_row(self.moves, provider, identity, out["record"], owner="v2")
            row = self.rows.account(key) if key is not None else None
            if row is None:
                return
        if is_frozen(row):
            diagnostics.log("link.vault_only_frozen", lvl="warning", move=protocol.short_ref("mv", name))
            return
        if not self.vault.path(row["id"]).exists():
            _put_back(self.vault, row, out)
            self.engine._follow_record(self.rows.account(row["id"]))
        self.vault.remove(OUT + name)

    def _retired(self, name, kept):
        """A `link-retired` whose move is unknown as well, without the mark of a copied Mac, goes back the same way into
        its own account's usable row that has no record: T3 was cut short (§6.14). When the item has the account in
        `out`, or the row has its sign-in, it stays put away (§0A A15, A16); on a Linked Mac a Codex one that stays gets
        the mark (§0A A16): a delivery of it may have been taken."""
        if not isinstance(kept, dict) or kept.get("copied") or not isinstance(kept.get("record"), dict):
            return
        provider, identity = kept.get("provider"), kept.get("identity")
        if provider not in protocol.LINK_PROVIDERS:
            return
        row = self.rows.find(provider, identity)
        if account_ref(provider, identity) not in self.item.out and row is not None and not is_frozen(row) and (
                not self.vault.path(row["id"]).exists()) and _account_of(provider, kept["record"]) == identity:
            self.vault.put(row["id"], kept["record"], generation=False)
            self.engine._follow_record(self.rows.account(row["id"]))
            self.vault.remove(RETIRED + name)
            return
        if self.store.role() == "linked" and provider == CODEX:
            self.vault.put(RETIRED + name, {**kept, "copied": True}, generation=False)


# ---- small things ----

def _names(moves, prefix, *, any_name=False):
    """The names after `prefix` of the vault's records of this kind: move ids (32 hex), or with `any_name` every key, but
    never an older generation or a `.prev` of one, which aren't records of their own."""
    match = _NAME if any_name else protocol.HEX32
    return [name for name in moves._ids(prefix) if match.fullmatch(name)]


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _proved(provider, incoming):
    """A `link-in` whose proof is done (§6.11): Claude Code's "renewed", Codex's anything but "foreign"."""
    if not isinstance(incoming, dict) or not isinstance(incoming.get("record"), dict):
        return False
    return incoming.get("proof") == "renewed" if provider == CLAUDE else incoming.get("proof") != "foreign"


def _about(record, provider, identity):
    """A `link-` record of this account, with a sign-in in it."""
    return isinstance(record, dict) and (record.get("provider"), record.get("identity")) == (provider, identity) and (
        isinstance(record.get("record"), dict))


def _epoch_in(out, link):
    """The epoch kept beside the sign-in in a `link-out`: in Claude Code's record, beside Codex's. One without goes by the
    folder's link row, no row counting as 0 (Keyring.check)."""
    epoch = (out.get("record") or {}).get("link_epoch") if out.get("provider") == CLAUDE else out.get("link_epoch")
    return epoch if isinstance(epoch, int) and not isinstance(epoch, bool) else (link or {}).get("epoch") or 0


def _drop(vault, row):
    """The record, its stash and the epoch beside it."""
    key = row["id"]
    for spare in (key, STASH[row["provider"]] + key, EPOCH + key):
        vault.remove(spare)


def _put_back(vault, row, out):
    """The sign-in of a `link-out` into its account's place, as Moves._put_back does: the epoch beside it first."""
    if out.get("link_epoch") is not None:
        vault.put(EPOCH + row["id"], {"v": 1, "epoch": out["link_epoch"]})
    vault.put(row["id"], out["record"], generation=False)


def _older(vault, provider, key, fp):
    """The fingerprints of the logins this record had before (Moves._older): ordinary renewals used them up."""
    found = dict.fromkeys(_fingerprint(provider, record) for record in vault.older(key))
    return [one for one in found if one not in (None, fp)]


def _new_row(moves, provider, identity, record, *, owner):
    """A row for an account the folder has none of, made from its record as Engine._readopt makes one; its id, or None
    when the record isn't that account's."""
    from ..engine import _record_account       # here, not at the top: the engine imports the link
    account = _record_account({**record, "provider": provider} if provider == CLAUDE else record)
    if account is None or account[:2] != (provider, identity):
        return None
    return moves.rows.save_account(*account, owner=owner)


def _logins_of(doc):
    """[(app, identity)] of the logins a switch's transaction record holds, as the engine's Recover reads them: Claude
    Code's before and after it, Codex's that Recover would put back in auth.json."""
    app = doc.get("provider")
    if app == CLAUDE:
        change = doc.get("oauth_change") or {}
        return [(CLAUDE, side["accountUuid"]) for side in (change.get("before"), change.get("after"))
                if isinstance(side, dict) and isinstance(side.get("accountUuid"), str) and side["accountUuid"]]
    if app == CODEX:
        return [(CODEX, identity) for identity in codex.Codex.put_back(doc)]
    return []


def _transactions_of(moves, move_id):
    """The keys of a move's transaction records (`link_move`, Moves._clear)."""
    found = []
    for name in _names(moves, TRANSACTION):
        doc = moves._record(TRANSACTION + name)
        if isinstance(doc, dict) and doc.get("link_move") == move_id:
            found.append(TRANSACTION + name)
    return found


def _close_windows(moves):
    """A sign-in window that came with the folder ends unsaved, as in F2 (N56, §0A A15): its login may have been saved
    since the copy was made and be on another Mac now. Claude Code's `cli-enrollment` and each folder of its windows,
    each with its own keychain item first, as CLIAccounts cleans one up; Codex's folders `login-*`."""
    engine, vault = moves.engine, moves.vault
    root = Path(engine.paths.cli_enroll)
    if root.is_dir():
        for folder in sorted(root.iterdir()):
            if folder.is_dir() and not folder.is_symlink():
                engine.cli.adapter.store.discard_enrollment(folder)
                remove_work_directory(folder, root)
    vault.remove("cli-enrollment")
    workspace = Path(engine.providers[CODEX].workspace)
    for folder in sorted(workspace.glob("login-*")):
        remove_work_directory(folder, workspace)


def _event(labels, other):
    """The history line of a restore that put a sign-in away (§6.11 step 7)."""
    head = "AccountDeck’s data on this Mac was restored from a copy."
    if len(labels) == 1:
        return f"{head} {labels[0]} {f'is on {other}' if other else 'has moved since'}, so its copy here was put away."
    return f"{head} {', '.join(labels[:-1])} and {labels[-1]} had moved since, so their copies here were put away."
