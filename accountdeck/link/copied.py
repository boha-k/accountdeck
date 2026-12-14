"""A copied Mac (SPEC §6.11): the freeze (F1 to F4), Use Them Here (C1 to C5), and what a join does with what came
along (J1, J3; J2 is P7's, in pairing.py). Moves reaches it by its thin methods and from `_pass`; what it may call of
`moves` is in reports/P3.md, "For the lead" 21.

A copied Mac has the id, the keys and the sign-ins of the Mac it came from, and that Mac may still run (§0A A12). So
nothing here speaks in that link or changes it: no carrier, no note, no ledger item, no move closed or answered. F1
makes everything of Claude Code and Codex that came along unusable in the database. F2 drops what was under way on the
other Mac, or puts it into its row. F3 and F4 sign both apps out of the copied logins, which are saved into their
frozen records first. Then the owner decides: Use Them Here, or a join.

`link_meta.copied` (§3.1) says where this Mac stands: {"mac", "at", "hw", "cleaned", "live", "decided"}. One whose
`hw` is another Mac's came with a copy of a copy, and counts as none. F3 and F4 write their transaction records under
fixed names, with `link_move` "copied": the engine's Recover leaves them alone, and the next try settles them first.

reports/P3-copied.md says where the spec left a choice and which reading this takes."""

from __future__ import annotations

import base64
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import sqlite3
import weakref

from .. import diagnostics, switch_codex
from ..accounts import default_label
from ..cli_accounts import older, row_fields
from ..core import UNFINISHED, DeckError, FileTransaction, is_frozen
from ..platform import credstore
from ..platform.facts_mac import remove_work_directory
from ..platform.keychain import KeychainError
from ..providers import codex
from ..switch_cli import CLISwitch, CLITransaction
from . import protocol, words
from .keyring import came_along
from .moves import EPOCH, IN, OTK, OUT, RETIRED, _account_of, _fingerprint
from .pairing import QUIT_CODEX

CLAUDE, CODEX = "claude_cli", "codex"
APPS = (CLAUDE, CODEX)                                  # F3 before F4
STASH = {CLAUDE: "cli-stash-", CODEX: "codex-stash-"}   # a renewal's answer beside its row (cli_accounts, accounts)
TRANSACTION, WINDOW = "transaction-", "cli-enrollment"
# F3's and F4's transaction records. One name each: a try settles what the last one left before it begins (`_settle`).
TAKE_OUT = {CLAUDE: TRANSACTION + "copy-out-claude", CODEX: TRANSACTION + "copy-out-codex"}
MARK = "copied"         # the mark of what came along (`flags.copied`), and `link_move` of F3's and F4's transactions
GIVES = ("lend", "return", "deliver")                   # a give whose `link-out` F2 puts back into its row
FAILS = (DeckError, OSError, sqlite3.Error)

# The live login of each app that a pass last found to be nothing of the copy's, so that the next pass doesn't read
# every record for it again (`_back`). In memory only: each start judges anew.
_judged = weakref.WeakKeyDictionary()
# The apps whose C5 switch this run has asked for (`_resume`): in memory, so that a start after a crash asks again.
_asked = weakref.WeakKeyDictionary()


class _Later(DeckError):
    """Nothing could be done now, and nothing was changed: the next pass tries again."""

    def __init__(self, message="Not now."):
        super().__init__(message, "busy")


# ---- where this Mac stands ----

def _state(moves):
    """`link_meta.copied` of this Mac, or None: there is none, or the one there came with a copy of a copy."""
    copied = moves.store.meta("copied")
    if isinstance(copied, dict) and copied.get("hw") == moves.service.keyring.hw:
        return copied
    return None


def _change(moves, change):
    """`link_meta.copied` as `change(state)` makes it, read and written in one commit: the move thread and the places
    that find a login (`turned_up`) both write it."""
    store = moves.store
    with store.transaction():
        state = _state(moves)
        if state is None:
            return None
        state = change({**state, "live": dict(state.get("live") or {})})
        store.set_meta(copied=state)
    return state


def _done(moves, app, state, account=None):
    """F3 or F4 is done with `app` for now: `out` (taken out; `account` the row it is saved in, None for a ghost),
    `none` (nothing of the copy was in it) or `stays` (one that can't be saved is still in it, §6.11)."""
    def change(copied):
        copied["live"][app] = {"state": state, "account": account}
        return copied
    _change(moves, change)
    diagnostics.log("link.copy_signed_out", app=app, state=state,
                    acct=diagnostics.account_ref(account) if account else None)
    moves.engine.bump()


def _again(moves, app):
    """A login that came along is in `app` again: `app` has no entry in `live` until F3 or F4 has taken it out."""
    def change(copied):
        copied["live"].pop(app, None)
        return copied
    _change(moves, change)
    _judged.pop(moves, None)


def _try(work, *args):
    """One part of a pass. What fails is logged and left for the next pass."""
    try:
        return work(*args)
    except _Later:
        return None
    except FAILS as exc:
        diagnostics.log("link.copy_waits", lvl="warning", part=work.__name__, code=getattr(exc, "code", None),
                        error_type=type(exc).__name__)
        return None


def _try_now(work, *args):
    """`_try`, but a locked keychain is raised: at a start it makes the start wait."""
    try:
        return work(*args)
    except KeychainError:
        raise
    except _Later:
        return None
    except FAILS as exc:
        diagnostics.log("link.copy_waits", lvl="warning", part=work.__name__, code=getattr(exc, "code", None),
                        error_type=type(exc).__name__)
        return None


def signing_out(moves, provider) -> bool:
    """True while F3 or F4 isn't done with `provider` on a copied Mac (it has no entry in `live`): a switch that finds a
    copied login still in the app has to let F3 or F4 take it out first (§6.11). Asked through Moves.signing_out by
    switch_cli.perform and the Codex switch."""
    state = _state(moves)
    return state is not None and not state.get("decided") and provider in APPS and (
        provider not in (state.get("live") or {}))


# ---- F1 and F2, at the first start (§6.11) ----

def freeze_copy(moves, standing) -> None:
    """F1 and F2, once (§0A A12, A13). `standing` is Keyring.check's answer with `keys` "copied". A start that finds
    the owner's Use Them Here `decided` finishes it instead (C4). F3 and F4 run from `tick`; what a crash left of them is
    settled here first, as Recover settles a switch before anything else runs (the engine's leaves theirs alone). What
    fails in F1 is raised, and so is a locked keychain: the start waits. What else fails is logged, and a pass does it
    again."""
    if _state(moves) is None:
        _freeze(moves, standing)
    state = _state(moves)
    try:
        for app in APPS:
            _try_now(_settle, moves, app)
        if state.get("decided"):
            finish_use(moves)
        elif not state.get("cleaned"):
            _clean(moves)
    except KeychainError:
        raise
    except FAILS as exc:
        diagnostics.log("link.copy_waits", lvl="warning", part="freeze_copy", code=getattr(exc, "code", None),
                        error_type=type(exc).__name__)


def _freeze(moves, standing):
    """F1, in one transaction: every Claude Code and Codex row that is `v2` becomes `moved` and gets the mark, the other
    Mac's name or true; one that `standing.rows` calls away, old or signin is frozen without it, as the folder was
    itself an older copy. And `link_meta.copied`. No later start changes a row (§0A A13).

    First the account that Claude Code's login is of gets a row, if the folder has none (N42): mirror() saves a login
    without a row as a new account of this Mac's, at the start, before F3 could judge it. Made `v2` and empty, so that
    the transaction freezes it with the rest, also after a crash in between."""
    store = moves.store
    name = store.meta("name")
    older_copy = {key for key, verdict in (standing.rows or {}).items() if verdict in ("away", "old", "signin")}
    named = _named_in_claude_code(moves)
    if named is not None:
        _new_row(moves, CLAUDE, named["identity"], named, owner="v2")
    frozen = 0
    with store.transaction():
        for row in moves.rows.accounts():
            if row["provider"] not in APPS or row["owner"] != "v2":
                continue
            flags = dict(row["flags"] or {})
            if row["id"] not in older_copy:
                flags[MARK] = name or True
            store.update_account(row["id"], owner="moved", flags=flags)
            frozen += 1
        store.set_meta(copied={"mac": name, "at": moves.engine.clock(), "hw": moves.service.keyring.hw,
                               "cleaned": False, "live": {}, "decided": False})
    diagnostics.log("link.copy_frozen", rows=frozen)


def _clean(moves):
    """F2, until `cleaned`: what was under way on the other Mac is that Mac's business. A sign-in window ends unsaved,
    every switch record of Claude Code and Codex goes, and what a move had just taken out of its row, or not yet put
    into it, goes into the row's record, which gets the mark. `cleaned` last, once every part has worked; each part
    can be done twice without harm. A locked keychain is raised."""
    parts = [(_close_windows,), (_drop_switches,)]
    for move in moves.store.moves(open_only=True):
        if (move["side"], move["state"]) == ("giver", "freezing") and move["kind"] in GIVES:
            parts.append((_undo_give, move))
        elif (move["side"], move["state"]) == ("receiver", "taking"):
            parts.append((_take_in, move))
    whole = True
    for work, *args in parts:
        try:
            work(moves, *args)
        except KeychainError:
            raise
        except FAILS as exc:
            whole = False
            diagnostics.log("link.copy_clean_waits", lvl="warning", part=work.__name__,
                            code=getattr(exc, "code", None), error_type=type(exc).__name__)
    if whole:
        _change(moves, lambda copied: {**copied, "cleaned": True})
        diagnostics.log("link.copy_cleaned")


def _close_windows(moves):
    """A sign-in window that came along is deleted unsaved: each folder of Claude Code's windows with its own keychain
    item, `cli-enrollment`, and Codex's folders `work/login-*` (§6.11 F2, N56, §0A A15). Its login may have been saved
    on the other Mac since the copy was made."""
    engine = moves.engine
    root = Path(engine.paths.cli_enroll)
    if root.is_dir():
        for folder in sorted(root.iterdir()):
            if folder.is_dir() and not folder.is_symlink():
                engine.cli.adapter.store.discard_enrollment(folder)
                remove_work_directory(folder, root)
    moves.vault.remove(WINDOW)
    workspace = Path(engine.providers[CODEX].workspace)
    for folder in sorted(workspace.glob("login-*")):
        if folder.is_dir() and not folder.is_symlink():
            remove_work_directory(folder, workspace)


def _drop_switches(moves):
    """Every `transaction-` record of Claude Code and Codex is deleted unsaved: a switch saves both logins in their rows
    before it writes one, and a move's clear has its login in its row or its `link-out` (§6.11 F2)."""
    for name in _names(moves, TRANSACTION):
        doc = moves._record(TRANSACTION + name)
        if isinstance(doc, dict) and (doc.get("provider") in APPS or "oauth_change" in doc):
            moves.vault.remove(TRANSACTION + name)


def _undo_give(moves, move):
    """A give still in `freezing`, a delivery's too: its sign-in goes back into the row as Undo puts it there, only
    where the row has none, as one that is there may be newer. The row, new if there is none, is frozen with the mark.
    The move stays as it is: a copied Mac closes none."""
    provider, out = move["provider"], moves._record(OUT + move["id"])
    if provider not in APPS or not isinstance(out, dict) or not isinstance(out.get("record"), dict):
        return
    key = _row(moves, provider, move["identity"], out["record"])
    if key is None:
        return
    with moves._account(key), moves._record_lock(provider, key):
        _mark(moves, key)
        if not moves.vault.path(key).exists():
            if out.get("link_epoch") is not None:               # as Moves._put_back
                moves.vault.put(EPOCH + key, {"v": 1, "epoch": out["link_epoch"]})
            moves.vault.put(key, out["record"], generation=False)
            diagnostics.log("link.copy_put_back", move=protocol.short_ref("mv", move["id"]),
                            acct=diagnostics.account_ref(key))


def _take_in(moves, move):
    """A take whose `link-in` has the proof done (Claude Code: renewed here; Codex: any but "foreign"): its sign-in goes
    into the row as R5 puts it there, while the row stays frozen, now with the mark. That proof may have used the
    giver's copy up, so the `link-in` may hold the only one that works."""
    provider, incoming = move["provider"], moves._record(IN + move["id"])
    if provider not in APPS or not isinstance(incoming, dict) or not isinstance(incoming.get("record"), dict):
        return
    proof = incoming.get("proof")
    if not (proof == "renewed" if provider == CLAUDE else proof != "foreign"):
        return
    record = incoming["record"]
    key = _row(moves, provider, move["identity"], record)
    if key is None:
        return
    with moves._account(key), moves._record_lock(provider, key):
        _mark(moves, key)
        if _fingerprint(provider, moves._record(key)) == _fingerprint(provider, record):
            return                                              # in its place already
        fields, digest, saved = moves._fill(key, provider, dict(record), epoch=move["epoch"], move_id=move["id"])
        flags = dict(fields.pop("flags"))
        flags[MARK] = flags.get(MARK) or _mark_of(moves)
        with moves.store.transaction():
            moves.store.update_account(key, owner="moved", flags=flags, **fields)
    if digest is not None:
        moves.rows.record_generation(key, digest, source="link", health=saved.get("health"))
    diagnostics.log("link.copy_taken_in", move=protocol.short_ref("mv", move["id"]), acct=diagnostics.account_ref(key))


def _row(moves, provider, identity, record):
    """The id of the account's frozen row, made when there is none; None for one that isn't the copy's to fill: on a PC,
    or usable, so signed in here since (as Pairing._start_link leaves an `on_pc` row alone)."""
    row = moves.rows.find(provider, identity)
    if row is None:
        return _new_row(moves, provider, identity, record)
    return row["id"] if row["owner"] == "moved" else None


def _new_row(moves, provider, identity, record, owner="moved"):
    """A frozen row for an account the folder has no row of, named as CLIAccounts.save and Accounts.save name a new
    one; its id. The mark follows (`_mark`): a crash in between leaves a frozen row without it, which the step that
    made it marks when it runs again. F1's is `v2` until its transaction a moment later (`_freeze`)."""
    if provider == CODEX:
        try:
            says = codex.Codex.identity(record)
        except DeckError:
            says = {}
        email = says.get("email") or ""
        label, plan, org = default_label(email, CODEX), says.get("plan") or "", says.get("org") or ""
    else:
        email = record.get("email") or ""
        label = record.get("label") or email.partition("@")[0] or "Terminal account"
        plan, org = record.get("plan") or "", record.get("organizationUuid") or ""
    return moves.rows.save_account(provider, identity, label, email, plan, org, owner=owner)


def _named_in_claude_code(moves):
    """For F1: the account that `.claude.json` names beside Claude Code's login, as {"identity", "email",
    "organizationUuid"}, when the folder has no row of it; else None. A login that can't be read counts as one: only
    Claude Code without any login has nothing that mirror() could save."""
    cli = moves.cli
    try:
        account = credstore.object_file(cli.paths.claude_user_config, missing=True).get("oauthAccount")
    except DeckError:
        return None                             # mirror() can't read it either
    if not isinstance(account, dict) or not isinstance(account.get("accountUuid"), str) or not account["accountUuid"]:
        return None
    if moves.rows.find(CLAUDE, account["accountUuid"]) is not None:
        return None
    try:
        if not cli.adapter.store.read(missing=True):
            return None
    except (DeckError, KeychainError):
        pass
    return {"identity": account["accountUuid"], "email": account.get("emailAddress") or "",
            "organizationUuid": account.get("organizationUuid") or ""}


def _undecided(moves):
    """True while this Mac is a copy whose owner hasn't decided: F3 and F4 take nothing out after Use Them Here."""
    state = _state(moves)
    return state is not None and not state.get("decided")


def _mark_of(moves):
    return (_state(moves) or {}).get("mac") or True


def _mark(moves, key):
    """The frozen row gets the mark of what came along (§3.1), before its record gets a sign-in of the copy: from here
    on everything that came along and may work lies in a row with the mark, or in a `link-retired`. A row that is
    usable by now was signed in here since: it is left alone, and the caller with it."""
    row = moves.rows.account(key)
    if row is None or row["owner"] != "moved":
        raise _Later()
    flags = dict(row["flags"] or {})
    if flags.get(MARK):
        return
    flags[MARK] = _mark_of(moves)
    with moves.store.transaction():
        moves.store.update_account(key, flags=flags)


# ---- F3 and F4, and C5: each pass ----

def tick(moves, machine) -> None:
    """Each pass on a Mac without a link: on a copied Mac F3 and F4 until they are done, and again for a login that
    came along and is back in its app; after Use Them Here, C5. `machine` is the tick's ProcessSet (§6.10)."""
    state = _state(moves)
    if state is None:
        if moves.store.meta("resume"):
            _try(_resume, moves, machine)       # C5
        return
    if state.get("decided"):
        _try(finish_use, moves)                 # C4 again, after it failed: the start does it as well
        return
    if not state.get("cleaned"):
        _try(_clean, moves)                     # F2 again, after a part of it failed
        if not (_state(moves) or {}).get("cleaned"):
            return
    for app in APPS:
        _try(_sign_out, moves, app, machine)


def _sign_out(moves, app, machine):
    """F3 (Claude Code) or F4 (Codex): while the app has no entry in `live`, while a login there stays, and again when
    one that came along is back in it (a session wrote it back, §6.11)."""
    entry = ((_state(moves) or {}).get("live") or {}).get(app)
    if isinstance(entry, dict) and entry.get("state") != "stays":
        if not _back(moves, app):
            return
        _again(moves, app)
    _settle(moves, app)
    if app == CLAUDE:
        _sign_out_claude(moves)
    else:
        _sign_out_codex(moves, machine)


def _back(moves, app):
    """True when the login in `app` now came along: a frozen row has it, or the copied link gave it away."""
    try:
        fp = _live_fingerprint(moves, app)
    except DeckError:
        return False                            # what can't be read now is looked at again at the next pass
    seen = _judged.setdefault(moves, {})
    if fp is None or seen.get(app) == fp:
        return False
    if _came_along(moves, app, fp):
        return True
    seen[app] = fp
    return False


def _live_fingerprint(moves, app):
    """The fingerprint of the login in the app now, or None when it has none. A store that can't be read raises."""
    if app == CLAUDE:
        return moves.cli.live_fingerprint()
    path = Path(moves.engine.providers[CODEX].codex_home) / "auth.json"
    try:
        found = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise DeckError("Codex's auth.json can't be read.", "identity") from None
    return codex.fingerprint(found) if isinstance(found, dict) else None


def _came_along(moves, provider, fp):
    """True for a login of the copy, judged by its fingerprint alone (§6.1 rule 3): a frozen row's record has it, or an
    older generation of one; or the copied link gave it away or used it up, and no usable row has it as its own."""
    own = False
    for row in moves.rows.accounts():
        if row["provider"] != provider or row["owner"] == "on_pc":
            continue
        if _fingerprint(provider, moves._record(row["id"])) == fp or any(
                _fingerprint(provider, one) == fp for one in moves.vault.older(row["id"])):
            if is_frozen(row):
                return True
            own = True
    return not own and moves.store.ghost_of(provider, fp) is not None


def _judge(moves, provider, fp):
    """What F3 or F4 does with the live login `fp`: ("own", None): a usable row has it, so it is this Mac's business;
    ("known", key): frozen row `key` has it, in its record or an older generation, so nothing new is saved;
    ("ghost", None): the copied link gave it away or used it up, and it is saved nowhere; ("named", None): nothing here
    knows it, so it is saved by the account named beside it."""
    known = None
    for row in moves.rows.accounts():
        if row["provider"] != provider or row["owner"] == "on_pc":
            continue
        if _fingerprint(provider, moves._record(row["id"])) == fp:
            return ("known", row["id"]) if is_frozen(row) else ("own", None)
        if known is None and any(_fingerprint(provider, one) == fp for one in moves.vault.older(row["id"])):
            known = ("known", row["id"]) if is_frozen(row) else ("own", None)
    if known is not None:
        return known
    return ("ghost", None) if moves.store.ghost_of(provider, fp) is not None else ("named", None)


def _sign_out_claude(moves):
    """F3: Claude Code is signed out of the copied login as soon as the service runs and no switch does. Under the
    locks of B1 and B2 the login is saved into the frozen record it belongs to, as mirror() would save it: by its
    fingerprint, else by the account that `.claude.json` names, once Claude says that it is that account's. One without
    a row gets a frozen row with the mark first; a ghost is saved nowhere. Then B3 and B5 take it out. A session that
    runs goes on with its access token (§6.11: F3 waits for no session)."""
    engine, cli = moves.engine, moves.cli
    if not engine.owns_login or cli.adapter.readonly_reason or engine.runner.busy or engine.recovery:
        raise _Later()
    _judged.pop(moves, None)
    try:
        fp = cli.live_fingerprint()
    except DeckError as exc:
        if exc.code != "identity" or isinstance(exc, KeychainError):
            raise
        _done(moves, CLAUDE, "stays")           # a login that can't be read, or two items (§6.11)
        return
    if fp is None:
        _done(moves, CLAUDE, "none")
        return
    verdict, key = _judge(moves, CLAUDE, fp)
    if verdict == "own":
        _done(moves, CLAUDE, "none")
        return
    live = None
    if verdict == "named":
        try:
            live = cli.adapter.current()
        except DeckError as exc:
            if exc.code != "identity" or isinstance(exc, KeychainError):
                raise
            _done(moves, CLAUDE, "stays")       # no account is named beside it, so it can't be saved
            return
        if live["fingerprint"] != fp:
            raise _Later()
        row = moves.rows.find(CLAUDE, live["identity"])
        if row is not None and not is_frozen(row):
            _done(moves, CLAUDE, "none")        # this Mac's own account: mirror() saves it
            return
        if row is not None and row["owner"] == "on_pc":
            _done(moves, CLAUDE, "stays")
            return
        found = cli.owner(live["credentials"])  # outside every lock: it may ask Claude
        if found is None:
            raise _Later()                      # Claude can't say whose it is right now
        if found != live["identity"]:
            _done(moves, CLAUDE, "stays")       # another account's login under this name: mirror() saves it nowhere
            return
        key = row["id"] if row is not None else _new_row(moves, CLAUDE, found, live)
    _take_out_claude(moves, key, fp, live)


def _take_out_claude(moves, key, fp, live):
    """B1 to B5 of F3. `key`: the row the login is in, or is saved in; None for a ghost. `live`: the login to save, None
    when a row has it already."""
    engine, cli = moves.engine, moves.cli
    with (moves._account(key) if key else nullcontext()), (moves._record_lock(CLAUDE, key) if key else cli.mutex):
        if cli.live_fingerprint() != fp or not _undecided(moves):
            raise _Later()                      # it changed meanwhile: judged again at the next pass
        if live is not None:
            _save_claude(moves, key, live)
        with moves._claude_locks() as check:
            tx = CLITransaction(cli, TAKE_OUT[CLAUDE])
            tx.doc["link_move"] = MARK
            try:
                tx.clear_account()              # the name first, as in B3
                check()
                cli.adapter.store.clear(tx)
                check()
                tx.commit()
            except Exception:
                if moves.vault.path(tx.key).exists():
                    moves._roll_back(tx)
                raise
        _done(moves, CLAUDE, "out", key)
        moves.vault.remove(tx.key)
        cli._note_live(None, None)
        engine.active_identity[CLAUDE], engine.identity_known[CLAUDE] = None, True


def _save_claude(moves, key, live):
    """B1 of F3: the live login into the frozen row's record, as CLIAccounts.save keeps it (`older`), with the row's
    name, its epoch and whether it is excluded. The mark comes first."""
    _mark(moves, key)
    row, previous = moves.rows.account(key), moves._record(key)
    if older(live, previous):
        return                                  # the saved one is newer: it stays, as mirror() keeps it
    incoming = {**live, "label": row["label"], "verified": live["fingerprint"]}
    if previous:
        incoming["excluded"] = previous.get("excluded", False)
        if "link_epoch" in previous:
            incoming.setdefault("link_epoch", previous["link_epoch"])
        if previous.get("health") in ("needs_signin", "on_hold") and previous.get("refused") == incoming["fingerprint"]:
            incoming.update(health=previous["health"], refused=previous["refused"])
    digest = moves.vault.put(key, incoming)
    moves.rows.update(key, **row_fields(moves.rows.account(key)["flags"], incoming))
    moves.rows.record_generation(key, digest, source="mirror", health=incoming["health"])
    diagnostics.log("link.copy_saved", acct=diagnostics.account_ref(key))


def _sign_out_codex(moves, machine):
    """F4: Codex the same way, with B1 and B3 of Codex, once no Codex process and no daemon runs (§6.10). Where there
    is nothing to take out the entry comes at once, also while Codex runs. An API key, a file that can't be read and
    a sign-in that Codex keeps in the keychain stay (§6.11)."""
    engine = moves.engine
    adapter = engine.providers[CODEX]
    if not engine.owns_login or engine.runner.busy or engine.recovery:
        raise _Later()
    _judged.pop(moves, None)
    found = adapter.active_identity()
    if found.status == "absent":
        _done(moves, CODEX, "none")
        return
    if found.status != "ok":
        _done(moves, CODEX, "stays")
        return
    login = adapter.current()
    fp = codex.fingerprint(login)
    if fp is None:
        _done(moves, CODEX, "stays")            # no sign-in that could be judged by its fingerprint
        return
    verdict, key = _judge(moves, CODEX, fp)
    row = moves.rows.find(CODEX, found.identity) if verdict == "named" else None
    if verdict == "own" or row is not None and not is_frozen(row):
        _done(moves, CODEX, "none")             # this Mac's own
        return
    if row is not None and row["owner"] == "on_pc":
        _done(moves, CODEX, "stays")
        return
    if moves._codex_running(machine):
        raise _Later(QUIT_CODEX.format(mac=_other(moves)))
    if verdict == "named":
        key = row["id"] if row is not None else _new_row(moves, CODEX, found.identity, login)
    _take_out_codex(moves, key, fp, login if verdict == "named" else None)


def _take_out_codex(moves, key, fp, login):
    """B1 and B3 of F4. B1 saves the login Codex has in auth.json, the one in use, also over a stored one that looks
    newer (Moves._save_codex); but not one that only an older generation of the record has: then the record is newer."""
    engine = moves.engine
    adapter = engine.providers[CODEX]
    with moves._account(key) if key else nullcontext():
        if codex.fingerprint(adapter.current()) != fp or not _undecided(moves):
            raise _Later()
        if login is not None:
            _mark(moves, key)
            stored = moves._record(key)
            if codex.fingerprint(stored) != fp:
                moves.vault.put_guarded(key, login, "live", codex.identity_key, codex.freshness, previous=stored)
            if codex.fingerprint(moves._record(key)) != fp:
                _done(moves, CODEX, "stays")    # it can't be saved, so it stays where it is (§6.11)
                return
            diagnostics.log("link.copy_saved", acct=diagnostics.account_ref(key))
        tx = FileTransaction(moves.vault, engine.roots(), TAKE_OUT[CODEX])
        tx.doc.update(provider=CODEX, purpose="link", link_move=MARK)
        try:
            tx.write(Path(adapter.codex_home) / "auth.json", None)
            if moves._in_use(CODEX):
                raise _Later(QUIT_CODEX.format(mac=_other(moves)))
            tx.commit()
        except Exception:
            if moves.vault.path(tx.key).exists():
                moves._roll_back(tx)
            raise
        _done(moves, CODEX, "out", key)
        moves.vault.remove(tx.key)
        engine.active_identity[CODEX], engine.identity_known[CODEX] = None, True


def _settle(moves, app):
    """What a crash left of F3 or F4, before it runs again: an unfinished transaction is rolled back, as in B3; of a
    finished one, `live` says what it took out, the row found by the login it holds."""
    key = TAKE_OUT[app]
    doc = moves._record(key)
    if not isinstance(doc, dict):
        moves.vault.remove(key)                 # none, or one that can't be read: nothing to put back from it
        return
    if doc.get("status") in UNFINISHED:
        if app == CLAUDE:
            tx = CLITransaction(moves.cli, key)
            tx.doc = doc
            with moves.cli.mutex, moves._claude_locks():
                moves._roll_back(tx)
        else:
            if moves._in_use(CODEX):
                raise _Later(QUIT_CODEX.format(mac=_other(moves)))
            moves._roll_back(FileTransaction.load(moves.vault, moves.engine.roots(), key))
        diagnostics.log("link.copy_rolled_back", app=app)
        return
    state = _state(moves)
    if doc.get("status") == "complete" and state is not None and app not in (state.get("live") or {}):
        _done(moves, app, "out", _taken_by(moves, app, doc))
        if app == CLAUDE:
            moves.cli._note_live(None, None)
        moves.engine.active_identity[app], moves.engine.identity_known[app] = None, True
    moves.vault.remove(key)


def _taken_by(moves, app, doc):
    """The row whose record has the login that a finished transaction of F3 or F4 took out, or None (a ghost's)."""
    logins = []
    for change in doc.get("keychain_changes") or ():
        try:
            logins.append(credstore.decode(change["before"]))
        except (KeyError, TypeError, DeckError):
            continue
    for change in doc.get("changes") or ():
        try:
            logins.append(json.loads(base64.b64decode(change["before"])))
        except (KeyError, TypeError, ValueError):
            continue
    fps = {_fingerprint(app, login if app == CODEX else {"credentials": login}) for login in logins
           if isinstance(login, dict)} - {None}
    for row in moves.rows.accounts():
        if row["provider"] == app and _fingerprint(app, moves._record(row["id"])) in fps:
            return row["id"]
    return None


# ---- a login that turns up later (§6.11, after F4) ----

def turned_up(moves, provider, record, *, signed_in=False) -> bool:
    """A login that turns up on a copied Mac after F3 and F4 (§6.11): True when it came with the copy, and F3 or F4
    takes it out again, or when it was saved as this Mac's own; False when it is no business of a copied Mac. Called
    through Moves.turned_up: by CLIAccounts.save and Accounts.save (Add and Sign In Again), and by the mirror once the
    service's `frozen_live` gives it what it finds (reports/P3-copied.md, ask 8). `signed_in`: it comes from a sign-in
    window, so Claude Code has not held it (CLIAccounts.save).

    Judged by its fingerprint, not by the name beside it (§6.1 rule 3). One that a frozen row has, in its record or an
    older generation, or that the copied link gave away, came along. So does the login in the app while F3 or F4 isn't
    done with it, which F3 or F4 judges. Any other, of an account whose row is frozen, is this Mac's own: typed by
    hand, made in a window here (Add and Sign In Again), or renewed by a session here, which has used the other Mac's
    up. Its record is made anew while the row is still frozen (Moves._fill: what came along goes, its older generations
    too); then one commit makes the row `v2` without the mark. A Claude Code login that nobody has verified is saved
    only once Claude says whose it is (CLIAccounts.owner), as mirror() saves one: that may ask Claude, so it is called
    off Claude Code's mutex, as Moves.adopt queues `_adopt_live`. Takes the mutex and the account's key lock, which a
    caller may hold already, but not the scheduler's account lock, which comes before them."""
    state = _state(moves)
    if state is None or state.get("decided") or provider not in APPS or not isinstance(record, dict):
        return False
    fp = _fingerprint(provider, record)
    if fp is None:
        return False
    if _came_along(moves, provider, fp):
        _again(moves, provider)
        return True
    entry = (state.get("live") or {}).get(provider)
    if not isinstance(entry, dict) or entry.get("state") == "stays":
        try:
            if _live_fingerprint(moves, provider) == fp:
                return True                     # F3 or F4 decides about it at the next pass
        except DeckError:
            return True
    identity = _account_of(provider, record)
    row = moves.rows.find(provider, identity) if isinstance(identity, str) and identity else None
    if row is None or row["owner"] != "moved":
        return False
    if provider == CLAUDE and record.get("verified") != fp and moves.cli.owner(record["credentials"]) != identity:
        return False                            # Claude doesn't say yet that it is this account's: asked again later
    _own(moves, provider, row["id"], record, signed_in=signed_in)
    return True


def _own(moves, provider, key, record, *, signed_in=False):
    """A login of this Mac's own goes into the frozen row, as Sign In Again puts one there; then the row is `v2` without
    the mark (§6.11)."""
    claude = provider == CLAUDE
    with moves.cli.mutex if claude else nullcontext(), moves.cli.key_lock(key) if claude else nullcontext():
        row = moves.rows.account(key)
        if row is None or row["owner"] != "moved":
            return
        fields, digest, saved = moves._fill(key, provider, dict(record), epoch=moves.store.next_epoch(),
                                            signed_in=signed_in and claude)
        flags = dict(fields.pop("flags"))
        flags.pop(MARK, None)
        with moves.store.transaction():
            moves.store.update_account(key, owner="v2", flags=flags, **fields)
    if digest is not None:
        moves.rows.record_generation(key, digest, source="enrollment" if signed_in else "mirror",
                                     health=saved.get("health"))
    _judged.pop(moves, None)
    diagnostics.log("link.copy_own", provider=provider, acct=diagnostics.account_ref(key))
    moves.engine.bump()


# ---- Use Them Here (§6.11, 1) ----

def copy_plan(moves) -> dict:
    """What Use Them Here would do (`link-copy-use-plan`, §8.3): {"mac", "was_main", "keeps", "signin"}. `keeps`: the
    rows with the mark, which work here afterwards; `signin`: the other frozen rows with a link row, which ask for a
    sign-in; each {"account", "label", "provider"}. The plan's id (`cp_`), its 300 seconds and its one use are the
    service's."""
    state, store = _state(moves), moves.store
    if state is None or state.get("decided") or not moves.service.keyring.copied(store):
        raise DeckError(words.NOT_COPIED, "unsupported")
    keeps, signin = [], []
    for row in moves.rows.accounts():
        if row["provider"] not in APPS:
            continue
        item = {"account": row["id"], "label": row["label"], "provider": row["provider"]}
        if came_along(row):
            keeps.append(item)
        elif _asks(moves, row):
            signin.append(item)
    return {"mac": state.get("mac"), "was_main": store.meta("role") == "main", "keeps": keeps, "signin": signin}


def _asks(moves, row):
    """A frozen row without the mark that has a link row: another Mac had it, so it asks for a sign-in after C3."""
    return row["owner"] == "moved" and not came_along(row) and moves.store.account(
        row["provider"], row["identity"]) is not None


def copy_use(moves) -> None:
    """Use Them Here, C1 to C4 (`link-copy-use`), on the move thread and inside Pairing.no_join(). What F3 or F4 left
    half done goes back first. C1, the secrets item; C2 when the folder was itself an older copy (the restore's
    `put_right`, with the standing read before C1); C3 in one transaction; C4 (`finish_use`). Cut short before C3,
    nothing has happened that the owner can see; after it, the start finishes C4. C5 runs from `tick`."""
    keyring, store = moves.service.keyring, moves.store
    state = _state(moves)
    if state is None or not keyring.copied(store):
        raise DeckError(words.NOT_COPIED, "unsupported")
    if not state.get("decided"):
        for app in APPS:
            _settle(moves, app)
        standing = keyring.check(store, moves.epoch_of)
        keyring.delete()                                            # C1
        if standing.data == "restored":
            from . import restore              # here, not at the top: restore.py reads moves' names
            restore.put_right(moves, standing)                      # C2
        _decide(moves)                                              # C3
    finish_use(moves)                                               # C4


def _decide(moves):
    """C3. First, outside the transaction, the record, the stash and the epoch of each frozen row that will ask for a
    sign-in go: so none of them is ever usable with another Mac's sign-in. Then one transaction: each row with the mark
    is `v2` without it; each of those others is `v2` and asks for a sign-in; `decided`, `resume` (whose logins F3 and
    F4 took out, of the rows kept), `status` "leaving" and `ledger` + 1. What the other Mac had put away doesn't come
    back (§0A A13)."""
    from ..engine import LOST_LOGIN             # what Engine._follow_record says of a row without a record
    store, rows, vault = moves.store, moves.rows, moves.vault
    for row in rows.accounts():
        if row["provider"] in APPS and _asks(moves, row):
            for spare in (row["id"], STASH[row["provider"]] + row["id"], EPOCH + row["id"]):
                vault.remove(spare)
    with store.transaction():
        state = _state(moves)
        if state is None:
            raise DeckError(words.NOT_COPIED, "unsupported")
        kept, asking = set(), 0
        for row in rows.accounts():
            if row["provider"] not in APPS:
                continue
            flags = dict(row["flags"] or {})
            if came_along(row):
                flags.pop(MARK, None)
                store.update_account(row["id"], owner="v2", flags=flags)
                kept.add(row["id"])
            elif _asks(moves, row):
                flags["restorable"] = False
                if row["provider"] == CLAUDE:
                    flags["health"] = "needs_signin"
                store.update_account(row["id"], owner="v2", flags=flags, credential_state="reauth_required",
                                     error=LOST_LOGIN, error_code="reauth_required")
                asking += 1
        resume = {app: entry["account"] for app, entry in (state.get("live") or {}).items()
                  if app in APPS and isinstance(entry, dict) and entry.get("state") == "out"
                  and entry.get("account") in kept}
        store.set_meta(copied={**state, "decided": True}, resume=resume or None, status="leaving")
        store.bump_ledger()
    diagnostics.log("link.copy_used_here", kept=len(kept), signin=asking)


def finish_use(moves) -> None:
    """C4: the `link-out-`, `link-in-`, `link-retired-` and `link-otk-` records are deleted, then Keyring.forget(store)
    (§3.4), which writes this Mac's `hw` into the ledger item and empties `link_meta`, `copied` with it. Done again
    without harm: by a start that finds `decided` (`freeze_copy`, or Moves.finish_leaving once the item says this Mac),
    and by a pass after a failure."""
    for prefix in (OUT, IN, RETIRED, OTK):
        for name in _names(moves, prefix):
            moves.vault.remove(prefix + name)
    moves.service.keyring.forget(moves.store)
    _judged.pop(moves, None)
    diagnostics.log("link.copy_ended")
    moves.engine.bump()


def _resume(moves, machine):
    """C5: each login that F3 or F4 took out goes back with an ordinary local switch, if its account is healthy and
    the app still has no login; Codex once none runs. Then its entry in `link_meta.resume` goes: once the app has a
    login, when the account can't go back, and when the switch this run asked for is over and the app has none (a
    switch can fail, and says so; it isn't asked for at every tick). A crash during the switch leaves the entry, and the
    next start asks again (§6.11, C5: "Again")."""
    engine = moves.engine
    for app, key in dict(moves.store.meta("resume") or {}).items():
        row = moves.rows.account(key) if isinstance(key, str) else None
        if app not in APPS or row is None or row["provider"] != app or is_frozen(row):
            _resumed(moves, app)
            continue
        if engine.runner.busy or engine.recovery:
            continue                            # a switch runs, or one cut short waits for Recover: the app may change
        try:
            has = (_live_fingerprint(moves, app) is not None if app == CLAUDE
                   else engine.providers[CODEX].active_identity().status != "absent")
        except DeckError:
            continue                            # can't tell now
        if has or not _healthy(moves, row):
            _resumed(moves, app)
            continue
        if app == CODEX and moves._codex_running(machine):
            continue
        asked = _asked.setdefault(moves, set())
        if app in asked:
            _resumed(moves, app)                # its switch is over, and it didn't put the login back
        elif _switch(moves, row):
            asked.add(app)


def _healthy(moves, row):
    flags = row["flags"] or {}
    return (row["credential_state"] != "reauth_required" and flags.get("health", "ok") == "ok"
            and moves.vault.path(row["id"]).exists())


def _switch(moves, row):
    """The ordinary switch to the account, as Moves._go_in submits one. False when it has to wait."""
    engine = moves.engine
    try:
        if row["provider"] == CLAUDE:
            engine.submit(CLISwitch(engine, row["id"], kind="link", reason=f"{row['label']} is back in Claude Code."))
            if engine.inline:
                engine.runner.wait(30)
        else:
            plan = switch_codex.dispatch(engine, "switch-plan", {"id": row["id"]})["plan"]
            consent = "now" if plan["idle"] else "idle"
            switch_codex.dispatch(engine, "switch", {"id": row["id"], "plan_id": plan["plan_id"], "consent": consent})
            if engine.inline and consent == "now":
                engine.runner.wait(30)
    except DeckError as exc:
        diagnostics.log("link.copy_resume_waits", code=exc.code, provider=row["provider"])
        return False
    return True


def _resumed(moves, app):
    store = moves.store
    with store.transaction():
        wanted = dict(store.meta("resume") or {})
        wanted.pop(app, None)
        store.set_meta(resume=wanted or None)


# ---- a join (§6.11, 2) ----

def copy_away(moves) -> list:
    """J1, after the secrets item and before P7's transaction: a `link-retired` with `copied` = the mark for each row
    with the mark that has a record; those an earlier try wrote are deleted first. Each is named by this copy and its
    row, so a try again writes the same ones. Answers [{"move", "provider", "identity", "fingerprint", "spent"}] of what
    it wrote, from which P7 writes J2; `spent` are the fingerprints of its older generations, for `ghost_of`."""
    state = _state(moves)
    if state is None:
        return []
    written = []
    for row in moves.rows.accounts():
        if row["provider"] not in APPS:
            continue
        name = _away_id(state, row["id"])
        moves.vault.remove(RETIRED + name)      # an earlier try's
        if not came_along(row):
            continue
        provider, key = row["provider"], row["id"]
        record = moves._record(key)
        fp = _fingerprint(provider, record)
        if fp is None:
            continue                            # no sign-in in it: nothing to put away
        spent = sorted({_fingerprint(provider, one) for one in moves.vault.older(key)} - {None, fp})
        moves._put_away(name, provider, row["identity"], record, copied=row["flags"][MARK])
        written.append({"move": name, "provider": provider, "identity": row["identity"], "fingerprint": fp,
                        "spent": spent})
    diagnostics.log("link.copy_away", count=len(written))
    return written


def _away_id(state, key):
    """The move id of J1's `link-retired` for row `key`: 32 hex, the same at each try on this copy."""
    return hashlib.sha256(f"accountdeck copy away {state.get('hw')} {state.get('at')} {key}".encode()).hexdigest()[:32]


def copy_gone(moves) -> None:
    """J3, after the ledger item and before the carrier opens; also the start's, when it was cut short. The record, the
    stash and the `link-epoch-` of each row with the mark go, and every `link-out-`, `link-in-`, `link-otk-` and
    `link-retired-` record of the copied link (those without `copied`); then the marks, in one commit. The rows stay
    `moved`: their sign-ins are put away (J1, J2). Never while `link_meta.copied` is there: J2 takes it away, so the
    folder is from before the decision, and this would delete every sign-in in it (§6.11)."""
    store, vault = moves.store, moves.vault
    if "copied" in store.all_meta():
        diagnostics.log("link.copy_gone_refused", lvl="error")
        return
    marked = [row for row in moves.rows.accounts() if row["provider"] in APPS and came_along(row)]
    for row in marked:
        for spare in (row["id"], STASH[row["provider"]] + row["id"], EPOCH + row["id"]):
            vault.remove(spare)
    for prefix in (OUT, IN, OTK):
        for name in _names(moves, prefix):
            vault.remove(prefix + name)
    for name in _names(moves, RETIRED):
        kept = moves._record(RETIRED + name)
        if not (isinstance(kept, dict) and kept.get("copied")):
            vault.remove(RETIRED + name)
    with store.transaction():
        for row in marked:
            store.update_account(row["id"], flags={k: v for k, v in (row["flags"] or {}).items() if k != MARK})
    diagnostics.log("link.copy_gone", rows=len(marked))


# ---- small things ----

def _names(moves, prefix):
    """The names after `prefix` of the vault's records of that kind: their current copies only."""
    return [name for name in moves._ids(prefix) if "." not in name]


def _other(moves):
    return (_state(moves) or {}).get("mac") or words.ANOTHER_MAC
