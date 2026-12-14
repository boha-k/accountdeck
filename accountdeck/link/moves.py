"""A sign-in moving between two Macs: lend, give back, deliver, put away (SPEC §6).

"Freeze, then send; take, then confirm" (§6.1). The giver writes the move `freezing`, renews the sign-in when a session
may remember it, keeps it as the vault record `link-out-<move id>` (§3.3), makes its own copy unusable for every build
(owner "moved", `vault.remove`; a live login is taken out before), and writes `sent`; only then does the move ride in
its ctl, sealed to the receiver's one-time key. The receiver writes `taking`, keeps what came as `link-in-<move id>`,
proves a Claude Code login with one renewal, puts it into the account's place, and then writes owner "v2", its link row
and `took` in one transaction; only then does it answer. The giver puts its copy back only on an authentic "declined":
silence is never an answer. A start undoes what it finds in `freezing` and goes on with the rest. A delivery is the
exception: it has no usable copy to go back to, so it carries on (§6.5).

Each durable step is vault record, database, ledger item, note, in this order (`_step`). Whatever touches a sign-in runs
on one thread (`_Queue`), one thing at a time, so no step here has to expect another move in its middle. The states and
their order are protocol.FIRST_STATES and NEXT_STATES, which LinkStore.add_move and set_move keep.

Reading the code: "here" is this Mac; `row` is an account's row in `accounts`, `link` its row in `link_accounts`, `key`
its id; an *app* is a provider whose sign-ins move. G0 to G7, R1 to R7 and B0 to B10 are the rows of the step tables in
SPEC §6.3 and §6.4, which also say what a crash at each of them leaves.
"""
from __future__ import annotations

import base64
from collections import deque
from contextlib import contextmanager, nullcontext
import os
import sqlite3
import threading

from .. import cli_auto, cli_policy, diagnostics, switch_codex
from ..accounts import default_label
from ..activity import read_registry
from ..cli_accounts import ON_THE_MOVE, REAUTH, login_ends, row_fields
from ..cli_locks import credential_locks
from ..cli_watch import TERMINAL_ENTRYPOINTS
from ..core import UNFINISHED, VAULT_SUFFIX, DeckError, FileTransaction, is_frozen
from ..platform.keychain import KeychainError
from ..procs import proc_start_matches
from ..providers import claude_cli as claude, codex
from ..providers.claude_cli import merge
from ..switch_cli import CLISwitch, CLITransaction, _undoing
from ..switching import context
from . import crypto, protocol

CLAUDE, CODEX = "claude_cli", "codex"
APPS = {CLAUDE: "Claude Code", CODEX: "Codex"}
OUT, IN, RETIRED, OTK, EPOCH = "link-out-", "link-in-", "link-retired-", "link-otk-", "link-epoch-"      # §3.3
STASH = {CLAUDE: "cli-stash-", CODEX: "codex-stash-"}        # a renewal whose answer isn't stored yet, if any came
CLAUDE_SESSIONS = ("claude_foreign", "claude_unknown", "claude_script")     # processes on the terminals' login (§6.10)
# An account that changes hands keeps nothing of the holding before.
NEW_HOLDING = {"keep": False, "recall": None, "back": None, "resume": False, "idle_s": 0.0}
BY_ITSELF = ("idle", "swap", "own")             # what nobody asked for: it waits for better times (§6.1, §6.2)
AT_ONCE = ("unreadable", "stale_epoch", "not_linked")       # after these a new move may follow right away (§6.2)
REFUSED = {"refused": "unusable", "foreign": "unusable", "unverified": "unverified"}       # `proof`: the answer
BEGIN_WITHIN, ANSWER_WITHIN = 2.0, 60.0         # how long a click waits for the move thread, and for its answer
QUIT_WITHIN = protocol.MOVE_TIMEOUT + 5
GO_IN_WITHIN = 120.0                            # a sign-in just borrowed goes into its app this long after it came
START_LOCKS = 3.0                               # how long a start waits for Claude Code's locks

STARTING = "AccountDeck on {me} is still starting. Try again in a moment."
COPIED = "First decide what {me} is to be: it was copied from another Mac."
LOCKED = "The keychain of {me} can’t be written right now, so no sign-in is moved."
READ_ONLY = "Another AccountDeck 2 is managing the sign-ins on {me}."
UPDATING = "AccountDeck on {me} is being updated. Try again in a minute."
RECOVERING = "An interrupted switch on {me} isn’t settled yet."
SWITCHING = "A switch is running on {me}. Try again in a minute."
RENEWING = "A renewal of this sign-in isn’t settled yet."
WINDOW = "A sign-in window of this account isn’t cleaned up yet."
UNHEARD = "{mac} hasn’t answered since AccountDeck started on {me}."
UNREAD = "{mac} hasn’t read the last answer about this account yet."
GHOST = "Claude Code on {me} went back to an old sign-in, which is being replaced."
READING = "This account is being read. Try again in a moment."
CHANGED = "This sign-in changed meanwhile. Try again."
CODEX_UNKNOWN = "AccountDeck can’t tell which account Codex on {me} uses."
NOT_LINKED = "This Mac isn’t linked to {me} any more."
VERSION = "AccountDeck on {me} and on {mac} are too far apart. Update both."
UNUSABLE = "{app} sign-ins from {me} didn’t work on this Mac."
REVIEW = "Review this Mac’s accounts first."
FULL = "{mac} already has a {app} account."
HAS_IT = "{mac} already has a sign-in of this account."
NO_ACCOUNT = "{me} has no such account any more."
BLOCKS = {"app": "Sign-ins of this app stay on their Mac.", "signin": "It needs a new sign-in.",
          "away": "Another Mac has it.", "held": "Codex sessions on {me} may still use it.",
          "on_hold": "Claude has put this account on hold.", "ending": "Its sign-in ends within 12 hours."}
IN_USE = {CLAUDE: "{me}’s terminals are using it.", CODEX: "Codex on {me} is using it."}
SESSION = {CLAUDE: "Claude Code is running on this Mac.", CODEX: "Codex is running on this Mac."}
NOT_HERE = "This Mac doesn’t have this account."
UNREACHED = "{main} can’t be reached right now."
SILENT = "Claude’s sign-in service isn’t answering. AccountDeck tries again in a few minutes."
UNCONFIRMED = "AccountDeck can’t confirm this sign-in yet."
SIGN_IN_FIRST = "It needs a new sign-in."
BUSY = "{me} is busy with another sign-in. Try again in a minute."
FAILED = "This sign-in could not be moved, so it stays where it was."
WAY = "Cancelled: your terminals get another account now."
# What the other Mac's answer means for the one who asked for a lend.
DECLINED = {"capacity": FULL, "unusable": "This sign-in didn’t work on {mac}.",
            "unverified": "{mac} could not check this sign-in with Claude just now.",
            "busy": "{mac} is busy with another change. Try again in a minute.", None: "{mac} didn’t take this sign-in."}


class _Wait(DeckError):
    """Nothing can be moved right now, and nothing was changed. `later`: only an answer is in the way that the other Mac
    hasn't read yet, or something else that takes a second."""

    def __init__(self, message, *, later=False):
        super().__init__(message, "busy")
        self.later = later


class _No(DeckError):
    """This account isn't moved, for a reason that time alone doesn't take away."""

    def __init__(self, message):
        super().__init__(message, "invalid")


def _fingerprint(provider, record):
    """The fingerprint of the sign-in in a vault record, or None when there is none in it."""
    if provider == CODEX:
        return codex.fingerprint(record)
    try:
        return claude.fingerprint((record or {}).get("credentials") or {})
    except DeckError:
        return None


def _whose(provider, record):
    """The account a record says it is of. What the provider says of it is another question (§6.3 R4b)."""
    if provider == CODEX:
        return codex.identity_key(record)
    named = (record.get("oauthAccount") or {}).get("accountUuid", record["identity"])
    return record["identity"] if named == record["identity"] else None


class _Job:
    def __init__(self, work):
        self.work, self.begun, self.answered = work, threading.Event(), threading.Event()
        self.answer = self.error = None

    def tell(self, answer):
        """What the one who asked hears. The first word counts; the work may go on for minutes after it."""
        if not self.answered.is_set():
            self.answer = answer
            self.answered.set()


class _Queue:
    """The thread `ad2-link-move` (§6.1): all that gives, takes or puts away a sign-in runs on it, one job after another,
    since a renewal inside a move can take minutes and no other lock may be held that long. It starts with the first job.
    With `engine.inline` there is no thread: the jobs run where they are added, in the same order."""

    def __init__(self, engine):
        self.engine, self.jobs, self.changed = engine, deque(), threading.Condition()
        self.thread = self.runs_on = None               # the thread, and the id of the one that runs a job now
        self.closed = False
        engine.closers.append(self.close)

    def add(self, work, *, wait=False):
        """Queues `work(tell)`. `wait`: the caller holds locks that it needs, so inline it runs at the next `run`."""
        job = _Job(work)
        with self.changed:
            if self.closed:
                job.tell(None)
                return job
            self.jobs.append(job)
            if self.thread is None and not self.engine.inline:
                self.thread = threading.Thread(target=self._loop, name="ad2-link-move", daemon=True)
                self.thread.start()
            self.changed.notify_all()
        if not wait:
            self.run()
        return job

    def ask(self, work, nothing):
        """What `work` tells first. `nothing`, with the work dropped, when the thread has no time for it."""
        if self.runs_on == threading.get_ident():       # asked by a job: it is this job's own step
            job = _Job(work)
            work(job.tell)
        else:
            job = self.add(work)
            if not self.engine.inline and not job.begun.wait(BEGIN_WITHIN):
                with self.changed:
                    if job in self.jobs:
                        self.jobs.remove(job)
                        return nothing
            job.answered.wait(0 if self.engine.inline else ANSWER_WITHIN)
        if job.answer is None and isinstance(job.error, DeckError):
            raise job.error
        return nothing if job.answer is None else job.answer

    def run(self):
        """Inline: runs what is queued, unless a job is at it already."""
        if not self.engine.inline or self.runs_on is not None:
            return
        while self._next():
            pass

    def close(self):
        """A quit (`Engine.closers`). What hasn't begun is not begun; a job that runs is waited for, so that an answer on
        its way is still stored. Its waits between two tries end with `engine.stopping`."""
        with self.changed:
            self.closed = True
            for job in self.jobs:
                job.tell(None)
            self.jobs.clear()
            self.changed.notify_all()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(QUIT_WITHIN)

    def _loop(self):
        while not self.closed:
            if not self._next():
                with self.changed:
                    if not self.jobs and not self.closed:
                        self.changed.wait()

    def _next(self):
        with self.changed:
            if not self.jobs:
                return False
            job = self.jobs.popleft()
        self.runs_on = threading.get_ident()
        job.begun.set()
        try:
            job.work(job.tell)
        except (DeckError, OSError, sqlite3.Error) as exc:
            job.error = exc
            diagnostics.log("link.move_failed", lvl="warning", code=getattr(exc, "code", None),
                            error_type=type(exc).__name__)
        except Exception as exc:          # a bug: what it left is a crash's, and settled like one
            job.error = exc
            diagnostics.log_exception("link.move_broke", exc)
            if self.engine.inline:
                raise
        finally:
            self.runs_on = None
            job.tell(None)
        return True


class Moves:
    """The moves of one LinkService (`service.store` is its LinkStore, `service.engine` the engine; what else it may
    use is listed on LinkService). A move never sends a note itself: after each durable step it calls
    `service.send_soon()`, and the ctl then takes `offered`, `answers` and the other parts below."""

    def __init__(self, service):
        self.service, self.store, self.engine = service, service.store, service.engine
        self.rows, self.vault, self.cli = self.engine.store, self.engine.vault, self.engine.cli
        self.queue = _Queue(self.engine)
        self.started = self.store.role() == "standalone"        # `recover` is through: only then a move starts
        self.why = {}                           # move id -> why it came to nothing, for the one who asked for it
        # What the newest fresh ctl of each Mac offers: {Mac: {move id: (app, identity)}}, the offers themselves, and
        # since when each is asked for here (awake seconds).
        self._lock, self._listed, self._offers, self._since = threading.Lock(), {}, {}, {}
        self._heard = {}                        # {Mac: its answers}, of which some may have to wait for a lock
        self._unwritten = {}                    # {removed Mac: {move id: epoch}}: answered "removed", never written down
        self._held_there = {}                   # {Mac: {(app, identity)}}: the sign-ins its own last ctl says it has
        self._key, self._key_lock = None, threading.Lock()      # `receive_key`
        self._silent = float("-inf")            # nothing of Claude Code starts by itself before (NO_ANSWER_PAUSE)
        self._haunted = None                    # the fingerprint of an old login that Claude Code holds (`ghost`)...
        self._laying = False                    # ... and its replacement is queued
        self._to_use = {}                       # account id -> {"until", "who", "asked"}: it goes into its app (R7)
        self._asked = {}                        # app -> who wanted the next borrowed account: "owner" or "link"
        self._again = {}                        # (Mac, account id) -> (until when, swap_for): a lend that goes out again
        self._went_idle = set()                 # the returns that nobody asked for, for the Main Mac's alert
        self._idle, self._ticked = {}, None     # §6.10
        self._codex_seen = False                # whom Codex here uses is known since this start (`_watch_codex`)
        self._passing = False                   # a `_pass` is queued
        self.engine.accounts.gone = lambda fp: self.store.ghost_of(CODEX, fp) is not None

    # ---- small things ----
    def _name(self, mac):
        """The display name of a Mac of this link."""
        if mac == self.store.meta("mac"):
            return self.service.name()
        peer = self.store.peer(mac) if mac else None
        return peer["name"] if peer else "The other Mac"

    def _say(self, text, *, mac=None, provider=None):
        return text.format(me=self.service.name(), mac=self._name(mac), app=APPS.get(provider), main=self._name(
            self.store.meta("main")))

    def _now(self):
        return self.engine.real_monotonic()

    def _record(self, name):
        """A vault record, or None when there is none or it can't be read; a locked keychain is raised."""
        if not self.vault.path(name).exists():
            return None
        try:
            return self.vault.get(name)
        except KeychainError:
            raise
        except DeckError:
            diagnostics.log("link.record_unreadable", lvl="warning", kind=name.rsplit("-", 1)[0])
            return None

    def _ids(self, prefix):
        """The ids (of a move or a key) that the vault has records of this kind for."""
        return [path.name.removesuffix(VAULT_SUFFIX).removeprefix(prefix)
                for path in self.vault.root.glob(prefix + "*" + VAULT_SUFFIX)]

    def epoch_of(self, row):
        """The epoch kept beside the sign-in of an account's row, or None (§6.1): the holding it belongs to."""
        key = row["id"]
        name, field = (EPOCH + key, "epoch") if row["provider"] == CODEX else (key, "link_epoch")
        return (self._record(name) or {}).get(field)

    def set_epoch(self, row, epoch):
        """Writes it there, before the transaction that gives the account this epoch here."""
        key = row["id"]
        if row["provider"] == CODEX:
            if self.vault.path(key).exists():
                self.vault.put(EPOCH + key, {"v": 1, "epoch": epoch})
            return
        with self.cli.key_lock(key):
            record = self._record(key)
            if record is not None and record.get("link_epoch") != epoch:
                self.vault.put(key, {**record, "link_epoch": epoch}, generation=False)

    def arriving(self, provider, record):
        """True when this very sign-in came from another Mac and isn't in its account's place yet (R4, R5): then an
        account without a row gets it back as "moved" only (Engine._readopt, §6.11)."""
        fp = _fingerprint(provider, record)
        return fp is not None and any(
            incoming is not None and (incoming["provider"], incoming["fingerprint"]) == (provider, fp)
            for incoming in (self._record(IN + name) for name in self._ids(IN)))

    # ---- one durable step (§6.1) ----
    @contextmanager
    def _step(self):
        """The caller's writes and the ledger's next number in one commit, then the ledger item and the barrier. When the
        keychain can't be written, the step stands and no note leaves this Mac until it can (`_settled`)."""
        with self.store.transaction():
            yield
            self.store.bump_ledger()
        self._raise()

    def _raise(self):
        try:
            self.service.raise_ledger()
        except (DeckError, OSError) as exc:
            diagnostics.log("link.ledger_waits", lvl="warning", code=getattr(exc, "code", None))

    def _settled(self):
        """The ledger item knows the last step. Before that nothing is deleted that the step has made spare."""
        return self.service.keyring.settled(self.store)

    def _changed(self):
        self.service.send_soon()
        self.engine.bump()

    # ---- locks (§6.1) ----
    @contextmanager
    def _account(self, key):
        """The scheduler's lock of one account, held through a whole give or take: nothing reads it meanwhile."""
        lock = self.engine.scheduler.account_lock(key)
        if not lock.acquire(timeout=self.engine.timings.lock_wait):
            raise _Wait(READING, later=True)
        try:
            yield
        finally:
            lock.release()

    @contextmanager
    def _record_lock(self, provider, key, *, look=False):
        """Claude Code: the mutex and then the key lock, as a switch takes them. Not while the provider is asked: whoever
        holds the mutex stops the tick. Codex needs no more than `_account`. `look`: `_live` comes next, so what it has
        to ask the provider is asked before."""
        if provider == CODEX:
            yield
            return
        if look:
            self.cli._prefetch_owner()
        with self.cli.mutex, self.cli.key_lock(key):
            yield

    def _claude_locks(self, timeout=None):
        store = self.cli.adapter.store
        return credential_locks(self.cli.paths, timeout=timeout or self.cli.lock_timeout,
                                storage_write=store.storage_lock)

    # ---- what stands in the way ----
    def _may_move(self, provider, identity, *, peer, move=None):
        """The "never" conditions of §6.1, for both sides: raises _Wait, with the reason, while no move of this account
        may start or be taken here. `peer` is the other Mac, `move` the id of the move that is asked about."""
        engine, row = self.engine, self.rows.find(provider, identity)

        def wait(text, mac=None, **how):
            raise _Wait(self._say(text, mac=mac), **how)
        if not self.started or engine.stopping.is_set():
            wait(STARTING, later=True)
        if self.service.keyring.copied(self.store):
            wait(COPIED)
        if not self._settled():
            wait(LOCKED)
        if engine.read_only or provider == CLAUDE and self.cli.adapter.readonly_reason:
            wait(READ_ONLY)
        updates = getattr(engine, "updates", None)
        if updates is not None and updates._updating():
            wait(UPDATING)
        if engine.recovery:
            wait(RECOVERING)
        if engine.runner.busy and ((job := engine.runner.pending()) is None or job["provider"] in (None, provider)):
            wait(SWITCHING)
        if row is not None:
            if self.vault.path(STASH[provider] + row["id"]).exists():
                wait(RENEWING)
            try:
                engine.resets.check_remove(row)         # the outcome of a limit reset is not known
            except DeckError as exc:
                raise _Wait(str(exc)) from None
        if self._window(provider, identity):
            wait(WINDOW)
        if not self.service.fresh(peer):
            wait(UNHEARD, peer)
        other = self.store.open_move(provider, identity)
        if other is not None and other["id"] != move:
            raise _Wait(ON_THE_MOVE, later=True)
        for mac, listed in list(self._listed.items()):      # put back now, this Mac would answer that move anew (A12)
            if any(who == (provider, identity) and name != move for name, who in listed.items()):
                wait(UNREAD, mac, later=True)

    def _window(self, provider, identity):
        """A sign-in window that brought a login of this account isn't cleaned up, so the same one is still in it."""
        if provider == CLAUDE:
            return self.cli.window(identity)
        flow = (self.engine.login or {}).get("_flow")
        return getattr(flow, "saved", None) == identity

    def _in_use(self, provider, machine=None):
        """What may be using the sign-in that this app has on this Mac (§6.10), as a text for its owner, or None. What
        can't be read counts. `machine`: the tick's observation, else one is made now."""
        procs = self.engine.procs
        try:
            if provider == CODEX:
                return SESSION[CODEX] if self._codex_running(machine) else None
            if machine is not None:
                kinds, registry = machine.kinds, machine.registry
            else:
                kinds, registry = procs.classify(procs.snapshot()), read_registry(self.engine.paths)
            if any(kinds.get(kind) for kind in CLAUDE_SESSIONS) or any(
                    self._on_the_terminals_login(pid, entry) for pid, entry in registry.items()):
                return SESSION[CLAUDE]
        except (DeckError, OSError) as exc:
            diagnostics.log("link.sessions_unknown", lvl="warning", code=getattr(exc, "code", None))
            return SESSION[provider]
        return None

    def _codex_running(self, machine=None):
        """The Codex processes and daemons that may have this Mac's Codex login in memory."""
        if machine is None:
            consumers, daemons, _found = switch_codex.processes(context(self.engine))
        else:
            consumers = machine.consumers
            daemons = [one for one in machine.kinds.get("codex_daemon", ()) if not self.engine.procs.codex_elsewhere(one)]
        return [*consumers, *daemons]

    def _on_the_terminals_login(self, pid, entry):
        """A row of Claude Code's own list of sessions: it runs, and not inside Claude Desktop, which has its own."""
        started, says = self.engine.procs.creation_time(pid), entry.get("procStart")
        if started is None or says and not proc_start_matches(started, says):
            return False                        # it has ended, and at most its number is in use again
        return entry.get("entrypoint") is None or entry["entrypoint"] in TERMINAL_ENTRYPOINTS

    def _live(self, provider):
        """(who is signed in to the app on this Mac now, the fingerprint of that login), once it is saved as far as it
        has to be. Claude Code: the caller has the mutex. Raises while it can't be told."""
        engine = self.engine
        if provider == CLAUDE:
            identity = self.cli.mirror()
            if self._haunted is not None:
                raise _Wait(self._say(GHOST), later=True)
            return identity, self.cli.live_fingerprint()
        engine.sense_active(only=CODEX)
        if not engine.identity_known[CODEX]:
            raise _Wait(self._say(CODEX_UNKNOWN))
        identity = engine.active_identity[CODEX]
        return identity, codex.fingerprint(engine.providers[CODEX].current()) if identity else None

    def silent(self, provider):
        """Claude left a move here without an answer a few minutes ago: nothing of Claude Code starts by itself (§6.1).
        What the owner asks for goes on."""
        return provider == CLAUDE and self._now() < self._silent

    def _no_answer(self):
        self._silent = self._now() + protocol.NO_ANSWER_PAUSE

    def _rest(self, provider, identity, fp):
        """How long this sign-in stays here before it leaves by itself again (§6.2): 10 minutes after a try that came to
        nothing, then 20, 40, at most 60. A few answers let it try again at once, but only so often in a row."""
        tries = []
        for move in reversed(self.store.moves()):
            if (move["side"], move["provider"], move["identity"]) != ("giver", provider, identity) or (
                    move["kind"] == "retire"):
                continue
            if move["state"] not in ("returned", "aborted") or move["fingerprint"] != fp:
                break
            if move["state"] == "returned" or move["reason"] not in (None, "busy"):     # else it never got that far
                tries.append(move)
        free = sum(move["reason"] in AT_ONCE for move in tries)
        count = len(tries) - min(free, protocol.UNREADABLE_TRIES - 1)
        if count <= 0:
            return 0.0
        pause = min(protocol.RETURN_RETRY * 2 ** min(count - 1, 8), protocol.RETURN_RETRY_MAX)
        return max(0.0, min(pause, tries[0]["closed"] + pause - self.engine.clock()))       # whatever the clock says

    # ---- a give: what lend and give back share (§6.3, §6.4) ----
    def _begin(self, kind, row, receiver, *, swap_for=None, main_id=None):
        """G1, B2: the move is on record, and the account is nobody else's to touch (CLIAccounts.moving)."""
        provider, identity, key = row["provider"], row["identity"], row["id"]
        me, link = self.store.meta("mac"), self.store.account(provider, identity)
        fp = _fingerprint(provider, self.vault.get(key))
        epoch = 0
        if link is None and self._in_item(provider, identity) is not None:
            # At 0 an older copy of this folder would count as today's (§3.4).
            epoch = self.store.next_epoch()
            self.set_epoch(row, epoch)
        with self.store.transaction():
            if link is None:
                self.store.set_account(provider, identity, main_id=main_id, holder=me, status="held", epoch=epoch)
            move = os.urandom(16).hex()
            self.store.add_move(move, kind=kind, provider=provider, identity=identity, giver=me, receiver=receiver,
                                epoch=self.store.next_epoch(), side="giver", state="freezing", main_id=main_id,
                                fingerprint=fp, spent=self._older(provider, key, fp), swap_for=swap_for)
        self.engine.bump()
        return self.store.move(move)

    def _in_item(self, provider, identity):
        """The epoch at which the ledger item has this account, here or elsewhere, or None."""
        ledger, ref = self.service.keyring.load_ledger(), protocol.account_ref(provider, identity)
        mark = ledger and (ledger.out.get(ref) or ledger.held.get(ref))
        return mark.epoch if mark else None

    def _older(self, provider, key, fp):
        """The fingerprints of the logins this record had before. Ordinary renewals used them up."""
        found = dict.fromkeys(_fingerprint(provider, record) for record in self.vault.older(key))
        return [one for one in found if one not in (None, fp)]

    def _seal(self, move, key):
        """Renews a login that a session here may remember, and with that uses up whatever it remembers (§6.1 rule 1).
        It can take minutes, so the caller holds no lock but the account's. Returns the move as it is then."""
        if move["provider"] == CODEX or not self.cli.touched(record := self.vault.get(key)):
            return move
        self.store.note_move(move["id"], spent=record["fingerprint"])
        try:
            record = self.cli.renew_now(key)
        except DeckError as exc:
            if exc.outcome == "no_answer":
                self._no_answer()
            raise
        return self.store.note_move(move["id"], fingerprint=record["fingerprint"])

    def _send(self, move, key):
        """G2 to G5, B7 to B9. The caller has the locks and has looked once more. First this Mac's copy can't be used by
        any build any more; only then the sign-in may leave."""
        provider, name = move["provider"], OUT + move["id"]
        out = {"v": 1, "move": move["id"], "record": self.vault.get(key), "rebuilt": False, **{part: move[part] for part in (
            "kind", "provider", "identity", "main_id", "receiver", "epoch", "fingerprint", "spent", "swap_for")}}
        if provider == CODEX:
            out["link_epoch"] = self.epoch_of(self.rows.account(key))       # Claude Code's is in the record
        self.vault.put(name, out)
        self.rows.update(key, owner="moved")
        for spare in (key, STASH[provider] + key, EPOCH + key):
            self.vault.remove(spare)
        with self._step():
            self.store.set_move(move["id"], "sent")
        diagnostics.log("link.sent", kind=move["kind"], move=protocol.short_ref("mv", move["id"]),
                        acct=diagnostics.account_ref(key))
        self._changed()

    def _put_back(self, provider, key, out):
        """The sign-in of a `link-out` into its account's place again; the row is still frozen then."""
        if out.get("link_epoch") is not None:
            self.vault.put(EPOCH + key, {"v": 1, "epoch": out["link_epoch"]})
        self.vault.put(key, out["record"], generation=False)

    def _undo(self, move, reason=None, why=None, *, locks=None):
        """The only way back from `freezing` (§6.3, §6.4): nothing was sent, so nothing else can have the sign-in. What
        can't be done now leaves the move `freezing`, and `_pass` tries again."""
        provider, identity, out = move["provider"], move["identity"], self._record(OUT + move["id"])
        row = self.rows.find(provider, identity)
        if row is not None:
            key = row["id"]
            with self._account(key), self._record_lock(provider, key):
                self._settle_clear(move, locks)
                if out is not None and not self.vault.path(key).exists():       # one that is there may be newer
                    self._put_back(provider, key, out)
                with self.store.transaction():
                    self.store.update_account(key, owner="v2")
                    self.store.set_move(move["id"], "aborted", reason=reason)
        else:
            self.store.set_move(move["id"], "aborted", reason=reason)
        self.vault.remove(OUT + move["id"])
        if why:
            self.why[move["id"]] = why
        diagnostics.log("link.aborted", kind=move["kind"], move=protocol.short_ref("mv", move["id"]), reason=reason)
        self._changed()

    def _failed(self, move, exc):
        """A give that can't go on: undone, with what the one who asked for it hears."""
        outcome = getattr(exc, "outcome", None)
        reason = ("unusable" if outcome == "refused" else "unverified" if outcome is not None else
                  "busy" if isinstance(exc, (_Wait, _No)) else "aborted")
        self._undo(move, reason, str(exc) if isinstance(exc, DeckError) else FAILED)

    # ---- the live login of an account that goes back (§6.4 B3 to B5) ----
    def _clear(self, move, check):
        """Takes the login of the move's account out of its app. The caller holds its locks and has looked that no
        session runs; when one shows up, or anything fails, the login goes back at once."""
        provider = move["provider"]
        if provider == CLAUDE:
            tx = CLITransaction(self.cli)
        else:
            tx = FileTransaction(self.vault, self.engine.roots())
            tx.doc.update(provider=CODEX, purpose="link")
        tx.doc["link_move"] = move["id"]
        try:
            if provider == CLAUDE:
                tx.clear_account()              # the name first: without a login beside it, it would ask for a sign-in
                check()
                self.cli.adapter.store.clear(tx)
                check()
            else:
                tx.write(self.engine.providers[CODEX].codex_home / "auth.json", None)
            if used := self._in_use(provider):
                raise _Wait(used)
            tx.commit()
        except Exception:
            if self.vault.path(tx.key).exists():
                self._roll_back(tx)
            raise
        self._cleared(move, tx.key)

    def _cleared(self, move, name):
        """The login is out. `resume` first: should the move come to nothing, it goes back into the app (§6.4)."""
        provider, identity = move["provider"], move["identity"]
        self.store.set_account(provider, identity, resume=True)
        self.vault.remove(name)
        if provider == CLAUDE:
            self.cli._note_live(None, None)
        self.engine.active_identity[provider], self.engine.identity_known[provider] = None, True

    def _roll_back(self, tx):
        """Puts the login back that `_clear` took out. The app has another one by now: that is an answer too (N17), and
        the login it had stays saved here."""
        try:
            tx.rollback()
        except DeckError as exc:
            if exc.code != "recovery":
                raise
            tx.doc["status"] = "kept"
            tx.save()
        self.vault.remove(tx.key)

    def _clearing(self, move_id=None):
        """[(name, record)]: the transactions of `_clear` that are still there, or those of one move."""
        found = []
        for name in self._ids("transaction-"):
            doc = self._record("transaction-" + name)
            if doc is not None and doc.get("link_move") and move_id in (None, doc["link_move"]):
                found.append(("transaction-" + name, doc))
        return found

    def _settle_clear(self, move, locks=None):
        """What a crash left of `_clear`: an unfinished one is put back under the same locks, of a finished one only the
        rest is done. The caller has the account's locks."""
        left = self._clearing(move["id"])
        for name, doc in left:
            if doc["status"] not in UNFINISHED:
                if doc["status"] == "complete":
                    self._cleared(move, name)
                self.vault.remove(name)
            elif move["provider"] == CLAUDE:
                tx = CLITransaction(self.cli, name)
                tx.doc = doc
                with self._claude_locks(locks):
                    self._roll_back(tx)
            else:
                if used := self._in_use(CODEX):
                    raise _Wait(used)
                self._roll_back(FileTransaction.load(self.vault, self.engine.roots(), name))
        if left:
            self.engine.recovery = self.engine._scan_recovery()

    def unsettled(self, provider):
        """A return was cut short while the app's login was out: no switch of it starts before that is put right."""
        return any((move["provider"], move["state"]) == (provider, "freezing") for move in self.store.moves(
            open_only=True)) and any(doc.get("provider") == provider and doc["status"] in UNFINISHED
                                     for _name, doc in self._clearing())

    # ---- lend (§6.3, the Main Mac) ----
    def lend(self, peer, request):
        """The Main Mac lends to Linked Mac `peer` for its link-borrow request {"provider", "account"?, "swap_for"?,
        "again"?}. Both name accounts by the Main Mac's row ids: `account` is the one chosen, else this Mac picks one
        (§7.2); `swap_for` is the one it replaces. {"move": <id>} as soon as the move is on record, {"refused": <text>},
        or {"later": True} when only an unread answer or another move is in the way: then the request is to be asked
        again. What became of the move says `lend_result`."""
        provider, swap_for = request["provider"], request.get("swap_for")
        try:
            if request.get("again"):
                self.try_again(peer, provider)
            if (known := self._lent_already(peer, provider, request.get("account"))) is not None:
                return {"move": known}
            key = self._choose(peer, request)
        except _Wait as wait:
            return {"later": True} if wait.later else {"refused": str(wait)}
        except DeckError as exc:
            return {"refused": str(exc)}
        return self.queue.ask(lambda tell: self._lend(peer, key, swap_for, tell), {"later": True})

    def lend_result(self, move_id):
        """What a link-borrow comes to (§5.3): None while that is open, {"move": <id>} once the sign-in is sent, and
        {"refused": <text>} when it stays here after all."""
        move = self.store.move(move_id)
        if move is None or move["state"] == "aborted":
            return {"refused": self.why.get(move_id, FAILED)}
        return None if move["state"] == "freezing" else {"move": move_id}

    def try_again(self, peer, provider):
        """Try Again: the mark that sign-ins of this app didn't work between these two Macs goes (§7.2)."""
        marks = dict((self.store.peer(peer) or {"info": {}})["info"].get("unusable") or {})
        if marks.pop(provider, None) is not None:
            self.store.note_peer(peer, unusable=marks or None)
            self.engine.bump()

    def _lent_already(self, peer, provider, key):
        """A request that comes again finds its move under way."""
        for move in self.store.moves(open_only=True, peer=peer):
            if (move["side"], move["kind"], move["provider"]) == ("giver", "lend", provider) and key in (
                    None, move["main_id"]):
                return move["id"]
        return None

    def _choose(self, peer, request):
        """G0: the id of the account for this request. Raises in the words of the Mac that asks."""
        provider, key, swap_for = request["provider"], request.get("account"), request.get("swap_for")
        if provider not in APPS:
            raise _No(BLOCKS["app"])
        self._may_borrow(peer, provider, swap_for)
        if key is None:
            settings, now = self.engine.prefs.public(), self.engine.clock()
            has = {row["id"] for row in self.rows.accounts() if self._has(peer, row["provider"], row["identity"])}
            key, why = cli_policy.lend_pick(provider, self.engine.snapshot()["accounts"], settings, now,
                                            held=self.codex_held(), has=has, no_answer=self.silent(provider))
            if key is None:
                raise _No(cli_policy.LEND_WHY[why].format(main=self.service.name()))
        row = self.rows.account(key)
        if row is None or row["provider"] != provider:
            raise _No(self._say(NO_ACCOUNT))
        self._lendable(row)
        self._may_move(provider, row["identity"], peer=peer)
        return key

    def _may_borrow(self, peer, provider, swap_for, move=None):
        """What has to be so on the side of the Mac that asks: it is linked, and has room (§7.2)."""
        known = self.store.peer(peer)
        if self.store.role() != "main" or self.store.meta("status") not in (None, "active") or (
                known is None or known["removed"] is not None):
            raise _No(self._say(NOT_LINKED))
        if protocol.common_version((protocol.PV_MIN, protocol.PV_MAX), (known["pv_min"], known["pv_max"])) is None:
            raise _No(self._say(VERSION, mac=peer))
        if provider in (known["info"].get("unusable") or {}):
            raise _No(self._say(UNUSABLE, provider=provider))
        if known["info"].get("review"):
            raise _No(REVIEW)
        lent = [link for link in self.store.accounts() if (link["provider"], link["holder"], link["status"]) == (
            provider, peer, "lent")]
        coming = [one for one in self.store.moves(open_only=True, peer=peer) if (one["provider"], one["side"]) == (
            provider, "giver") and one["id"] != move]
        if len(lent) + len(coming) >= (2 if any(link["main_id"] == swap_for for link in lent) else 1):
            coming_back = self._listed.get(peer, {}).values()
            raise _Wait(self._say(FULL, mac=peer, provider=provider), later=any(
                (link["provider"], link["identity"]) in coming_back for link in lent))

    def _has(self, mac, provider, identity):
        """That Mac's own last ctl says it has a sign-in of this account."""
        return (provider, identity) in self._held_there.get(mac, ())

    def _lendable(self, row):
        """§7.2: whether this account can be lent at all, by its row and its record as they are now."""
        provider, flags, key = row["provider"], row["flags"], row["id"]
        block = cli_policy.lend_block(
            {"id": key, "provider": provider, "owner": row["owner"], "health": flags.get("health", "ok"),
             "active": self.engine.active_identity.get(provider) == row["identity"],
             "switchable": bool(flags.get("restorable", True)), "credential": {"state": row["credential_state"]},
             "login_ends_at": login_ends(flags) if provider == CLAUDE else None},
            self.engine.clock(), held=self.codex_held())
        if block is None and not self.vault.path(key).exists():
            block = "signin"
        if block is not None:
            raise _No(self._say(IN_USE[provider] if block == "in_use" else BLOCKS[block]))

    def _may_lend(self, peer, key, swap_for, move=None):
        """Every check of G0 again, with the locks and after a look at who is signed in here now."""
        row = self.rows.account(key)
        if row is None:
            raise _No(self._say(NO_ACCOUNT))
        provider, identity = row["provider"], row["identity"]
        live, fp = self._live(provider)
        if provider == CODEX:
            self._watch_codex()
        ours = {_fingerprint(provider, self.vault.get(key)), *(move["spent"] if move else ())}
        if live == identity or fp is not None and fp in ours:
            raise _No(self._say(IN_USE[provider]))
        name = move and move["id"]
        self._may_borrow(peer, provider, swap_for, name)
        if self._has(peer, provider, identity):
            raise _No(self._say(HAS_IT, mac=peer))
        self._lendable(row)
        self._may_move(provider, identity, peer=peer, move=name)
        return row

    def _lend(self, peer, key, swap_for, tell):
        """G1 to G5."""
        move, provider = None, self.rows.account(key)["provider"]
        try:
            with self._account(key):
                with self._record_lock(provider, key, look=True):
                    row = self._may_lend(peer, key, swap_for)
                    move = self._begin("lend", row, peer, swap_for=swap_for, main_id=key)
                    tell({"move": move["id"]})
                    self._may_lend(peer, key, swap_for, move)
                move = self._seal(move, key)
                with self._record_lock(provider, key, look=True):
                    self._may_lend(peer, key, swap_for, move)
                    self._unchanged(move, key)
                    self._send(move, key)
        except Exception as exc:
            if move is not None:
                self._failed(move, exc)
            elif isinstance(exc, _Wait) and exc.later:
                tell({"later": True})
            elif isinstance(exc, DeckError):
                tell({"refused": str(exc)})
            if not isinstance(exc, DeckError):
                raise

    def _unchanged(self, move, key):
        """The one more look after a Seal (§6.1): the record is the one that the move is about."""
        if _fingerprint(move["provider"], self.vault.get(key)) != move["fingerprint"]:
            raise _Wait(CHANGED)

    def _lend_again(self):
        """A lend that the other Mac couldn't open, or that came with an old epoch, goes out again by itself, with a new
        id and to another key, UNREADABLE_TRIES times in a row at most (§6.2)."""
        for (peer, key), (until, swap_for) in list(self._again.items()):
            row, tried = self.rows.account(key), []
            for move in reversed(self.store.moves(peer=peer)):
                if (move["kind"], move["main_id"]) == ("lend", key):
                    if move["state"] != "returned" or move["reason"] not in AT_ONCE:
                        break
                    tried.append(move["otk"])
            if row is None or self._now() > until or len(tried) >= protocol.UNREADABLE_TRIES:
                del self._again[peer, key]
            elif (self.store.peer(peer)["otk"] or {}).get("id") not in (None, *tried):
                del self._again[peer, key]
                self._lend(peer, key, swap_for, lambda _answer: None)

    # ---- give back (§6.4, a Linked Mac) ----
    def give_back(self, provider, identity, *, reason):
        """A Linked Mac gives an account to the Main Mac. `reason` says what started it: "manual", "idle", "recall",
        "swap", "unlink", or "own" for a sign-in that did not come by a move (§7.4). {"move": <id>}, {"waiting":
        <text>} while a session uses it, say (the wish stays in the link row's `back`), or {"refused": <text>}."""
        answer = self.queue.ask(lambda tell: self._give_back(provider, identity, reason, tell), None)
        return self._wish(provider, identity, reason, self._say(BUSY)) if answer is None else answer

    def _wish(self, provider, identity, reason, why):
        """It can't go now: the wish is kept, and each pass tries it."""
        if reason not in ("idle", "recall") and self.store.account(provider, identity) is not None:
            self.store.set_account(provider, identity, back=reason)
            self.engine.bump()
        return {"waiting": why}

    def _may_return(self, row, reason, move=None):
        """B0: what has to be so before an account goes back, but for the sessions."""
        provider, identity, main = row["provider"], row["identity"], self.store.meta("main")
        if reason != "manual" and not self.service.reachable():
            raise _Wait(self._say(UNREACHED))
        if reason in BY_ITSELF:
            if self.silent(provider):
                raise _Wait(SILENT)
            if provider in ((self.store.peer(main) or {"info": {}})["info"].get("unusable") or {}):
                raise _Wait(UNCONFIRMED)
        self._may_move(provider, identity, peer=main, move=move and move["id"])
        record = self.vault.get(row["id"])
        if provider == CODEX:
            if row["credential_state"] == "reauth_required":
                raise _Wait(SIGN_IN_FIRST)
            return record
        if record["health"] != "ok":
            raise _Wait(BLOCKS["on_hold"] if record["health"] == "on_hold" else SIGN_IN_FIRST)
        if self.cli.clock() < self.cli.quiet["until"]:
            raise _Wait(SILENT)
        if record.get("verified") != record["fingerprint"]:
            raise _Wait(UNCONFIRMED)
        return record

    def _give_back(self, provider, identity, reason, tell):
        """B0 to B9."""
        me, main = self.store.meta("mac"), self.store.meta("main")
        row, link = self.rows.find(provider, identity), self.store.account(provider, identity)
        known, move = self.store.open_move(provider, identity), None
        if known is not None and (known["side"], known["state"]) == ("giver", "sent"):
            tell({"move": known["id"]})
            return
        if self.store.role() != "linked" or row is None or is_frozen(row) or link is None or link["holder"] != me:
            tell({"refused": NOT_HERE})
            return
        key = row["id"]
        try:
            with self._account(key):
                if provider == CLAUDE:
                    self._confirm(key)
                self._may_return(row, reason)
                with self._record_lock(provider, key, look=True):
                    live, fp = self._live(provider)
                    row = self.rows.account(key)
                    live = live == identity
                    if live and provider == CODEX:
                        fp = self._save_codex(key)
                    record = self._may_return(row, reason)
                    if not live and fp is not None and fp == _fingerprint(provider, record):
                        raise _Wait(CHANGED)            # in use under another account's name
                    with self._claude_locks() if live and provider == CLAUDE else nullcontext(lambda: None) as check:
                        if live or provider == CODEX:
                            self._unused(provider, record, live)
                        move = self._begin("return", row, main, main_id=link["main_id"])
                        tell({"move": move["id"]})
                        if live:
                            self._clear(move, check)
                if live and provider == CLAUDE:
                    self.engine.bump()
                move = self._seal(move, key)
                with self._record_lock(provider, key, look=True):
                    self._look_again(move, row, reason)
                    if reason == "idle":
                        self._went_idle.add(move["id"])
                    self._send(move, key)
        except Exception as exc:
            if move is not None:
                self._failed(move, exc)
            elif isinstance(exc, DeckError):
                tell(self._wish(provider, identity, reason, str(exc)))
            if not isinstance(exc, DeckError):
                raise

    def _confirm(self, key):
        """A login that came while Claude couldn't say whose it is, is asked about again: only a confirmed one leaves."""
        record = self._record(key)
        if record is not None and record.get("credentials") and record.get("verified") != record.get("fingerprint"):
            self.cli.confirmed(key, record)

    def _unused(self, provider, record, live):
        """B2: no session runs, and the app still has the login that is saved. Codex reads its login only when it starts,
        so any Codex on this Mac may have it in memory, whoever is signed in now."""
        if used := self._in_use(provider):
            raise _Wait(used)
        if live and provider == CLAUDE and self.cli.live_fingerprint() != record["fingerprint"]:
            raise _Wait(CHANGED)

    def _look_again(self, move, row, reason):
        """B7: the account is as the steps before left it."""
        provider, identity = row["provider"], row["identity"]
        live, fp = self._live(provider)
        record = self._may_return(self.rows.account(row["id"]), reason, move)
        if live == identity or fp is not None and fp in (_fingerprint(provider, record), *move["spent"]):
            raise _Wait(CHANGED)
        if provider == CODEX and (used := self._in_use(provider)):
            raise _Wait(used)
        self._unchanged(move, row["id"])

    def _save_codex(self, key):
        """What Codex has in auth.json is the one in use, and it is about to be deleted there: so it is what is saved,
        also when the saved one looks newer. Returns its fingerprint."""
        adapter = self.engine.providers[CODEX]
        login = adapter.current()
        self.engine.accounts.capture(CODEX)
        stored = self.vault.get(key)
        if codex.fingerprint(stored) != codex.fingerprint(login):
            self.vault.put_guarded(key, login, "live", codex.identity_key, codex.freshness, previous=stored)
        if codex.fingerprint(self.vault.get(key)) != codex.fingerprint(login):
            raise _Wait(CHANGED)
        return codex.fingerprint(login)

    # ---- the answer to a give (G7, G7′, B10) ----
    def on_answers(self, peer, answers):
        """The answers in a ctl from `peer`: "took" closes the move, "declined" brings this Mac's copy back."""
        self._heard[peer] = {answer["id"]: answer for answer in answers}
        self.queue.add(lambda _tell: self._hear(peer))

    def _hear(self, peer):
        """One that can't be closed now, as a lock is taken, is closed at the next pass."""
        for answer in list(self._heard.get(peer, {}).values()):
            move = self.store.move(answer["id"])
            if move is not None and (move["side"], move["state"], move["receiver"]) == ("giver", "sent", peer):
                self._try(self._close, move, answer["outcome"], answer["reason"])

    def _close(self, move, outcome, reason):
        """An answer changes the account only while its row is still frozen and at the move's epoch or a lower one: else
        something newer was decided about it meanwhile, and only the move closes (§6.1)."""
        provider, identity = move["provider"], move["identity"]
        row = self.rows.find(provider, identity)
        key = row and row["id"]
        with self._account(key) if key else nullcontext(), (
                self._record_lock(provider, key) if key else nullcontext()):
            row, link = self.rows.find(provider, identity), self.store.account(provider, identity)
            ours = row is not None and is_frozen(row) and (link is None or link["epoch"] <= move["epoch"])
            out = self._record(OUT + move["id"]) if ours and outcome != "took" else None
            if out is not None:
                self._put_back(provider, key, out)
            with self._step():
                if ours and outcome == "took":
                    self.store.set_account(provider, identity, holder=move["receiver"], epoch=move["epoch"],
                                           status="lent" if move["kind"] == "lend" else "held", **NEW_HOLDING)
                elif out is not None:
                    self.store.update_account(key, owner="v2")
                elif ours:                      # its `link-out` is damaged: nobody has this sign-in any more
                    self.store.set_account(provider, identity, holder=None, status="signin")
                self.store.set_move(move["id"], "took" if outcome == "took" else "returned", reason=reason)
        move = self.store.move(move["id"])
        diagnostics.log("link.closed", kind=move["kind"], move=protocol.short_ref("mv", move["id"]),
                        state=move["state"], reason=reason)
        self._drop_sent(move)
        self._changed()
        if outcome == "took":
            self.try_again(move["receiver"], provider)          # what works clears the mark (§7.2)
        elif out is not None:
            self._react(move, reason, key)

    def _drop_sent(self, move):
        """What a closed give leaves to delete, once the ledger item knows how it ended. After "took" that is also every
        finished switch's record with a login of the account. The `link-out` goes last: while it is there, a start does
        this again."""
        if not self._settled():
            return
        if move["state"] == "took":
            for name in self._ids("transaction-"):
                doc = self._record("transaction-" + name)
                if doc is None or doc["status"] in UNFINISHED or doc.get("provider") != move["provider"]:
                    continue
                before = (doc.get("oauth_change") or {}).get("before") or {}
                if move["identity"] in (codex.Codex.put_back(doc) if move["provider"] == CODEX else
                                        {before.get("accountUuid")}):
                    self.vault.remove("transaction-" + name)
        self.vault.remove(OUT + move["id"])

    def _react(self, move, reason, key):
        """What a "declined" leads to when the sign-in is back in its place here (§6.2)."""
        provider, identity, peer = move["provider"], move["identity"], move["receiver"]
        if move["kind"] == "lend":
            self.why[move["id"]] = self._say(DECLINED.get(reason, DECLINED[None]), mac=peer, provider=provider)
            if reason in ("unreadable", "stale_epoch"):
                self._again[peer, key] = self._now() + GO_IN_WITHIN, move["swap_for"]
        elif (self.store.account(provider, identity) or {}).get("back") == "manual":
            self.store.set_account(provider, identity, back=None)       # the owner asks again when they still want it
        if reason == "unusable" and provider == CLAUDE:
            self._whose_fault(move, key)

    def _whose_fault(self, move, key):
        """Claude refused the sign-in on the other Mac. It is asked here once, with the copy that came back: refused here
        too, it is dead, the account asks for a new one, and nobody is blamed. When it works here, sign-ins of this app
        don't work over there, and none is sent there by itself until the owner says Try Again (§7.2)."""
        with self._account(key):
            try:
                self.cli.renew_now(key)
            except DeckError as exc:
                if exc.outcome == "no_answer":
                    self._no_answer()
                if exc.outcome != "unchanged":
                    return
        provider, peer = move["provider"], move["receiver"]
        marks = self.store.peer(peer)["info"].get("unusable") or {}
        if provider not in marks:
            self.store.note_peer(peer, unusable={**marks, provider: self.engine.clock()})
            self.service.alert("unusable", account=key, giver=self.service.name(), mac=self._name(peer),
                               label=self.rows.account(key)["label"], provider=provider)
        self._changed()

    # ---- a take (§6.3, R1 to R7) ----
    def on_moves(self, peer, moves):
        """The moves in a ctl from `peer`: each new id is decided once; a known one changes nothing. For a removed Mac
        too, which is only told that it was removed."""
        with self._lock:
            now, before = self._now(), self._listed.get(peer, {})
            self._listed[peer] = {move["id"]: (move["provider"], move["identity"]) for move in moves}
            for name in before:
                if name not in self._listed[peer]:
                    self._offers.pop(name, None)
                    self._since.pop(name, None)
                    self._unwritten.get(peer, {}).pop(name, None)
            for move in moves:
                self._offers[move["id"]] = {**move, "giver": peer}
                self._since.setdefault(move["id"], now)
        self.queue.add(lambda _tell: self._consider(peer))

    def _consider(self, peer):
        listed = dict(self._listed.get(peer, {}))
        for name in listed:
            if (offer := self._offers.get(name)) is not None and offer["giver"] == peer:
                self._try(self._decide, peer, offer)
        for move in self.store.moves(open_only=True, peer=peer):
            if move["state"] == "taking" and move["id"] not in listed and not self.vault.path(IN + move["id"]).exists():
                self._try(self._decline, move, "forgotten")         # its giver doesn't offer it any more

    def _decide(self, peer, offer):
        """R1 and R2. While this Mac can't decide, it gives no answer, for DECIDE_WITHIN at most. It has no copy of the
        sign-in then, so "busy" is always safe."""
        name, provider, identity = offer["id"], offer["provider"], offer["identity"]
        move = self.store.move(name)
        if move is None:
            reason = self._refuses(peer, offer)
            if reason == "removed":             # M3: its notes make no row (§0A A18 point 2); every start answers anew
                if name not in self._unwritten.setdefault(peer, {}):
                    self._unwritten[peer][name] = offer["epoch"]
                    self._changed()
                return
            if reason is None:
                try:
                    self._may_move(provider, identity, peer=peer, move=name)
                    if not is_frozen(row := self.rows.find(provider, identity)) and row is not None:
                        raise _Wait(CHANGED)    # step 4 puts this Mac's own away first (§6.4)
                except _Wait:
                    if self._now() - self._since.get(name, self._now()) < protocol.DECIDE_WITHIN:
                        return
                    reason = "busy"
            fields = dict(kind=offer["kind"], provider=provider, identity=identity, giver=peer, side="receiver",
                          receiver=self.store.meta("mac"), epoch=offer["epoch"], main_id=offer["main_id"],
                          fingerprint=offer["fingerprint"], otk=offer["otk"], swap_for=offer["swap_for"])
            if reason is not None:
                with self._step():
                    self.store.add_move(name, state="declined", reason=reason, **fields)
                diagnostics.log("link.declined", kind=offer["kind"], move=protocol.short_ref("mv", name), reason=reason)
                self._changed()
                return
            self.store.add_move(name, state="taking", **fields)
            move = self.store.move(name)
            self.engine.bump()
        if (move["state"], move["giver"]) == ("taking", peer):
            self._take(move)

    def _refuses(self, peer, offer):
        """The reason why this Mac won't take the move, whatever happens, or None (R1)."""
        provider, identity, known = offer["provider"], offer["identity"], self.store.peer(peer)
        if known["removed"] is not None:
            return "removed"
        if self.store.meta("status") not in (None, "active") or self.store.role() != (
                "linked" if offer["kind"] == "lend" else "main"):
            return "not_linked"
        link, mark = self.store.account(provider, identity), self._in_item(provider, identity)
        if offer["epoch"] <= max(link["epoch"] if link else -1, -1 if mark is None else mark):
            return "stale_epoch"
        if offer["kind"] == "lend":
            here = [one for one in self.store.accounts() if one["provider"] == provider and one["status"] == "held"
                    and one["holder"] == self.store.meta("mac") and not is_frozen(self.rows.find(provider, one["identity"]))]
            taking = [move for move in self.store.moves(open_only=True, peer=peer) if (
                move["provider"], move["state"]) == (provider, "taking")]
            room = 2 if any(one["main_id"] == offer["swap_for"] for one in here) else 1
            row = self.rows.find(provider, identity)
            if len(here) + len(taking) >= room or row is not None and not is_frozen(row):
                return "capacity"
        return None

    def _take(self, move):
        """R3 to R5, from wherever a crash or a lock left it."""
        name = IN + move["id"]
        incoming = self._record(name)
        if incoming is None:
            offer = self._offers.get(move["id"])
            if offer is None:
                return                          # after a start: the giver's next ctl brings it again
            incoming = self._open(move, offer)
            if incoming is None:
                self._decline(move, "unreadable")
                return
            if move["provider"] == CODEX and (codex.token_state(incoming["record"], self.engine.clock()).remaining or 0) > (
                    codex.LONGEST_ACCESS):
                self._decline(move, "unusable")         # its access token says it lasts longer than any (A18 point 3)
                return
            self.vault.put(name, incoming)
        if move["provider"] == CLAUDE and incoming["proof"] in (None, "sent"):
            incoming = self._prove(name, incoming)
        if incoming is not None and incoming["proof"] not in REFUSED:
            incoming = self._ask_whose(name, incoming)
        if incoming is None:
            return
        if incoming["proof"] in REFUSED:
            self._decline(move, REFUSED[incoming["proof"]])
            if incoming["proof"] == "foreign":
                row = self.rows.find(move["provider"], move["identity"])
                self.service.alert("wrong_account", account=row and row["id"], mac=self._name(move["giver"]),
                                   label=row["label"] if row else self._label(move["provider"], incoming["record"]))
            return
        self._place(move, incoming)

    def _open(self, move, offer):
        """R3: the sign-in of the newest offer as a `link-in`, or None when it can't be opened, or isn't what the note says
        it is. After a restart the giver may have sealed the same one anew, to a newer key."""
        provider = offer["provider"]
        key = self._record(OTK + offer["otk"])
        try:
            signin = crypto.open_signin(base64.b64decode(offer["sealed"]), otk_id=offer["otk"],
                                        otk_private=base64.b64decode(key["private"]), move_id=move["id"],
                                        giver=move["giver"], receiver=move["receiver"], epoch=move["epoch"])
            record = signin["record"]
            same = (signin["provider"], signin["identity"], _whose(provider, record)) == (
                provider, move["identity"], move["identity"]) and (
                _fingerprint(provider, record) == signin["fingerprint"] == move["fingerprint"] is not None)
        except (crypto.LinkCryptoError, KeyError, TypeError, ValueError, AttributeError):
            same = False
        if not same:
            diagnostics.log("link.unreadable", lvl="warning", move=protocol.short_ref("mv", move["id"]), key=key is not None)
            return None
        if move["otk"] != offer["otk"]:
            self.store.note_move(move["id"], otk=offer["otk"])
        if provider == CLAUDE:                  # these say something about the Mac it comes from
            record = {part: value for part, value in record.items() if part not in (
                "verified", "touched", "signed_in", "link_epoch", "link_move", "refresh_attempt")}
        return {"v": 1, "move": move["id"], "record": record, "proof": None, **{part: move[part] for part in (
            "kind", "provider", "identity", "main_id", "giver", "epoch", "fingerprint", "swap_for")}}

    def _prove(self, name, incoming):
        """R4b, does it work? One renewal decides, and what it says is on record before anything follows from it. None
        while nothing could be asked. A `link-in` that was asked about before a crash is asked about once more: only then
        does no answer mean that the account needs a new sign-in."""
        again = incoming["proof"] == "sent"
        if again and incoming["record"].get("health") == "needs_signin":
            return incoming                     # that was asked, and no answer came
        if not again:
            incoming = {**incoming, "proof": "sent"}
            self.vault.put(name, incoming)
        try:
            record = self.cli.prove(incoming["record"])
            incoming = {**incoming, "record": record, "fingerprint": record["fingerprint"], "proof": "renewed"}
        except DeckError as exc:
            if exc.outcome == "no_answer":
                self._no_answer()
            elif again and exc.outcome in ("unsent", "not_asked") and self._now() - self._since.setdefault(
                    name, self._now()) < protocol.NO_ANSWER_PAUSE:
                return None                     # it never left this Mac, so there will be a better moment to ask
            if again or exc.outcome == "no_answer":
                incoming = {**incoming, "record": {**incoming["record"], "health": "needs_signin"}}
            else:
                incoming = {**incoming, "proof": "refused" if exc.outcome == "refused" else "unverified"}
        self.vault.put(name, incoming)
        return incoming

    def _ask_whose(self, name, incoming):
        """R4b, whose is it? A sign-in of another account is not taken. Without an answer it is taken unconfirmed, and
        Claude Code gets it only once Claude has confirmed it (CLIAccounts.verified)."""
        provider, record, identity = incoming["provider"], incoming["record"], incoming["identity"]
        if provider == CLAUDE:
            if incoming["proof"] != "renewed":
                return incoming
            found = self.cli.owner(record["credentials"])
            if found == identity:
                return {**incoming, "record": {**record, "verified": record["fingerprint"]}}
            foreign = found is not None
        else:
            try:
                reading = self.engine.providers[CODEX].usage(record, mode="read_only")
            except (DeckError, OSError):        # Codex isn't installed here, say: no answer
                return incoming
            kind, left = getattr(reading.error, "kind", None), codex.token_state(record, self.engine.clock()).remaining
            if kind in codex.REFUSED_LOOK and left is not None and left > codex.HOUR:
                incoming = {**incoming, "proof": "refused"}     # not believed on its word (A18 point 3)
                self.vault.put(name, incoming)
                return incoming
            foreign = kind == "identity"
        if foreign:
            incoming = {**incoming, "proof": "foreign"}
            self.vault.put(name, incoming)
        return incoming

    def _label(self, provider, record):
        """What an account is called that this Mac has had no row for."""
        if provider == CLAUDE:
            return record.get("label") or record.get("email") or APPS[provider]
        return default_label(codex.Codex.identity(record)["email"], provider)

    def _place(self, move, incoming):
        """R5: first the sign-in is in its account's place while no build can use it, as the row is frozen; then one
        commit makes it usable, names this Mac as its holder, and says `took`."""
        provider, identity, record = move["provider"], move["identity"], dict(incoming["record"])
        known = self.rows.find(provider, identity) or {}
        says = codex.Codex.identity(record) if provider == CODEX else {**record, "org": record.get("organizationUuid")}
        key = self.rows.save_account(provider, identity, self._label(provider, record), owner="moved", **{
            part: says.get(part) or known.get(part) or "" for part in ("email", "plan", "org")})
        with self._account(key), self._record_lock(provider, key):
            row = self.rows.account(key)
            if not is_frozen(row):
                raise _Wait(CHANGED)
            for spare in (key, STASH[provider] + key):      # out of date: the row was frozen
                self.vault.remove(spare)
            flags, digest = dict(row["flags"]), None
            if provider == CODEX:
                for part in ("codex_live", "codex_users", "refresh_attempt", "refresh_failures", "error_since"):
                    flags.pop(part, None)
                self.vault.put(EPOCH + key, {"v": 1, "epoch": move["epoch"]})
                self.vault.put_guarded(key, record, "live", codex.identity_key, codex.freshness)
                fields = {"flags": {**flags, "restorable": True}, "credential_state": "fresh", "error": None,
                          "error_code": None, "expires_at": codex.token_state(record, 0).exp}
            else:
                record.update(label=row["label"], excluded=bool(flags.get("excluded")), link_move=move["id"],
                              link_epoch=move["epoch"], health=record.get("health") or "ok")
                digest = self.vault.put(key, record)
                fields = row_fields(flags, record)
                if record["health"] == "needs_signin":
                    fields.update(error=REAUTH, error_code="reauth_required")
            if _fingerprint(provider, self.vault.get(key)) != incoming["fingerprint"]:
                raise DeckError("The sign-in that came from another Mac could not be stored.", "vault")
            main_id = move["main_id"] if self.store.role() == "linked" else key
            with self._step():
                self.store.update_account(key, owner="v2", **fields)
                self.store.set_account(provider, identity, main_id=main_id, holder=move["receiver"], status="held",
                                       epoch=move["epoch"], **NEW_HOLDING)
                self.store.set_move(move["id"], "took")
            if digest is not None:
                self.rows.record_generation(key, digest, source="link", health=record["health"])
        diagnostics.log("link.took", kind=move["kind"], move=protocol.short_ref("mv", move["id"]),
                        acct=diagnostics.account_ref(key))
        self._drop_taken(move)
        self._idle.pop((provider, identity), None)
        self.try_again(move["giver"], provider)                 # what works clears the mark (§7.2)
        if move["kind"] == "lend" and (provider == CODEX or record["health"] == "ok"):
            who = "swap" if move["swap_for"] else self._asked.pop(provider, "owner")
            self._to_use[key] = {"until": self._now() + GO_IN_WITHIN, "who": who, "asked": False}
        elif (self._offers.get(move["id"]) or {}).get("idle"):
            self.service.alert("went_back", account=key, label=self.rows.account(key)["label"], provider=provider,
                               main=self.service.name(), mac=self._name(move["giver"]),
                               minutes=self.engine.prefs.get("link_return_minutes"))
        self._changed()
        self._use()

    def _drop_taken(self, move):
        """The `link-in` goes once the step behind it is on the disk (§6.1), and a key that was used once is replaced."""
        with self._key_lock:
            if self._key is not None and self._key["id"] == move["otk"]:
                self._key = None
        self._since.pop(IN + move["id"], None)
        if self._settled():
            self.vault.remove(IN + move["id"])

    def _decline(self, move, reason):
        """Nothing usable was stored, or the `link-in` says why not. Written down before it is answered."""
        with self._step():
            self.store.set_move(move["id"], "declined", reason=reason)
        diagnostics.log("link.declined", kind=move["kind"], move=protocol.short_ref("mv", move["id"]), reason=reason)
        self._drop_taken(move)
        self._changed()

    # ---- a borrowed sign-in goes into its app (R7), one that came back too (`resume`, §6.4) ----
    def asked(self, provider, *, by_itself):
        """A link-borrow goes out from this Mac: the owner chose the account, or auto-borrow did."""
        self._asked[provider] = "link" if by_itself else "owner"

    def _use(self):
        """Gives a sign-in that was just borrowed to its app, with the ordinary switch. Asked for once: when that fails,
        the account stays here, and its owner sees why."""
        for key, wish in list(self._to_use.items()):
            row = self.rows.account(key)
            if row is None or is_frozen(row) or self._now() > wish["until"]:
                del self._to_use[key]
                continue
            if not wish["asked"] and self._go_in(row, "manual" if wish["who"] == "owner" else "link"):
                wish["asked"] = True
            if self.engine.active_identity.get(row["provider"]) == row["identity"]:
                del self._to_use[key]
                window = "took_one" if wish["who"] == "link" else "moved_here"
                about = {} if window == "took_one" else {"minutes": self.engine.prefs.get("link_return_minutes")}
                if wish["who"] != "swap":
                    self.service.alert(window, account=key, me=self.service.name(), label=row["label"],
                                       main=self._name(self.store.meta("main")), **about)

    def _resume(self):
        """A return that took the login out of its app came to nothing: the login goes back in, unless another one is
        there by now."""
        for link in self.store.accounts():
            provider, row = link["provider"], self.rows.find(link["provider"], link["identity"])
            if not link["resume"] or row is None or not self.engine.identity_known.get(provider):
                continue
            if self.engine.active_identity.get(provider) is None and not is_frozen(row) and (
                    self.store.open_move(provider, link["identity"]) is None and row["credential_state"] !=
                    "reauth_required" and row["flags"].get("health", "ok") == "ok"):
                self._go_in(row, "link")
            if self.engine.active_identity.get(provider) is not None:     # that switch, or any other login
                self.store.set_account(provider, link["identity"], resume=False)

    def _go_in(self, row, kind):
        """Submits the switch to this account. False when it has to be tried again: something else runs."""
        engine, provider = self.engine, row["provider"]
        if engine.runner.busy:
            if engine.runner.yields() and provider == CLAUDE:       # it only waits for sessions to end: it makes way
                cli_auto._make_way(engine, "link", f"Your terminals get {row['label']} now.", WAY)
            return False
        if engine.recovery or provider == CODEX and kind == "link" and self._in_use(CODEX):
            return False
        try:
            if provider == CLAUDE:
                engine.submit(CLISwitch(engine, row["id"], kind=kind, reason=f"{row['label']} is on this Mac now."))
                if engine.inline:
                    engine.runner.wait(30)
            else:
                plan = switch_codex.dispatch(engine, "switch-plan", {"id": row["id"]})["plan"]
                consent = "now" if plan["idle"] else "idle"
                switch_codex.dispatch(engine, "switch", {"id": row["id"], "plan_id": plan["plan_id"], "consent": consent})
                if engine.inline and consent == "now":
                    engine.runner.wait(30)
        except DeckError as exc:
            diagnostics.log("link.switch_waits", code=exc.code, provider=provider)
            return False
        return True

    # ---- the 30 minutes (§6.10), and what goes back by itself ----
    def _count_idle(self, machine):
        """How long no session has used each borrowed account: awake time only, a session sets it to 0, and one that its
        app doesn't use counts as unused."""
        now, me = self._now(), self.store.meta("mac")
        step = 0.0 if self._ticked is None else min(max(now - self._ticked, 0.0), protocol.IDLE_STEP_MAX)
        self._ticked, used = now, {}
        if machine is None or not machine.taken:
            return                              # nobody could look: no time is added, and none is taken away
        for link in self.store.accounts():
            who = provider, identity = link["provider"], link["identity"]
            if link["holder"] != me or link["status"] != "held" or is_frozen(self.rows.find(*who)):
                self._idle.pop(who, None)
                continue
            if self.engine.active_identity.get(provider) == identity and used.setdefault(
                    provider, self._in_use(provider, machine)):
                idle = 0.0
            else:
                idle = self._idle.get(who, link["idle_s"] or 0.0) + step
            self._idle[who] = idle
            if abs(idle - (link["idle_s"] or 0.0)) >= protocol.IDLE_SAVE_EVERY or not idle and link["idle_s"]:
                self.store.set_account(provider, identity, idle_s=idle)

    def _returns(self):
        """A Linked Mac gives back what its owner or a swap asked for, and what has been idle long enough."""
        me, limit = self.store.meta("mac"), self.engine.prefs.get("link_return_minutes") * 60
        for link in self.store.accounts():
            provider, identity = link["provider"], link["identity"]
            row = self.rows.find(provider, identity)
            if link["holder"] != me or row is None or is_frozen(row) or self.store.open_move(provider, identity):
                continue
            reason = link["back"] or ("idle" if link["status"] == "held" and not link["keep"]
                                      and self._idle.get((provider, identity), link["idle_s"] or 0.0) >= limit else None)
            if reason is None or reason != "manual" and self._rest(provider, identity, _fingerprint(
                    provider, self._record(row["id"]))):
                continue
            self._try(self._give_back, provider, identity, reason, lambda _answer: None)

    # ---- an old login that a session wrote back (§6.1 rule 3) ----
    def ghost(self, live):
        """Claude Code holds the login `live`, or one under another account's name or none at all. True when this Mac gave
        it away, used it up or put it away: then nothing is saved of it, and it is replaced by the login of the account
        that Claude Code is to use here, or taken out. False, changing nothing, for any other: a new one."""
        if not self.cli.ghost(live["fingerprint"]):
            return False
        self._haunted = live["fingerprint"]
        if not self._laying:
            self._laying = True
            self.queue.add(lambda _tell: self._lay_ghost(), wait=True)      # the caller has the mutex
        return True

    def _lay_ghost(self):
        """Replaces it, with no question to Claude and nothing saved. A switch that runs, or one that was cut short, comes
        first; then the next look at Claude Code finds it again."""
        self._laying = False
        engine, cli, fp = self.engine, self.cli, self._haunted
        if fp is None or not engine.owns_login or cli.adapter.readonly_reason or (
                engine.recovery or engine.runner.busy or self.unsettled(CLAUDE)):
            return
        with cli.mutex:
            row = self._next_login()
            with cli.key_lock(row["id"]) if row else nullcontext():
                record = self.vault.get(row["id"]) if row else None
                store, tx = cli.adapter.store, CLITransaction(cli)
                with _undoing(cli, tx), self._claude_locks() as check:
                    found = store.read(missing=True)
                    if _fingerprint(CLAUDE, {"credentials": found}) != fp:
                        self._haunted = None    # the session, or the owner, has replaced it
                        return
                    if row is None:
                        tx.clear_account()
                        check()
                        store.clear(tx)
                    else:
                        cli._handed_over(row["id"], record["fingerprint"])
                        check()
                        # The name last: without it nobody files the login, and it is replaced again.
                        tx.write_login(merge(record["credentials"], found))
                        tx.write_account(record.get("oauthAccount") or {"accountUuid": record["identity"],
                                         "emailAddress": record["email"], "organizationUuid": record["organizationUuid"]})
                    tx.commit()
                self.vault.remove(tx.key)
            self._haunted = None
            if row is None:
                cli._note_live(None, None)
            else:
                cli._note_live(row["id"], record["fingerprint"])
            engine.active_identity[CLAUDE], engine.identity_known[CLAUDE] = row and row["identity"], True
        identity = self.store.ghost_of(CLAUDE, fp)
        old, link = self.rows.find(CLAUDE, identity), self.store.account(CLAUDE, identity)
        holder = link and link["holder"]
        diagnostics.log("link.ghost", acct=diagnostics.account_ref(old["id"]) if old else None, replaced=row is not None)
        self.service.alert("ghost", account=old and old["id"], label=old["label"] if old else "", provider=CLAUDE,
                           mac=self.service.name(), uses=row and row["label"],
                           holder=self._name(holder) if holder not in (None, self.store.meta("mac")) else None)
        engine.bump()

    def _next_login(self):
        """The account whose saved login Claude Code gets in a ghost's place: the one it had last, else on a Linked Mac
        the one held here, and on any other Mac the auto-switch's next, or the first in its order that works. Its login
        must be known to be its own."""
        keys = [self.cli._live[0]] if self.cli._live else []
        if self.store.role() == "linked":
            me = self.store.meta("mac")
            keys += [row["id"] for link in self.store.accounts() if link["provider"] == CLAUDE and link["holder"] == me
                     and (row := self.rows.find(CLAUDE, link["identity"]))]
        else:
            order = sorted(cli_auto.decision(self.engine)["next_up"], key=lambda one: one["skip"] is not None)
            keys += [one["id"] for one in order if not self.rows.account(one["id"])["flags"].get("excluded")]
        for key in keys:
            row = self.rows.account(key) if key else None
            record = self._record(key) if row and not is_frozen(row) else None
            if record and record.get("health") == "ok" and record.get("credentials") and (
                    record.get("verified") == record["fingerprint"]) and not self.cli.moving(row["identity"]):
                return row
        return None

    # ---- which Codex may still have a sign-in in memory (§6.10, the Main Mac) ----
    def _watch_codex(self, machine=None):
        """Codex reads its login when it starts. The account in auth.json has the mark `codex_live`. When another one is
        there that no switch of AccountDeck put there (`codex login` in a terminal), any Codex that runs now may still
        use the one before: those processes are noted with it, and until the last has ended it isn't lent. One that
        started while AccountDeck didn't look, or before this link, may use any account, so it is noted with each.
        No time of day is asked: `codex_seen` says which ran at the last look."""
        engine, group = self.engine, self.store.meta("group")
        if not engine.identity_known[CODEX] or machine is not None and not machine.taken:
            return
        if engine.runner.busy and (engine.runner.pending() or {"provider": CODEX})["provider"] == CODEX:
            return                              # a switch: `codex_switched`, and its end says who is signed in
        running = [[one.pid, one.ctime] for one in self._codex_running(machine)]
        with self.store.transaction():
            seen = self.store.meta("codex_seen")
            unseen = [] if self._codex_seen else [one for one in running if one not in (seen or ())]
            for row in self.rows.accounts():
                if row["provider"] != CODEX or is_frozen(row):
                    continue
                flags, live = dict(row["flags"]), row["identity"] == engine.active_identity[CODEX]
                users = [one for one in flags.pop("codex_users", None) or () if self._runs(*one)]
                marked = flags.pop("codex_live", None) == group
                if live:
                    flags["codex_live"] = group
                else:
                    users += [one for one in (running if marked else unseen) if one not in users]
                if users:
                    flags["codex_users"] = users
                if flags != row["flags"]:
                    self.store.update_account(row["id"], flags=flags)
            if running != seen:
                self.store.set_meta(codex_seen=running)
        self._codex_seen = True

    def _runs(self, pid, started):
        """That very process; one whose start can't be read may be it."""
        found = self.engine.procs.creation_time(pid)
        return found is not None and (not found or found == started)

    def codex_held(self):
        """The ids of the Codex accounts here that a running Codex may have in memory."""
        rows = [row for row in self.rows.accounts() if row["provider"] == CODEX]
        return {row["id"] for row in rows if not self._codex_seen or any(
            self._runs(*one) for one in row["flags"].get("codex_users") or ())}

    def codex_switched(self, identity):
        """AccountDeck's own switch gave Codex this account, and it does that only once no Codex runs: nothing has the
        account before in memory."""
        if self.store.role() != "main":
            return
        with self.store.transaction():
            for row in self.rows.accounts():
                if row["provider"] == CODEX and not is_frozen(row):
                    flags = {name: value for name, value in row["flags"].items() if name not in ("codex_live", "codex_users")}
                    if row["identity"] == identity:
                        flags["codex_live"] = self.store.meta("group")
                    if flags != row["flags"]:
                        self.store.update_account(row["id"], flags=flags)
            self.store.set_meta(codex_seen=[])

    # ---- the parts of a ctl (§4.5) ----
    def receive_key(self):
        """This Mac's current one-time receive key {"id", "pub"} for its ctl's `otk` and the welcome's (§4.4), its private
        half the vault record `link-otk-<id>`. The next one is made once a move used it. Also called while a code is
        confirmed, outside any transaction."""
        with self._key_lock:
            if self._key is None:
                used = {move["otk"] for move in self.store.moves() if move["side"] == "receiver"
                        and (move["state"] == "took" or move["reason"] == "unreadable")}
                known = [(record["made"], name, record["pub"]) for name in self._ids(OTK)
                         if (record := self._record(OTK + name)) is not None and name not in used]
                if known:
                    _made, name, public = max(known)
                else:
                    name, private, public = crypto.new_otk()
                    public = base64.b64encode(public).decode()
                    self.vault.put(OTK + name, {"v": 1, "private": base64.b64encode(private).decode(), "pub": public,
                                                "made": self.engine.clock()})
                self._key = {"id": name, "pub": public}
            return dict(self._key)

    def _drop_keys(self):
        """Receive keys that were used go, once every Mac had the time to hear of the newer one, and none of their moves
        is open or offered."""
        with self._key_lock:
            current = self._key and self._key["id"]
        made = (self._record(OTK + current) or {}).get("made") if current else None
        if made is None or 0 <= self.engine.clock() - made < protocol.DECIDE_WITHIN:
            return
        needed = {current, *(move["otk"] for move in self.store.moves(open_only=True)),
                  *(offer["otk"] for offer in list(self._offers.values()))}
        for name in self._ids(OTK):
            if name not in needed:
                self.vault.remove(OTK + name)

    def offered(self, peer):
        """This Mac's moves to `peer` without an answer, as ctl.moves items (protocol.MOVE), each sealed to `peer`'s latest
        one-time key. A locked keychain is raised: a ctl that leaves a move out would say that it is over."""
        known, items = self.store.peer(peer), []
        key = known and known["removed"] is None and known["otk"]
        for move in self.store.moves(open_only=True, peer=peer) if key else ():
            if (move["side"], move["state"], move["receiver"]) != ("giver", "sent", peer):
                continue
            out = self._record(OUT + move["id"])
            if out is None:
                diagnostics.log("link.out_missing", lvl="error", move=protocol.short_ref("mv", move["id"]))
                continue
            provider, record = move["provider"], out["record"]
            if move["otk"] != key["id"]:
                self.store.note_move(move["id"], otk=key["id"])
            ends = claude.login_end(record["credentials"]) if provider == CLAUDE else None
            sealed = crypto.seal_signin(
                {"provider": provider, "identity": move["identity"], "record": record, "fingerprint": move["fingerprint"],
                 "login_ends_at": ends}, otk_id=key["id"], otk_pub=base64.b64decode(key["pub"]), move_id=move["id"],
                giver=move["giver"], receiver=peer, epoch=move["epoch"])
            items.append({"otk": key["id"], "sealed": base64.b64encode(sealed).decode(),
                          **{part: move[part] for part in ("id", "kind", "provider", "identity", "main_id", "epoch",
                                                           "swap_for", "fingerprint")},
                          **({"idle": True} if move["id"] in self._went_idle else {})})
        return items[:protocol.MOVES_MAX]

    def answers(self, peer):
        """This Mac's decisions on `peer`'s moves, as ctl.answers items (protocol.ANSWER), until `peer`'s moves no longer
        list them. Before its first fresh ctl since this start nobody knows which it lists: the newest ones."""
        decided = [move for move in self.store.moves(peer=peer) if (move["side"], move["giver"]) == ("receiver", peer)
                   and move["state"] in ("took", "declined")]
        listed = self._listed.get(peer)
        chosen = decided[-protocol.MOVES_MAX:] if listed is None else [move for move in decided if move["id"] in listed]
        removed = [{"id": name, "outcome": "declined", "epoch": epoch, "reason": "removed"} for name, epoch in
                   self._unwritten.get(peer, {}).items() if listed is None or name in listed]
        return [{"id": move["id"], "outcome": move["state"], "epoch": move["epoch"],
                 "reason": move["reason"] if move["state"] == "declined" else None} for move in chosen] + removed

    def _works(self, row):
        """This Mac's own sign-in of the account works, as far as it knows."""
        return row is not None and not is_frozen(row) and row["credential_state"] != "reauth_required" and (
            row["flags"].get("health", "ok") != "needs_signin")

    def holdings(self):
        """A Linked Mac: what it holds, as ctl.holdings items (protocol.HOLDING), by its rows. An account whose move is
        still `freezing` is one of them, since nothing was sent."""
        items, me = [], self.store.meta("mac")
        for link in self.store.accounts():
            provider, identity = link["provider"], link["identity"]
            row, move = self.rows.find(provider, identity), self.store.open_move(provider, identity)
            if link["holder"] != me or link["status"] not in protocol.HOLDING_STATUSES or row is None or (
                    move["state"] != "freezing" if move else is_frozen(row)):
                continue
            about = {part: row[part] or None for part in ("email", "plan", "org")} if link["status"] == "adopted" else {}
            items.append({
                "provider": provider, "identity": identity, "main_id": link["main_id"], "epoch": link["epoch"],
                "status": link["status"], "keep": link["keep"], "idle_s": self._idle.get((provider, identity), link["idle_s"] or 0.0),
                "login_ends_at": login_ends(row["flags"]) if provider == CLAUDE else None,
                "health": row["flags"].get("health", "ok") if self._works(row) else "needs_signin",
                **({"label": row["label"] or APPS[provider], **about} if about else {})})
        return items

    def accounts_for(self, peer):
        """The Main Mac: who has each account with a link row, as ctl.accounts items (protocol.ACCOUNT_STATE). Nobody is
        named while a move of it is open, as a "took" may be on its way (§6.11), and this Mac names itself only while its
        own sign-in works."""
        items, me = [], self.store.meta("mac")
        for link in self.store.accounts():
            provider, identity, holder, status = link["provider"], link["identity"], link["holder"], link["status"]
            move = self.store.open_move(provider, identity)
            if move is not None and move["kind"] != "retire":
                holder, status = None, "moving"
            elif status not in protocol.DECK_STATUSES:
                continue
            elif holder == me and not self._works(self.rows.find(provider, identity)):
                holder, status = None, "signin"
            items.append({"ref": protocol.account_ref(provider, identity), "holder": holder, "epoch": link["epoch"],
                          "status": status})
        return items

    def recalls(self, peer):
        """The Main Mac: what it asks `peer` to give back, as ctl.recall items (protocol.RECALL, §6.7)."""
        return [{"main_id": link["main_id"], "provider": link["provider"], "identity": link["identity"],
                 "at": link["recall"]} for link in self.store.accounts()
                if link["holder"] == peer and link["recall"] is not None and link["main_id"]]

    # ---- what a ctl brought (§4.3 step 8) ----
    # The service calls these after the transaction that accepted the note, in the order on_answers, on_moves, then
    # on_holdings or on_accounts and on_recall: a take is several durable steps of its own, and what a crash leaves
    # undone comes again with the next ctl, which lists every open move and answer.
    def on_holdings(self, peer, holdings):
        """The Main Mac: what Linked Mac `peer` says it holds."""
        self._held_there[peer] = {(one["provider"], one["identity"]) for one in holdings}

    def on_accounts(self, accounts):
        """A Linked Mac: who has each account, as the Main Mac says. Step 4: the highest epoch wins (§6.11)."""

    def on_recall(self, recall):
        """A Linked Mac: what the Main Mac asks for. Step 4 (§6.7)."""

    # ---- each tick ----
    def tick(self, now, machine):
        """Once per engine tick: counts the idle time, and queues one `_pass`. `machine` is the tick's observation of the
        processes."""
        self._count_idle(machine)
        if not self._passing:
            self._passing = True
            self.queue.add(lambda _tell: self._pass(machine))

    def _pass(self, machine):
        """Whatever may have to be done, or done again: each part on its own, so that one that fails doesn't stop the
        others, and all of it cheap when there is nothing to do."""
        self._passing = False
        linked = self.store.role() != "standalone"
        if not self.started or self.engine.stopping.is_set():
            return
        if linked and not self._settled():
            self._raise()
            if not self._settled():
                return                          # the keychain is locked: no note leaves, and nothing is deleted
            self._changed()
        self._try(self._leftovers)
        if self._haunted is not None:
            self._try(self._lay_ghost)
        if not linked:
            return
        for move in self.store.moves(open_only=True):
            if (move["side"], move["state"]) == ("giver", "freezing") and move["kind"] in ("lend", "return"):
                self._try(self._undo, move)     # only one that was cut short is still there
            elif move["state"] == "taking":
                self._try(self._take, move)
        for peer in self.store.peers(removed=True):
            self._try(self._hear, peer["mac"])
            if peer["mac"] in self._listed:
                self._try(self._consider, peer["mac"])
        if self.store.role() == "main":
            self._try(self._watch_codex, machine)
            self._try(self._lend_again)
        else:
            self._try(self._returns)
            self._try(self._use)
            self._try(self._resume)
        self._try(self._drop_keys)

    def _try(self, work, *args):
        """One part of a longer job. What fails is logged and left for the next pass."""
        try:
            return work(*args)
        except (DeckError, OSError, sqlite3.Error) as exc:
            if not isinstance(exc, _Wait):
                diagnostics.log("link.part_failed", lvl="warning", part=work.__name__, code=getattr(exc, "code", None),
                                error_type=type(exc).__name__)
            return None

    def _leftovers(self):
        """What a crash after a move's last word left in the vault."""
        for prefix, drop in ((OUT, self._drop_sent), (IN, self._drop_taken)):
            for name in self._ids(prefix):
                move = self.store.move(name)
                if move is not None and move["closed"] is not None:
                    drop(move)

    # ---- a start (§6.11) ----
    def recover(self):
        """The open moves at a start, before any account is settled, read or used, and before any note: each lend and
        return that was cut short in `freezing` is undone. What needs the provider, or can take long, is left for the
        first pass, as nothing here can use those sign-ins before. A locked keychain is raised, and the start waits."""
        for move in self.store.moves(open_only=True):
            if (move["side"], move["state"]) == ("giver", "freezing") and move["kind"] in ("lend", "return"):
                try:
                    self._undo(move, locks=START_LOCKS)
                except KeychainError:
                    raise
                except (DeckError, OSError, sqlite3.Error) as exc:       # Claude Code's locks, say: each pass tries again
                    diagnostics.log("link.undo_waits", lvl="warning", code=getattr(exc, "code", None))
        self.started = True
        if not self._settled():
            self.service.raise_ledger()

    def restore(self, standing) -> dict:
        """Puts a data folder right that is older than the ledger item. `standing` is Keyring.check's answer with
        `data` "restored", and its docstring says what each row asks for. The database's `ledger` is raised last, so a
        crash makes the next start do it all again; after a link's end that last step is Keyring.forget(store).
        {"away": [labels put away], "signin": [labels that ask for a sign-in]}, for the event, the alert and the
        notice."""
        raise NotImplementedError("Moves.restore: P3")

    # ---- the steps that follow: deliver (§6.5), put away and adopt (§6.14, §7.4), the ends of a link (§6.8, §6.9) ----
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
        LinkStore.next_epoch(). Step 4; until then the login stays in Claude Code, unsaved, as in 2.3."""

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

    def end_rows(self, *, copied: bool = False) -> None:
        """The account rows as the end of this link leaves them: on the Main Mac each row the link froze becomes "v2"
        without a record (X3); on a Linked Mac each frozen row with a link row and no record goes (U6,
        LinkStore.remove_account). Joins the caller's transaction and needs the link's tables as they were:
        Pairing._start_link calls it just before LinkStore.forget_link(), when a new link replaces one whose keys were
        lost (§6.11). It must do no I/O but the database's."""
        raise NotImplementedError("Moves.end_rows: P3")
