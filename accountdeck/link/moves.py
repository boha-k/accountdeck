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
from .carrier import CarrierError
from .keyring import came_along
from .pairing import own_name, same_name
from .store import TYPED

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
BACK_IN_AGAIN = 300.0                           # a switch of `_codex_back_in` that failed is tried again after this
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
NOT_ELSEWHERE = "No other Mac has a working sign-in of this account right now."
FAILED = "This sign-in could not be moved, so it stays where it was."
WAY = "Cancelled: your terminals get another account now."
CLAIM = "{mac} says it has {label}. This Mac put its own sign-in for it away."      # the history line (§4.9)
CLAIM_UNLENT = "{mac} says it has {label}. This Mac has no record of lending it."   # nothing put away (§0A A38 point 4)
# A goodbye that names two or more accounts of one app `kept` that no give explains: none of them is believed (A41 point 1).
NOT_BELIEVED = "{mac} said as it left that it has {labels} ({app}). This Mac has no record of lending them, so nothing " \
               "was put away."
NEWER_BACK = "{label} came back from {mac}. It is newer than the sign-in here, which was put away."     # §4.9, §6.4
# What became of a delivery from another Mac: one line each in the Main Mac's history (§0A A34 point 5), in that Mac's
# lines an hour (A38 point 5). A new account has its own ("{mac} added {e-mail}.", LinkService.added).
DELIVERED = {"taken": "{mac} sent a new sign-in for {label}. This Mac uses it now.",
             "kept": "{mac} sent a sign-in for {label}. The one on this Mac is newer, so it stays.",
             "put_away": "{mac} sent a new sign-in for {label}. The one on this Mac works, so the new one was put away.",
             "unnamed": "{mac} sent a sign-in for {label} that Claude didn’t confirm as this account’s. The one on this "
                        "Mac works, so the one that came was put away.",
             "same": "{mac} sent {label}’s sign-in, which this Mac already has.",
             "declined": "{mac} sent a new sign-in for {label}. It wasn’t taken."}
DELIVERED_UNKNOWN = "{mac} sent a sign-in of an account this Mac doesn’t have. It wasn’t taken."
# Once a day for a Mac that sends more than CLOSED_A_DAY moves in a day that end here untaken (§0A A34 point 4).
TOO_MANY = "{mac} sent many sign-ins today that weren’t taken. Until a day has passed, the rest are turned down."
# What the other Mac's answer means for the one who asked for a lend.
DECLINED = {"capacity": FULL, "unusable": "This sign-in didn’t work on {mac}.",
            "unverified": "{mac} could not check this sign-in with Claude just now.",
            "busy": "{mac} is busy with another change. Try again in a minute.", None: "{mac} didn’t take this sign-in."}
# A new sign-in that is the link's to place (§6.5): what its window says.
DELIVERING = "{label}’s new sign-in goes to {main}."
DELIVER_WAITS = ("{label}’s new sign-in is waiting for {main}. It stays sealed on this Mac and goes to {main} when "
                 "it’s back. Don’t sign in again.")
HOLDER_HAS_IT = "{label} is on {mac}. Ask for it back to use it here."
HOLDER_SILENT = "{label} is on {mac}, which hasn’t answered yet. The new sign-in waits here, sealed."
ELSEWHERE = "This account’s sign-in belongs to another computer, so it was not used here."
QUIT_CODEX = "Quit Codex once. It still has {label}’s old sign-in, and gets the new one when no Codex runs."      # §0A A53
TYPED_HERE = "{label} was signed in by hand on this Mac, while {mac} is using it. AccountDeck asks for it back."   # §7.4
WAITS_FOR_OWNER = "Accept {label} on {main} first."
FORGET_NOT_YET = "Only the Mac that sent a move can forget it, once nobody has confirmed it for 24 hours."    # §6.9
UNLINKING = "This Mac is unlinking from {main}."                # a give asked for after U5 (§6.8)
STOP_LINKED = "Remove each Linked Mac here, or unlink it there, first."        # X1 (§6.8)
STOP_MOVING = "Stop Linking waits until nothing is on its way."                 # X1
# What a "declined" delivery leads to (§6.2): the same record again, with a new id, after `_rest`'s pause; one that a
# restore marked `rebuilt` also after these three, as nothing would ever send it where it is put away (§0A A19 N61).
# `taken` deletes it, `held_elsewhere` puts it away, and any other keeps it here as an account this Mac holds
# (`adopted`), whose own give back tries again (§7.4); one with `rebuilt` is put away instead (§0A A16).
DELIVER_AGAIN = ("busy", "unreadable", "not_linked")
REBUILT_AGAIN = ("unverified", "version", "capacity")
FULL_THERE = "{main} has {count} accounts from this Mac to accept first."
NOBODYS = ("signin", "kept", "conflict")       # on the Main Mac: nobody holds the account, whoever is named (§6.5)
BROUGHT = "brought"                             # the mark of a row another Mac brought to the Main Mac (§3.1, §0A A23)
DAY = 86400.0
MEMBER_EVERY = 60.0                             # M4: a relay member that couldn't be deleted is tried again so often
UNLINKED_SENT = 10.0                            # U5: Unlink waits this long at most for its last ctl to leave (§6.8)
RENEWED_BY = 60.0                               # T5: a sign-in whose access token ends this much apart was renewed
WRONG_KEPT = 32                                 # the sign-ins of another account that a Mac offered, remembered for each
CLOSED_A_DAY = 64                               # moves of one Mac that may end here untaken in a day, each with its row
SHOWS = "shows"         # a frozen row of the Main Mac that only shows what that Mac holds as its own (§7.4)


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


def _account_of(provider, record):
    """The account a new sign-in names; whose it is, the provider says (R4b)."""
    if provider == CODEX:
        return codex.identity_key(record)
    return record.get("identity") if isinstance(record, dict) else None


def _waits(row):
    """The row waits for the owner: a delivery made it, and nobody accepted it yet (§0A A21 point 1)."""
    mark = (row or {}).get("flags", {}).get(BROUGHT)
    return isinstance(mark, dict) and not mark.get("accepted")


def _asking(row):
    """The fields of a row without its record that asks for a new sign-in, as Engine._follow_record writes them for a
    record that is gone."""
    from ..engine import LOST_LOGIN             # here, not at the top: the engine imports the link
    flags = {**row["flags"], "restorable": False, **({"health": "needs_signin"} if row["provider"] == CLAUDE else {})}
    return {"flags": flags, "credential_state": "reauth_required", "error": LOST_LOGIN, "error_code": "reauth_required"}


def _number(value):
    """A time or a count as JSON brings it: a number, and not True or False."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _named(record, email):
    """A terminal record with the e-mail this Mac believes, in both places that say it."""
    account = record.get("oauthAccount")
    return {**record, "email": email, **({"oauthAccount": {**account, "emailAddress": email}}
                                         if isinstance(account, dict) else {})}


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
            if self.thread is None and not self.engine.inline:
                # Kept once it runs: a start that fails leaves nothing queued, and the next add tries again. The thread
                # waits for this lock before it looks for a job.
                thread = threading.Thread(target=self._loop, name="ad2-link-move", daemon=True)
                thread.start()
                self.thread = thread
            self.jobs.append(job)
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
        self._held_there = {}                   # {Mac: {(app, identity): holding}}: what its newest fresh ctl says it has
        self._passed = {}                       # {(Mac, app, identity): epoch}: a holding passed over, logged once
        self._accounts = {}                     # a Linked Mac: {ref: entry} of the Main Mac's newest fresh `accounts`
        self._key, self._key_lock = None, threading.Lock()      # `receive_key`
        self._silent = float("-inf")            # nothing of Claude Code starts by itself before (NO_ANSWER_PAUSE)
        self._haunted = None                    # the fingerprint of an old login that Claude Code holds (`ghost`)...
        self._laying = False                    # ... and its replacement is queued
        self._to_use = {}                       # account id -> {"until", "who", "asked"}: it goes into its app (R7)
        self._asked = {}                        # app -> who wanted the next borrowed account: "owner" or "link"
        self._again = {}                        # (Mac, account id) -> (until when, swap_for): a lend that goes out again
        self._went_idle = set()                 # the returns that nobody asked for, for the Main Mac's alert
        self._newer = set()                     # returns taken over a usable row here, for the history line (§6.4)
        self._by_hand = {}                      # {app: a login made by hand for a frozen row}, queued for `_adopt_live`
        self._member_tried = {}                 # M4: {Mac: when its relay member was last asked to go}
        # Unlink in this run (§6.8): U2's {"since", "accounts"} still to go, None before it began; when U5 asked for
        # the last word; and the leftovers that U4 last named in the log.
        self._giving = self._unlinked_at = self._waits_told = None
        self._group_tried = False               # X2 asked the relay to delete the group in this run (§6.8)
        self._idle, self._ticked = {}, None     # §6.10
        self._codex_seen = False                # whom Codex here uses is known since this start (`_watch_codex`)
        self._quit_codex = None                 # the notice that asks to quit Codex once (`_codex_back_in`)
        self._back_in = None                    # its last switch: (the sign-in it was for, when)
        self._passing = False                   # a `_pass` is queued
        self._delivering = threading.RLock()    # one decision about a new sign-in at a time (`_deliver_lock`)
        self.places = True                      # a sign-in made here while linked is the link's (§6.5; placing_link)
        self.engine.accounts.gone = self._gone
        self.engine.accounts.came_back = self._back_to_row
        self.engine.accounts.link = service     # a Codex sign-in left in a folder is the link's to place (§6.5)

    # ---- small things ----
    def _name(self, mac):
        """The display name of a Mac of this link."""
        if mac == self.store.meta("mac"):
            return self.service.name()
        peer = self.store.peer(mac) if mac else None
        return peer["name"] if peer else "The other Mac"

    def _alert(self, window, **args):
        """An alert through the service (§11). It never breaks a move: what fails is only logged."""
        try:
            self.service.alert(window, **args)
        except Exception as exc:                # noqa: BLE001 - whatever the alert engine does, the move goes on
            diagnostics.log("link.alert_failed", window=window, error=type(exc).__name__)

    def _read_soon(self, key):
        """The account's reading is due now (§0A A24 point 2): a dead Codex sign-in then stops here and says so."""
        try:
            if key is not None:
                self.engine.scheduler.request(key, self.engine.clock())
        except Exception as exc:                # noqa: BLE001 - a reading asked for never breaks a move
            diagnostics.log("link.read_failed", error=type(exc).__name__)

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
        """The scheduler's lock of one account, held through a whole give or take: nothing reads it meanwhile. Never
        waited for while a switch of the account's app is pending here, which may hold it as long as sessions run (a
        Codex switch that waits for them holds every Codex account's): what needs it waits for a later pass, or the
        owner asks again (§6.1, §0A A35 point 3)."""
        lock = self.engine.scheduler.account_lock(key)
        if not lock.acquire(blocking=False):
            runner, row = self.engine.runner, self.rows.account(key)
            if runner.busy and ((job := runner.pending()) is None or job["provider"] in (None, (row or {}).get(
                    "provider"))):
                raise _Wait(self._say(SWITCHING))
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
    def _may_move(self, provider, identity, *, peer, move=None, sends=True):
        """The "never" conditions of §6.1, for both sides: raises _Wait, with the reason, while no move of this account
        may start or be taken here. `peer` is the other Mac, `move` the id of the move that is asked about. `sends`:
        the move sends or takes a sign-in, so a `link-out` left over holds it back (§0A A26 point 1); a `retire` doesn't
        wait for one (A28 point 4)."""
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
            if self._renewing(row):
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
        if other is not None and other["id"] != move or sends and self._left_out(provider, identity):
            raise _Wait(ON_THE_MOVE, later=True)
        for mac, listed in list(self._listed.items()):      # put back now, this Mac would answer that move anew (A12)
            if any(who == (provider, identity) and name != move for name, who in listed.items()):
                wait(UNREAD, mac, later=True)

    def _renewing(self, row):
        """A renewal of the row's sign-in isn't settled: its stash is there, and says nothing final. One that the provider
        refused for good leaves a Codex stash that says `spent` (Accounts._mark_spent): settled, as the sign-in is dead.
        One that can't be read counts as unsettled."""
        name = STASH[row["provider"]] + row["id"]
        if not self.vault.path(name).exists():
            return False
        return row["provider"] != CODEX or not (self._record(name) or {}).get("spent")

    def _left_out(self, provider, identity):
        """A `link-out` of this account that belongs to no open move is still here (§0A A26 point 1): one of a closed
        move, which the next pass deletes (`_leftovers`), or one the database doesn't know. Until it is gone, no move of
        the account starts or is taken here: the ledger item may not know that move any more."""
        for name in self._ids(OUT):
            known = self.store.move(name)
            if known is not None and known["closed"] is None:
                continue                        # an open move's: `open_move` speaks for it
            out = self._record(OUT + name)
            if out is not None and (out.get("provider"), out.get("identity")) == (provider, identity):
                return True
        return False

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

    def rest(self, row):
        """How long this Mac's own sign-in of the account waits before it leaves by itself again (§6.2): the merge plan's
        (link/merge.py)."""
        return self._rest(row["provider"], row["identity"], _fingerprint(row["provider"], self._record(row["id"])))

    def in_use(self, provider, machine=None):
        """An app on this Mac uses its login now (§6.10): the merge plan's."""
        return self._in_use(provider, machine)

    def _rest(self, provider, identity, fp, *, but=None):
        """How long this sign-in stays here before it leaves by itself again (§6.2): 10 minutes after a try that came to
        nothing, then 20, 40, at most 60. A few answers let it try again at once, but only so often in a row. `but`: the
        move that is to try it, which doesn't count."""
        tries = []
        for move in reversed(self.store.moves()):
            if (move["side"], move["provider"], move["identity"]) != ("giver", provider, identity) or (
                    move["kind"] == "retire" or move["id"] == but):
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
    def _begin(self, kind, row, receiver, *, swap_for=None, main_id=None, epoch=None, next_to=None):
        """G1, B2, T2: the move is on record, and the account is nobody else's to touch (CLIAccounts.moving). `epoch`:
        the move's, else next_epoch(). `next_to`: the take that a retire may stand beside (`_own_out`)."""
        provider, identity, key = row["provider"], row["identity"], row["id"]
        me, link = self.store.meta("mac"), self.store.account(provider, identity)
        # A row whose record is gone is retired as a dead one is: T3 keeps nothing of it (the merge plan's ask).
        missing = kind == "retire" and not self.vault.path(key).exists()
        fp = None if missing else _fingerprint(provider, self.vault.get(key))
        held = 0
        if link is None and self._in_item(provider, identity) is not None:
            # At 0 an older copy of this folder would count as today's (§3.4).
            held = self.store.next_epoch()
            self.set_epoch(row, held)
        with self.store.transaction():
            if link is None:
                # On a Linked Mac an account without a link row is its own (§7.4): `adopted`, which the Main Mac leaves
                # to the merge, never `held`, which it would take for a claim (§6.11).
                self.store.set_account(provider, identity, main_id=main_id, holder=me, status="adopted" if (
                    self.store.role() == "linked") else "held", epoch=held)
            move = os.urandom(16).hex()
            self.store.add_move(move, kind=kind, provider=provider, identity=identity, giver=me, receiver=receiver,
                                epoch=self.store.next_epoch() if epoch is None else epoch, side="giver", state="freezing",
                                main_id=main_id, fingerprint=fp, spent=self._older(provider, key, fp),
                                swap_for=swap_for, next_to=next_to)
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

    def _put_back(self, provider, key, out, epoch=None):
        """The sign-in of a `link-out` into its account's place again; the row is still frozen then. `epoch`: the one
        that goes beside it instead of the one it left with, before it (Codex) or in the same write (Claude Code), as
        `_fill` does: a copy of the folder from any moment in between has no record, or the record at that epoch, never
        the record at the old one, which a restore would call `old` and drop (REVIEW-CODE-2 R2-1)."""
        record, before = out["record"], out.get("link_epoch")
        if epoch is not None and provider == CODEX:
            before = epoch
        elif epoch is not None:
            record = {**record, "link_epoch": epoch}
        if before is not None:
            self.vault.put(EPOCH + key, {"v": 1, "epoch": before})
        self.vault.put(key, record, generation=False)

    def _undo(self, move, reason=None, why=None, *, locks=None):
        """The only way back from `freezing` (§6.3, §6.4, §6.14 T3): nothing was sent, so nothing else can have the
        sign-in. What can't be done now leaves the move `freezing`, and `_pass` tries again. A retire's copy is in its
        `link-retired`: after T3 it comes back from there, and with no row it stays there, put away."""
        if move["kind"] == "retire":
            self._unretire(move, reason, locks=locks)
            return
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
        self._keep_out(move)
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
    def _clear(self, move, check, *, sessions=True):
        """Takes the login of the move's account out of its app. The caller holds its locks and has looked that no
        session runs; when one shows up, or anything fails, the login goes back at once. Without `sessions` a running
        one goes on with the access token it has (§6.11)."""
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
            if sessions and (used := self._in_use(provider)):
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
            has = {row["id"] for row in self.rows.accounts() if self._has(peer, row["provider"], row["identity"])
                   or self._waits_for_owner(row, peer)}
            key, why = cli_policy.lend_pick(provider, self.engine.snapshot()["accounts"], settings, now,
                                            held=self.codex_held(), has=has, to=protocol.short_ref("mac", peer),
                                            no_answer=self.silent(provider))
            if key is None:
                raise _No(cli_policy.LEND_WHY[why].format(main=self.service.name()))
        row = self.rows.account(key)
        if row is None or row["provider"] != provider:
            raise _No(self._say(NO_ACCOUNT))
        self._for_owner(row, peer)
        self._lendable(row)
        self._may_move(provider, row["identity"], peer=peer)
        return key

    def _waits_for_owner(self, row, peer):
        """§0A A18 point 1 b: an account that another Mac brought, until the owner accepts it on this Mac, is lent only
        to the Mac that brought it."""
        return _waits(row) and row["flags"][BROUGHT].get("mac") != peer

    def _for_owner(self, row, peer):
        if self._waits_for_owner(row, peer):
            raise _No(WAITS_FOR_OWNER.format(label=row["label"], main=self.service.name()))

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
        self._for_owner(row, peer)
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
        """A lend that the other Mac couldn't open, or that came with an old epoch, goes out again by itself with a new
        id, UNREADABLE_TRIES times in a row at most (§6.2): after `unreadable` to a key not used for it before, after
        `stale_epoch` at once, above the floor that the decline brought (`_decide`)."""
        for (peer, key), (until, swap_for) in list(self._again.items()):
            row, tried, keys = self.rows.account(key), 0, []
            for move in reversed(self.store.moves(peer=peer)):
                if (move["kind"], move["main_id"]) == ("lend", key):
                    if move["state"] != "returned" or move["reason"] not in AT_ONCE:
                        break
                    tried += 1
                    if move["reason"] == "unreadable":
                        keys.append(move["otk"])
            if row is None or self._now() > until or tried >= protocol.UNREADABLE_TRIES:
                del self._again[peer, key]
            elif (self.store.peer(peer)["otk"] or {}).get("id") not in (None, *keys):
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
            if reason in BY_ITSELF and self._refused(row):
                raise _Wait(UNCONFIRMED)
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
        if getattr(self.service, "unlinked", False):
            tell({"refused": self._say(UNLINKING)})        # U5 has said this Mac's last word (§6.8)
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
        also when the saved one looks newer. Not a login that this Mac put away or gave away (`AccountService.left`):
        Codex keeps one after a take that replaced a stored one refused (§0A A39) or dead (A14), until R7's switch
        (`_codex_back_in`). That one is only cleared in Codex, and the record is what leaves (REVIEW-RECHECK-END N1).
        Returns the fingerprint of Codex's login."""
        adapter = self.engine.providers[CODEX]
        login = adapter.current()
        if self.engine.accounts.left(login, self.rows.account(key)):
            return codex.fingerprint(login)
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
                self._try(self._close, move, answer["outcome"], answer["reason"], answer["epoch"])

    def _close(self, move, outcome, reason, epoch=None):
        """An answer changes the account only while its row is still frozen and at the move's epoch or a lower one: else
        something newer was decided about it meanwhile, and only the move closes (§6.1). `epoch`: the answer's, which
        for a delivery is the one the Main Mac gave the account (§6.5).

        After a "declined" the sign-in goes back into its row, and the account is this Mac's again: where a restore
        wrote its link row from the ledger item, that row names the receiver at the move's epoch (§6.11 step 4), so it
        becomes this Mac's at that epoch, beside the sign-in first: `held`, or `adopted` again for a give of this Mac's
        own sign-in (a return without `main_id`: the merge's K4), which the plan then gives again (REVIEW-CODE-2
        R2-3). Else nobody would have the account, and the next
        restore would call it `old` (§6.11 step 3; reports/P3-restore.md, ask 3). A `link-out` that a restore wrote
        from the row's record (`rebuilt`) never goes back: it is put away, a Codex one with the mark, and the account is
        nobody's until T7 decides (§6.11; §0A A14, A15, A16; ask 2)."""
        if move["kind"] == "deliver":
            self._close_delivery(move, outcome, reason, epoch)
            return
        provider, identity = move["provider"], move["identity"]
        row = self.rows.find(provider, identity)
        key = row and row["id"]
        with self._account(key) if key else nullcontext(), (
                self._record_lock(provider, key) if key else nullcontext()):
            row, link = self.rows.find(provider, identity), self.store.account(provider, identity)
            ours = row is not None and is_frozen(row) and (link is None or link["epoch"] <= move["epoch"])
            out = self._record(OUT + move["id"]) if ours and outcome != "took" else None
            rebuilt = out is not None and bool(out.get("rebuilt"))
            named = out is not None and not rebuilt and link is not None and link["holder"] == move["receiver"]
            if rebuilt:
                self._put_away(move["id"], provider, identity, out["record"], copied=True if provider == CODEX else None)
            elif out is not None:
                self._put_back(provider, key, out, epoch=move["epoch"] if named else None)
            with self._step():
                if ours and outcome == "took":
                    self.store.set_account(provider, identity, holder=move["receiver"], epoch=move["epoch"],
                                           status="lent" if move["kind"] == "lend" else "held", **NEW_HOLDING)
                elif rebuilt:
                    self.store.set_account(provider, identity, holder=None, status="signin")
                elif out is not None:
                    self.store.update_account(key, owner="v2")
                    if named:
                        self.store.set_account(provider, identity, holder=self.store.meta("mac"), status="held" if (
                            move["main_id"] is not None) else "adopted", epoch=move["epoch"], **NEW_HOLDING)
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
        elif out is not None and not rebuilt:
            self._react(move, reason, key)

    def _drop_sent(self, move):
        """What a closed give leaves to delete, once the ledger item knows how it ended. After "took" that is also every
        finished switch's record with a login of the account, and each record of the account that no row has
        (`_drop_left`). A delivery that was made of a sign-in put away here takes
        that `link-retired` with it when it ended so (`_goes_with`); a Claude Code one whose delivery was forgotten
        stays (§0A A16) with the mark `sent_to`, that Mac, as it may have taken and renewed it: it never comes back by
        itself (U4, §0A A40 point 4). A lend or return that wasn't taken keeps its sign-in (`_keep_out`); one that was
        forgotten doesn't, as the other Mac may have it (§6.9). The `link-out` goes last: while it is there, a start and
        each pass do all this again (§0A A19 N59)."""
        if not self._settled():
            return
        retired = (self._record(OUT + move["id"]) or {}).get("retired") if move["kind"] == "deliver" else None
        if retired and self._goes_with(move):
            self.vault.remove(RETIRED + retired)
        elif retired and move["state"] == "forgotten":
            one = self._record(RETIRED + retired)
            if one is not None and one.get("sent_to") != move["receiver"]:
                self.vault.put(RETIRED + retired, {**one, "sent_to": move["receiver"]})
        if move["state"] == "took":
            for name in self._ids("transaction-"):
                doc = self._record("transaction-" + name)
                if doc is None or doc["status"] in UNFINISHED or doc.get("provider") != move["provider"]:
                    continue
                before = (doc.get("oauth_change") or {}).get("before") or {}
                if move["identity"] in (codex.Codex.put_back(doc) if move["provider"] == CODEX else
                                        {before.get("accountUuid")}):
                    self.vault.remove("transaction-" + name)
            self._drop_left(move["provider"], move["identity"])
        elif move["kind"] in ("lend", "return") and move["state"] != "forgotten":
            self._keep_out(move)
        self.vault.remove(OUT + move["id"])

    def _drop_left(self, provider, identity):
        """§0A A34 point 7: once a give of the account was taken, a record of it that no row has goes from this Mac.
        It is left over from before (a database put back by hand while the app was on the account: §0A A33 point 3),
        and the Mac that took the account has a working sign-in of it. Meanwhile `restore.given_away` keeps
        AccountDeck's own restore from making an account of it. Not the very sign-in that a move is bringing here
        (`arriving`): R5 writes its record before its row. One that can't be read is left alone: nobody can tell whose
        it is."""
        from ..engine import _record_account   # here, not at the top: the engine imports the link
        for key in sorted(self.vault.account_keys() - {row["id"] for row in self.rows.accounts()}):
            record = self._record(key)
            account = _record_account(record) if isinstance(record, dict) else None
            if account is not None and account[:2] == (provider, identity) and not self.arriving(provider, record):
                self.vault.remove(key)
                diagnostics.log("link.left_dropped", provider=provider, acct=diagnostics.account_ref(key))

    def _keep_out(self, move):
        """§0A A27 point 1: the `link-out` of a lend or return that wasn't taken goes only once its sign-in is back in
        its row. When it isn't (the row was removed meanwhile, or something newer was decided), what would have been put
        back is put away first (§6.14), so the last copy of a sign-in is never deleted; T6 offers it to the Main Mac. A
        crash in between leaves both, and the next start or pass does it again."""
        provider, out = move["provider"], self._record(OUT + move["id"])
        fp = _fingerprint(provider, (out or {}).get("record"))
        row = self.rows.find(provider, move["identity"])
        if fp is None or row is not None and _fingerprint(provider, self._record(row["id"])) == fp or (
                self._record(RETIRED + move["id"]) is not None):
            return
        self._put_away(move["id"], provider, move["identity"], out["record"])

    @staticmethod
    def _goes_with(move):
        """A put-away sign-in that a delivery was made of (§6.14 T6) goes when that delivery ended so (§0A A16): taken;
        Claude Code's also when it was refused, as it is dead then; Codex's also when forgotten, as the Main Mac may
        have taken that very sign-in. A Codex `unusable` keeps it: a look refused once, or a clock behind, says nothing
        sure about the sign-in, and `foreign` answers the same (§0A A24 point 1, N66)."""
        return move["state"] == "took" or move["state"] == "returned" and (move["reason"] == "taken" or (
            move["reason"] == "unusable" and move["provider"] == CLAUDE)) or (
            move["state"] == "forgotten" and move["provider"] == CODEX)

    def after_forget(self):
        """Linking again after the keys were lost (§6.11; §0A A19 N60): right after the transaction that ended the old
        link, the `link-retired` of each Codex delivery that forget_link() closed `forgotten` goes, as at Forget This
        Move: the Main Mac may have taken that very sign-in, and an Unlink would bring it back. The pairing code calls
        it; the `link-out` is left to the start's closed moves, as the ledger item isn't written yet."""
        for move in self.store.moves():
            if move["kind"] == "deliver" and move["provider"] == CODEX and move["state"] == "forgotten":
                retired = (self._record(OUT + move["id"]) or {}).get("retired")
                if retired:
                    self.vault.remove(RETIRED + retired)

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
        elif reason == "unusable":
            self._read_soon(key)                # its look says whether it is dead (§0A A24 point 2, N71)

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
            self._alert("unusable", account=key, giver=self.service.name(), mac=self._name(peer),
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

    def _own_out(self, move):
        """§0A A35 point 1, before a return is declined: where it met this Mac's own sign-in of the account usable above
        its epoch (a Codex one that works stays for the take, `_newer_back`), that one goes out of use first, as
        `_holding` would take it out at the giver's next ctl: kept, a claim where no lend to that Mac at that epoch is
        on record here, and the giver the holder at the return's epoch. Else the giver, which takes the account back on
        the decline, and this Mac would both have it usable. False while that can't be done yet (another move of the
        account is open, a lock is busy): the decline waits, and the giver's next ctl brings the return again."""
        provider, identity, giver, me = move["provider"], move["identity"], move["giver"], self.store.meta("mac")
        peer = self.store.peer(giver)
        if move["kind"] != "return" or self.store.role() != "main" or peer is None or peer["removed"] is not None:
            return True
        row, link = self.rows.find(provider, identity), self.store.account(provider, identity)
        if row is None or is_frozen(row) or link is not None and link["holder"] not in (None, me) or (
                self._known_epoch(provider, identity) >= move["epoch"]):
            return True
        beside = self.store.open_move(provider, identity)
        if beside is not None and beside["id"] != move["id"]:
            return False
        self._now_there(giver, row, move["epoch"], status="lent", next_to=beside and beside["id"],
                        claim=not self._lent_to(giver, provider, identity, move["epoch"]))
        row = self.rows.find(provider, identity)
        return row is None or is_frozen(row)

    def _decide(self, peer, offer):
        """R1 and R2. While this Mac can't decide, it gives no answer, for DECIDE_WITHIN at most. It has no copy of the
        sign-in then, so "busy" is always safe."""
        name, provider, identity = offer["id"], offer["provider"], offer["identity"]
        move = self.store.move(name)
        if move is None:
            reason = self._refuses(peer, offer)
            # M3: a removed Mac's notes make no row (§0A A18 point 2); nor, but for an answer, do the new ones of a Mac
            # that sends too many that aren't taken (§0A A34 point 4). A removed Mac's make no ctl for every Mac either
            # (§0A A41 point 3).
            removed = self.store.peer(peer)["removed"] is not None
            if removed or self._too_many(peer):
                if name not in self._unwritten.setdefault(peer, {}):
                    if offer["kind"] == "return" and not self._own_out({**offer, "id": name}):
                        return
                    self._unwritten[peer][name] = (offer["epoch"], reason or "busy")
                    if removed:
                        self.service.answer_removed(peer)
                    else:
                        self._changed()
                return
            if self._took_again(peer, offer):
                return
            if reason is None:
                try:
                    self._may_move(provider, identity, peer=peer, move=name)
                    row = self.rows.find(provider, identity)
                    if offer["kind"] != "deliver" and row is not None and not is_frozen(row):
                        self._newer_back(peer, offer, row)
                except _Wait:
                    if self._now() - self._since.get(name, self._now()) < protocol.DECIDE_WITHIN:
                        return
                    reason = "busy"
            fields = dict(kind=offer["kind"], provider=provider, identity=identity, giver=peer, side="receiver",
                          receiver=self.store.meta("mac"), epoch=offer["epoch"], main_id=offer["main_id"],
                          fingerprint=offer["fingerprint"], otk=offer["otk"], swap_for=offer["swap_for"])
            if reason is not None:
                if offer["kind"] == "return" and not self._own_out({**fields, "id": name}):
                    return                      # decided again at the giver's next ctl, once that can be done
                with self._step():
                    self.store.add_move(name, state="declined", reason=reason, **fields)
                    if reason == "stale_epoch":     # the giver goes again above it: this note's floor tells it (§6.2)
                        self.store.raise_epoch_floor(self._known_epoch(provider, identity))
                diagnostics.log("link.declined", kind=offer["kind"], move=protocol.short_ref("mv", name), reason=reason)
                self._delivery_line({**fields, "id": name}, "same" if reason == "taken" else "declined", at_once=True)
                self._changed()
                return
            self.store.add_move(name, state="taking", **fields)
            move = self.store.move(name)
            self.engine.bump()
        if (move["state"], move["giver"]) == ("taking", peer):
            self._take(move)

    def _took_again(self, peer, offer):
        """§0A A43 point 2: an offer of a move that the ledger item's `held` names, from the Mac that gave it. This Mac
        took it, and the answer was lost before its folder was put back from before the take: it is answered "took"
        again, before the epoch compare, placing nothing. "stale_epoch" would make the giver put its copy back beside
        the one here. Where the folder has no move or no link row of it, `_from_item` writes them. Only while this Mac
        still has the account: a usable row of it, or the app here signed in to it. Where the folder and the app have
        both lost it, R1 answers as before, and the giver keeps its copy, which "took" would delete (reports/P3.md)."""
        provider, identity = offer["provider"], offer["identity"]
        ledger = self.service.keyring.load_ledger()
        mark = ledger and ledger.held.get(protocol.account_ref(provider, identity))
        if mark is None or mark.move != offer["id"] or mark.origin != peer:
            return False
        row = self.rows.find(provider, identity)
        if (row is None or is_frozen(row) or not self.vault.path(row["id"]).exists()) and (
                self.engine.active_identity.get(provider) != identity):
            diagnostics.log("link.took_but_gone", lvl="warning", move=protocol.short_ref("mv", offer["id"]))
            return False
        self._from_item(provider, identity, mark, row=row, offer=offer)
        return True

    def _too_many(self, peer):
        """§0A A34 point 4 (REVIEW-SECURITY-2 V4): more than CLOSED_A_DAY moves of Mac `peer` ended here without a take in
        the last day, which a Mac in the wrong hands makes with made-up ids, a row each, kept DECIDED_DAYS. Its new ones
        are answered without a row then, as a removed Mac's (M3), and the history says so once a day, with its name."""
        now = self.engine.clock()
        if self.store.declined_since(peer, now - DAY) <= CLOSED_A_DAY:
            return False
        told = self.store.peer(peer)["info"].get("too_many")
        if not _number(told) or not now - DAY < told <= now:
            self.store.note_peer(peer, too_many=now)
            diagnostics.log("link.too_many", lvl="warning", mac=protocol.short_ref("mac", peer))
            try:
                self.engine.store.event("link", TOO_MANY.format(mac=self._name(peer)))
            except Exception as exc:            # noqa: BLE001 - a history line never breaks a move
                diagnostics.log("link.history_failed", error=type(exc).__name__)
        return True

    def _newer_back(self, peer, offer, row):
        """R2 of a return that meets a usable row here, above its epoch (§6.4, §0A A11): this Mac got another sign-in of
        the account while the return was on its way, and the return is the newer. This Mac's own goes away first, as for
        a claim (§6.11): kept, unless it is dead (T3), and the account is the giver's at the return's epoch until the
        take ends. Not a Codex one that works (§0A A18 point 3 c, A23 point 4): it stays, and R5 puts the one that came
        away (`_save_delivered`)."""
        provider, identity = row["provider"], row["identity"]
        if offer["kind"] != "return":
            raise _Wait(CHANGED)                # a lend into a usable row is refused before (`capacity`)
        if provider == CODEX and row["credential_state"] != "reauth_required":
            return
        self._retire(provider, identity, lambda _answer: None, epoch=offer["epoch"], checks=False, receiver=peer,
                     status="lent")
        if not is_frozen(self.rows.find(provider, identity)):
            raise _Wait(CHANGED)                # it is tried again, for DECIDE_WITHIN at most, then "busy"
        self._newer.add(offer["id"])

    def _refuses(self, peer, offer):
        """The reason why this Mac won't take the move, whatever happens, or None (R1)."""
        provider, identity, known = offer["provider"], offer["identity"], self.store.peer(peer)
        taken = offer["kind"] == "deliver" and offer["fingerprint"] is not None and self.store.taken(offer["fingerprint"])
        if known["removed"] is not None:
            return "taken" if taken else "removed"     # else that sign-in would be usable on both (§6.9 M3)
        if self.store.meta("status") not in (None, "active") or self.store.role() != (
                "linked" if offer["kind"] == "lend" else "main"):
            return "not_linked"
        if offer["kind"] == "deliver":
            return "taken" if taken else self._refuses_delivery(peer, offer)
        if offer["epoch"] <= self._known_epoch(provider, identity):
            return "stale_epoch"
        if offer["kind"] == "return" and self._new_to(peer, self.rows.find(provider, identity)) and self._brought_full(
                peer):
            return "capacity"                   # it would be brought, as a delivery (§7.4; review F1)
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

    def _known_epoch(self, provider, identity):
        """The highest epoch at which this Mac knows the account: its link row's or its ledger item's, else -1."""
        link, mark = self.store.account(provider, identity), self._in_item(provider, identity)
        return max(link["epoch"] if link else -1, -1 if mark is None else mark)

    def _refuses_delivery(self, peer, offer):
        """R1 for a delivery (§6.5). Its epoch is not compared: it may have been made offline. While another Mac has the
        account with a working sign-in it isn't taken, unless that Mac is silent: then it may be the only working one,
        and the silent Mac puts its own away when it is heard again (§0A A9). A new account waits for the owner here,
        and only so many of one Mac (§0A A18 point 1 i)."""
        provider, identity, me = offer["provider"], offer["identity"], self.store.meta("mac")
        if self.store.open_move(provider, identity) is not None or self.store.waiting(provider, identity):
            return "busy"
        link = self.store.account(provider, identity)
        holder = link and link["holder"]
        if holder not in (None, me, peer) and link["status"] not in NOBODYS and not self.service.dead(
                protocol.account_ref(provider, identity)):
            there = self.service.there(holder)
            if there or there is None:
                return "held_elsewhere" if there else "busy"
        if self.rows.find(provider, identity) is None and self._brought_full(peer):
            return "capacity"
        return None

    def _accept_new(self):
        """The Main Mac's own setting `link_accept_new` (§0A A18 point 1 h), on by default."""
        try:
            return bool(self.engine.prefs.get("link_accept_new"))
        except KeyError:                        # a build without the setting
            return True

    def _brought_full(self, peer):
        """At most BROUGHT_MAX accounts that Mac brought wait for the owner; with `link_accept_new` off, at most that many
        come from it in BROUGHT_WINDOW (§0A A18 point 1 i). What the owner removed no longer counts."""
        now, ask, count = self.engine.clock(), self._accept_new(), 0
        for row in self.rows.accounts():
            mark = row["flags"].get(BROUGHT)
            if isinstance(mark, dict) and mark.get("mac") == peer:
                at = mark.get("at") if isinstance(mark.get("at"), (int, float)) else 0.0
                count += _waits(row) if ask else now - at < protocol.BROUGHT_WINDOW
        return count >= protocol.BROUGHT_MAX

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
            # Told once for each Mac and sign-in, so an offer that comes again every hour doesn't tell it every hour (§0A
            # A26 point 2). Told before it is noted: a crash in between tells it twice rather than never.
            told = list((self.store.peer(move["giver"]) or {"info": {}})["info"].get("wrong") or [])
            if incoming["proof"] == "foreign" and move["fingerprint"] not in told:
                row = self.rows.find(move["provider"], move["identity"])
                self._alert("wrong_account", account=row and row["id"], mac=self._name(move["giver"]),
                                   label=row["label"] if row else self._named_for(move, incoming["record"]))
                self.store.note_peer(move["giver"], wrong=[*told, move["fingerprint"]][-WRONG_KEPT:])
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
            # The one its credentials give, as checked above: the other Mac may have written none, or another.
            record["fingerprint"] = _fingerprint(provider, record)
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
        Claude Code gets it only once Claude has confirmed it (CLIAccounts.verified). That a Codex look answered is
        written into the `link-in` as `looked`, for R5 (§0A A39 point 3): beside the record, among the fields that
        `_open` takes from the move alone, so no note can say it."""
        provider, record, identity = incoming["provider"], incoming["record"], incoming["identity"]
        if provider == CLAUDE:
            if incoming["proof"] != "renewed":
                return incoming
            found = self.cli.owner(record["credentials"])
            if found == identity:               # and the e-mail it named: the provider's word (§0A A21)
                return {**incoming, "record": {**record, "verified": record["fingerprint"]},
                        "email": self.cli.owner_email(record["credentials"])}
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
            if reading.error is None and not incoming.get("looked"):
                incoming = {**incoming, "looked": True}
                self.vault.put(name, incoming)
            foreign = kind == "identity"
        if foreign:
            incoming = {**incoming, "proof": "foreign"}
            self.vault.put(name, incoming)
        return incoming

    def _named_for(self, move, record):
        """The name of the account that `move` was for, on a Mac that has no row of it (§6.3, P8-13): the one the last
        deck gives, else the label a Claude Code record that came carries (the giver's), else its app's. Never the
        e-mail in a Codex record's id token: a sign-in of another account has that account's."""
        entry = self._in_deck(move["provider"], move["identity"]) or {}
        if entry.get("label"):
            return entry["label"]
        return (record.get("label") if move["provider"] == CLAUDE else None) or APPS[move["provider"]]

    def _label(self, provider, record):
        """What an account is called that this Mac has had no row for."""
        if provider == CLAUDE:
            return record.get("label") or record.get("email") or APPS[provider]
        return default_label(codex.Codex.identity(record)["email"], provider)

    def place_restored(self, move_id):
        """§6.11, before step 1 of a restore (link/restore.py): a `taking` move that the ledger item counts, whose
        `link-in` has the proof done, goes through R5 up to its transaction without raising `ledger`. R5's writes in
        one commit, and nothing after it: no ledger item, no barrier, no note, no alert, as the restore raises the
        ledger last (§0A A8, A10). What R5 can't decide now (a usable row, a decline) waits for the first pass, and so
        do the `link-in`'s deletion and the switch to a borrowed account."""
        move = self.store.move(move_id)
        incoming = self._record(IN + move_id) if move is not None else None
        if move is None or (move["side"], move["state"]) != ("receiver", "taking") or incoming is None:
            return
        self._place(move, incoming, restoring=True)

    def _place(self, move, incoming, *, restoring=False):
        """R5: first the sign-in is in its account's place while no build can use it, as the row is frozen; then one
        commit makes it usable, names this Mac as its holder, and says `took`. A delivery to the Main Mac (§6.5) gives
        the account the higher of its epoch and next_epoch(), and its answer says which; into a row that is usable here
        it goes as a sign-in made on another Mac (`_save_delivered`). `restoring`: `place_restored`'s."""
        provider, identity, record = move["provider"], move["identity"], dict(incoming["record"])
        main, known = self.store.role() == "main", self.rows.find(provider, identity)
        delivery = main and move["kind"] == "deliver"
        if (delivery or main and move["kind"] == "return" and provider == CODEX) and known is not None and not (
                is_frozen(known)):
            if not restoring:
                self._save_delivered(move, incoming, known)
            return
        # A decline here is safe only while the giver's copy is the one that came. After R4b renewed it here, the
        # giver's is used up and the link-in's may be the only one that works: then it is taken, or waits.
        renewed = incoming["proof"] == "renewed"
        if not delivery and known is not None and not is_frozen(known):
            if restoring:
                return
            # The row became usable here after R1, and R5 never fills a usable row: after DECIDE_WITHIN the move is
            # declined as R1 would have declined it (review F6).
            if not renewed and self._now() - self._since.get(move["id"], self._now()) >= protocol.DECIDE_WITHIN:
                self._decline(move, "busy")
                return
            raise _Wait(CHANGED)
        # A row that a move from another Mac makes waits for the owner, whatever the move's kind, and so does the frozen
        # row that only showed that Mac's own holding (§6.5, §7.4; §0A A18 point 1, A23 point 3; review F1). It is
        # marked in the commit that makes it usable; the link-in says so before the row is made, so a take cut short in
        # between still marks it.
        brings = main and (bool(incoming.get("brings")) or self._new_to(move["giver"], known))
        follows = main and not brings and known is not None and self._brought_by_another(known, move["giver"])
        if brings and not incoming.get("brings"):
            if not renewed and self._brought_full(move["giver"]):      # R1 counted: in a race one more comes
                if not restoring:
                    self._decline(move, "capacity")
                return
            incoming = {**incoming, "brings": True}
            self.vault.put(IN + move["id"], incoming)
        epoch = max(move["epoch"], self.store.next_epoch()) if delivery else move["epoch"]
        key = self._row_for(move, incoming, known, main)
        if main and provider == CLAUDE:
            record = _named(record, self.rows.account(key)["email"])
        with self._account(key), self._record_lock(provider, key):
            # On the Main Mac a Claude Code sign-in from another Mac has not been in Claude Code here (`signed_in`): a
            # login there that the provider refuses, one made by hand while the account was away (§7.4), doesn't make
            # it dead, and the account asks for nothing; that login replaces it only where it is the newer (§0A A35
            # point 2).
            fields, digest, record = self._fill(key, provider, record, epoch=epoch, move_id=move["id"],
                                                signed_in=main and provider == CLAUDE)
            if _fingerprint(provider, self.vault.get(key)) != incoming["fingerprint"]:
                raise DeckError("The sign-in that came from another Mac could not be stored.", "vault")
            fields["flags"].pop(SHOWS, None)    # it holds the sign-in now
            with self.store.transaction() if restoring else self._step():
                self.store.update_account(key, owner="v2", **fields)
                self.store.set_account(provider, identity, main_id=key if main else move["main_id"],
                                       holder=move["receiver"], status="held", epoch=epoch, **NEW_HOLDING)
                if epoch != move["epoch"]:
                    self.store.note_move(move["id"], epoch=epoch)
                if brings or follows:
                    self._mark_brought(key, move["giver"], new=brings)
                self.store.set_move(move["id"], "took")
            if digest is not None and not restoring:
                self.rows.record_generation(key, digest, source="link", health=record["health"])
        diagnostics.log("link.took", kind=move["kind"], move=protocol.short_ref("mv", move["id"]),
                        acct=diagnostics.account_ref(key), restoring=restoring)
        if restoring:
            return
        if move["id"] in self._newer:
            self._newer.discard(move["id"])
            self.engine.store.event("link", NEWER_BACK.format(label=self.rows.account(key)["label"],
                                                              mac=self._name(move["giver"])))
        if brings:
            try:
                self.service.added(key)             # the history line: "{mac} added {e-mail}."
            except Exception as exc:            # noqa: BLE001 - a history line never breaks a move
                diagnostics.log("link.history_failed", error=type(exc).__name__)
        elif delivery:
            self._delivery_line(move, "taken", key)
        self._drop_taken(move)
        self._idle.pop((provider, identity), None)
        self.try_again(move["giver"], provider)                 # what works clears the mark (§7.2)
        if move["kind"] == "lend" and (provider == CODEX or record["health"] == "ok"):
            who = self._asked.pop(provider, "owner")
            if who == "link" and move["swap_for"]:      # auto-switch left an account that ran out: `swapped` tells it
                who = "swap"
                self.store.note_peer(move["giver"], swap=move["id"])
            self._to_use[key] = {"until": self._now() + GO_IN_WITHIN, "who": who, "asked": False}
        elif not brings and (self._offers.get(move["id"]) or {}).get("idle"):
            self._alert("went_back", account=key, label=self.rows.account(key)["label"], provider=provider,
                               main=self.service.name(), mac=self._name(move["giver"]),
                               minutes=self.engine.prefs.get("link_return_minutes"))
        self._changed()
        self._use()

    def _row_for(self, move, incoming, known, main):
        """The id of the account's row, made frozen when there is none. The Main Mac doesn't take a note's word for whose
        account it is: its own row says it, and a row a delivery makes has only the e-mail that the provider named (R4b;
        §0A A21 point 2)."""
        provider, identity, record = move["provider"], move["identity"], incoming["record"]
        says = codex.Codex.identity(record) if provider == CODEX else {**record, "org": record.get("organizationUuid")}
        about = {part: says.get(part) or (known or {}).get(part) or "" for part in ("email", "plan", "org")}
        if main:
            about["email"] = (known or {}).get("email") or incoming.get("email") or ""
        if known is not None:
            return self.rows.save_account(provider, identity, known["label"], owner="moved", **about)
        label = about["email"].partition("@")[0] or APPS[provider] if main else self._label(provider, record)
        return self.rows.save_account(provider, identity, label, owner="moved", **about)

    @staticmethod
    def _new_to(mac, row):
        """There is no row here, or only the frozen one that shows what `mac` holds as its own (§7.4): a sign-in that
        `mac` puts into it is brought (§6.5)."""
        return row is None or is_frozen(row) and row["flags"].get(SHOWS) == mac

    @staticmethod
    def _brought_by_another(row, mac):
        """The row waits for the owner, and another Mac than `mac` brought it: a sign-in that `mac` puts into it makes
        `mac` the one that brought it, with a new time (§0A A24 point 4, N72)."""
        return _waits(row) and row["flags"][BROUGHT].get("mac") != mac

    def _mark_brought(self, key, mac, *, new):
        """Inside the transaction that makes the row usable: `flags.brought` = {mac, name, at, accepted}, `accepted` a
        time or null (§3.1, §0A A18 point 1, A23). A new one is accepted as it arrives when `link_accept_new` is off;
        one that follows another Mac keeps what it had (null: it waits)."""
        flags, now = dict(self.rows.account(key)["flags"]), self.engine.clock()
        accepted = (None if self._accept_new() else now) if new else (flags.get(BROUGHT) or {}).get("accepted")
        flags[BROUGHT] = {"mac": mac, "name": self._name(mac), "at": now, "accepted": accepted}
        self.store.update_account(key, flags=flags)

    def _fill(self, key, provider, record, *, epoch, move_id=None, signed_in=False):
        """The sign-in into the place of an account whose row is frozen, so that no build can use it yet: R5, Sign In
        Again on the Main Mac, a delivery kept here. Its epoch goes beside it (§6.1); what was there is spare. The caller
        has the row's locks. Returns (the row's new fields, the generation's digest or None, the record)."""
        row = self.rows.account(key)
        if not is_frozen(row):
            raise _Wait(CHANGED)
        for spare in (key, STASH[provider] + key):          # out of date: the row was frozen
            self.vault.remove(spare)
        flags, digest = dict(row["flags"]), None
        if provider == CODEX:
            for part in ("codex_live", "codex_users", "refresh_attempt", "refresh_failures", "error_since", "refused"):
                flags.pop(part, None)
            self.vault.put(EPOCH + key, {"v": 1, "epoch": epoch})
            self.vault.put_guarded(key, record, "live", codex.identity_key, codex.freshness)
            fields = {"flags": {**flags, "restorable": True}, "credential_state": "fresh", "error": None,
                      "error_code": None, "expires_at": codex.token_state(record, 0).exp}
        else:
            record = {**record, "label": row["label"], "excluded": bool(flags.get("excluded")), "link_epoch": epoch,
                      "health": record.get("health") or "ok"}
            record.pop("link_move", None)
            if move_id is not None:
                record["link_move"] = move_id
            if signed_in:                       # a sign-in that Claude Code has not held (CLIAccounts.save)
                record.update(signed_in=record["fingerprint"], touched=False)
            digest = self.vault.put(key, record)
            fields = row_fields(flags, record)
            if signed_in and fields["flags"].get("login_ends_at"):
                fields["flags"]["signed_in_end"] = fields["flags"]["login_ends_at"]
            if record["health"] == "needs_signin":
                fields.update(error=REAUTH, error_code="reauth_required")
        if _fingerprint(provider, self.vault.get(key)) != _fingerprint(provider, record):
            raise DeckError("The sign-in could not be stored.", "vault")
        return fields, digest, record

    def _save_delivered(self, move, incoming, row):
        """R5 on the Main Mac for an account whose row is usable here (§6.5): saved as a sign-in made on another Mac,
        which may be the older one, so a stored one that is newer and works stays (`older`). A Codex one never replaces
        a stored one that works (§0A A18 point 3 c): it is put away, and T7 brings it back once the stored one is dead;
        so too a Codex return above the row's epoch (§6.4), whose epoch the stored one gets. Nor does a Claude Code one
        that Claude hasn't named (no `verified`: the lookup of R4b gave no answer, or R4b none at all): it is put away
        too, one per account, and the next is declined `unverified` (§0A A34 point 5). Into a stored one that doesn't
        work it goes unnamed, as before, and shows as not confirmed. A stored Codex one that is `refused` (§0A A29 point
        1) is no stored one that works once this Mac's own look at the one that came answered (`looked`, R4b): it is
        put away, never deleted, the one that came takes its place as a dead one's, and the row is `refused` no more
        (§0A A39). "took" is said only when the vault has the one that came, or the stored one works."""
        provider, identity, key, me = move["provider"], move["identity"], row["id"], self.store.meta("mac")
        record = dict(incoming["record"])
        with self._account(key), self._record_lock(provider, key):
            row = self.rows.account(key)
            if row is None or is_frozen(row):
                raise _Wait(CHANGED)
            if provider == CLAUDE:
                verified = record.get("verified")       # a `verified` that isn't there names nothing
                works = self._works(row) and self._record(key) is not None
                named = verified is not None and verified == record.get("fingerprint")
            else:
                works, named = row["credential_state"] != "reauth_required" and self._record(key) is not None, True
            # R5 again after a crash finds the one that came in the row: nothing is put away a second time, which would
            # write over what this take put away first (`link-retired-<move>`).
            here = provider == CODEX and _fingerprint(provider, self._record(key)) == incoming["fingerprint"]
            refused = provider == CODEX and self._refused(row) and incoming.get("looked") is True
            if refused and works and not here:
                if codex.fingerprint(self._codexs(identity)) not in (None, _fingerprint(CODEX, self._record(key))):
                    self._save_codex(key)       # Codex renewed it by itself since it was saved: that one was refused
                self._put_away(move["id"], provider, identity, self._record(key))
                self.vault.remove(key)
                works = False
            outcome = None
            if provider == CLAUDE and works and not named:
                if self._unnamed_away(identity):
                    self._decline(move, "unverified")       # one lies put away already: they don't pile up
                    return
                self._put_away(move["id"], provider, identity, record, unnamed=True)
                outcome = "unnamed"
            elif provider == CLAUDE:
                self.cli.save(_named(record, row["email"]), source="delivery")
            elif works and not here:
                self._put_away(move["id"], provider, identity, record)
                outcome = "put_away"
            else:                               # a dead one is replaced by any other (§0A A14)
                stored = self._record(key)
                if not here and stored is not None and self._live_fp(CODEX) == _fingerprint(CODEX, stored):
                    # Codex here has it: put away, it is never saved again, and R7's switch takes Codex off it once
                    # no Codex runs (`_codex_back_in`, §0A A39 point 4)
                    self._put_away(move["id"], provider, identity, stored)
                self.engine.accounts.save(CODEX, record, {**codex.Codex.identity(record), "email": row["email"]},
                                          source="login", owner="v2")
            if not works and _fingerprint(provider, self._record(key)) != incoming["fingerprint"]:
                self._decline(move, "busy")     # nothing would work then: the other Mac keeps it
                return
            if outcome is None:                 # `older` keeps a stored one that is newer (§0A A24 point 3)
                outcome = "taken" if _fingerprint(provider, self._record(key)) == incoming["fingerprint"] else "kept"
            epoch = max(move["epoch"], self.store.next_epoch()) if move["kind"] == "deliver" else move["epoch"]
            self.set_epoch(self.rows.account(key), epoch)
            follows = self._brought_by_another(row, move["giver"])
            freed = refused and outcome == "taken"
            flags = {name: value for name, value in self.rows.account(key)["flags"].items() if name != "refused"}
            with self._step():
                self.store.set_account(provider, identity, main_id=key, holder=me, status="held", epoch=epoch,
                                       **NEW_HOLDING)
                self.store.note_move(move["id"], epoch=epoch)
                if freed:
                    self.store.update_account(key, flags=flags)
                if follows:
                    self._mark_brought(key, move["giver"], new=False)
                self.store.set_move(move["id"], "took")
        diagnostics.log("link.took", kind=move["kind"], move=protocol.short_ref("mv", move["id"]),
                        acct=diagnostics.account_ref(key))
        if freed and move["kind"] == "return" and self._record(RETIRED + move["id"]) is not None:
            self.engine.store.event("link", NEWER_BACK.format(label=self.rows.account(key)["label"],
                                                              mac=self._name(move["giver"])))
        self._delivery_line(move, outcome, key)
        self._drop_taken(move)
        self.try_again(move["giver"], provider)
        self._changed()

    def _unnamed_away(self, identity):
        """A Claude Code sign-in of this account that Claude hasn't named lies put away here already (§0A A34 point 5)."""
        return any(one.get("unnamed") for _name, one in self._put_aways().get((CLAUDE, identity), ()))

    def _delivery_line(self, move, outcome, key=None, *, at_once=False):
        """The Main Mac's history line for a delivery from another Mac: what became of it (§0A A34 point 5), in that
        Mac's count of lines an hour (A38 point 5, `LinkService._line`). `at_once`: it was refused before anything was
        taken; for an account this Mac doesn't have that changed nothing, and leaves no line."""
        if move["kind"] != "deliver" or move["giver"] == self.store.meta("mac"):
            return
        row = self.rows.account(key) if key is not None else self.rows.find(move["provider"], move["identity"])
        if row is None and at_once:
            return
        text = DELIVERED[outcome] if row is not None else DELIVERED_UNKNOWN
        try:
            self.service._line(move["giver"], text.format(mac=self._name(move["giver"]), label=row and row["label"]))
        except Exception as exc:                # noqa: BLE001 - a history line never breaks a move
            diagnostics.log("link.history_failed", error=type(exc).__name__)

    def _put_away(self, name, provider, identity, record, *, copied=None, seen=None, unnamed=False, replaced=False):
        """A sign-in put away (§6.14) as `link-retired-<name>`: nobody can use it where it lies, and T5 to T7 decide
        about it from here. `copied`: the mark of a copied Mac. `unnamed`: a delivery that Claude didn't name.
        `replaced`: a sign-in made again took its place (§0A A53, A56), so nothing sends it either (T6)."""
        self.vault.put(RETIRED + name, {"v": 1, "move": name, "provider": provider, "identity": identity,
                                        "record": record, "at": self.engine.clock(), "seen": seen, "copied": copied,
                                        **({"unnamed": True} if unnamed else {}),
                                        **({"replaced": True} if replaced else {})})
        diagnostics.log("link.put_away", provider=provider, move=protocol.short_ref("mv", name))

    def _drop_taken(self, move):
        """The `link-in` goes once the step behind it is on the disk (§6.1), and a key that was used once is replaced."""
        with self._key_lock:
            if self._key is not None and self._key["id"] == move["otk"]:
                self._key = None
        self._since.pop(IN + move["id"], None)
        if self._settled():
            self.vault.remove(IN + move["id"])

    def _decline(self, move, reason):
        """Nothing usable was stored, or the `link-in` says why not. Written down before it is answered, and only once
        this Mac's own sign-in of a return's account is out of use where it must be (`_own_out`): till then it waits."""
        if not self._own_out(move):
            return
        with self._step():
            self.store.set_move(move["id"], "declined", reason=reason)
        diagnostics.log("link.declined", kind=move["kind"], move=protocol.short_ref("mv", move["id"]), reason=reason)
        self._delivery_line(move, "declined")
        self._drop_taken(move)
        self._changed()

    # ---- a borrowed sign-in goes into its app (R7), one that came back too (`resume`, §6.4) ----
    def asked(self, provider, *, by_itself):
        """A link-borrow goes out from this Mac: the owner chose the account, or auto-borrow did."""
        self._asked[provider] = "link" if by_itself else "owner"

    def _use(self):
        """Gives a sign-in that was just borrowed to its app, with the ordinary switch. Asked for once: when that fails,
        the account stays here, and its owner sees why. Where the borrow's own notice tells it (`took_one`,
        `moved_here`), that switch is quiet, so the borrow shows one notice, not two; and the notice comes also where
        the pass that sees the switch done comes after GO_IN_WITHIN. The switch of auto-switch's swap says itself:
        `swapped` comes only once the old account is back."""
        for key, wish in list(self._to_use.items()):
            row = self.rows.account(key)
            if row is None or is_frozen(row) or (self._now() > wish["until"] and not (
                    wish["asked"] and self.engine.active_identity.get(row["provider"]) == row["identity"])):
                del self._to_use[key]
                continue
            if not wish["asked"] and self._go_in(row, "manual" if wish["who"] == "owner" else "link",
                                                 quiet=wish["who"] != "swap"):
                wish["asked"] = True
            if self.engine.active_identity.get(row["provider"]) == row["identity"]:
                del self._to_use[key]
                window = "took_one" if wish["who"] == "link" else "moved_here"
                about = {} if window == "took_one" else {"minutes": self.engine.prefs.get("link_return_minutes")}
                if wish["who"] != "swap":
                    self._alert(window, account=key, me=self.service.name(), label=row["label"],
                                       main=self._name(self.store.meta("main")), **about)

    def _swapped(self):
        """§6.6 S4: a swap's account is live here, so the one it replaces goes back. Read from the rows, not from the
        move, so a crash in between changes nothing: two accounts of the app held here, the newer one live. While the
        older one is still live, the switch to the newer hasn't happened yet, and nothing goes."""
        me = self.store.meta("mac")
        for provider in (CLAUDE,):                  # Codex has no automatic swap (§6.6)
            live = self.engine.active_identity.get(provider)
            held = [link for link in self.store.accounts() if (link["provider"], link["holder"], link["status"]) == (
                provider, me, "held") and self._holds(self.rows.find(provider, link["identity"]))]
            newer = next((link for link in held if link["identity"] == live), None)
            for link in held if newer is not None else ():
                if link["epoch"] < newer["epoch"] and link["back"] is None:
                    self.store.set_account(provider, link["identity"], back="swap")
                    self._changed()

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

    def _codex_back_in(self):
        """§0A A39 point 4 (changed 22:30), A53: as soon as no Codex runs here, one that is `_codex_behind` gets its
        account's sign-in by R7's switch, at each pass until it has, and BACK_IN_AGAIN after a switch that failed; while
        a Codex runs, nothing changes in Codex, and a notice says what helps. Not while the account is to go back
        once no session uses it (Give Back, asked back, the merge): then Codex here gets nothing, and the card says
        what happens (two-Macs re-check R3). Read from what is there, so a crash in between changes nothing. The login
        Codex had is `gone` (`_gone`): it is never saved again, also not as the switch's outgoing one."""
        row = self._codex_behind()
        used = row is not None and self._in_use(CODEX)
        link = self.store.account(CODEX, row["identity"]) if used else None
        told = used and (link is None or link["back"] is None and link["recall"] is None)
        if told and self._quit_codex is None:
            self._quit_codex = self.engine.notice(QUIT_CODEX.format(label=row["label"]), "warning")
        elif not told and self._quit_codex is not None:
            self.engine.drop_notice(self._quit_codex)
            self._quit_codex = None
        if row is None or used:
            self._back_in = None
            return
        fp, now = _fingerprint(CODEX, self._record(row["id"])), self._now()
        if (self._back_in is None or self._back_in[0] != fp or now - self._back_in[1] >= BACK_IN_AGAIN) and (
                self._go_in(row, "link")):
            self._back_in = fp, now

    def _codex_behind(self):
        """The usable row of the account that Codex here is signed in to with a login that this Mac put away, while the
        row has another that works: a take put the one that came into the row, in place of a stored one that was
        refused (A39) or dead (A14), or the owner signed in again on this Mac (A53). Else None: also once the row's own
        has ended too (A56), where a switch would be refused at each pass and the account asks for a sign-in instead."""
        identity = self.engine.active_identity.get(CODEX)
        if identity is None or not self.engine.identity_known.get(CODEX):
            return None
        row, live = self.rows.find(CODEX, identity), self._live_fp(CODEX)
        if not self._works(row) or live is None or self.store.open_move(CODEX, identity) is not None:
            return None
        away = {_fingerprint(CODEX, one["record"]) for _name, one in self._put_aways().get((CODEX, identity), ())}
        return row if live in away and _fingerprint(CODEX, self._record(row["id"])) not in (None, live) else None

    def _go_in(self, row, kind, *, quiet=False):
        """Submits the switch to this account. False when it has to be tried again: something else runs. A `quiet` one
        that works raises no `switch_result` of its own (the engine's `quiet`): the caller tells it. Not a Codex switch
        that waits for sessions to close: it may end long after its caller stopped waiting, so it says itself."""
        engine, provider = self.engine, row["provider"]
        if engine.runner.busy:
            if engine.runner.yields() and provider == CLAUDE:       # it only waits for sessions to end: it makes way
                cli_auto._make_way(engine, "link", f"Your terminals get {row['label']} now.", WAY)
            return False
        if engine.recovery or provider == CODEX and kind == "link" and self._in_use(CODEX):
            return False
        try:
            if provider == CLAUDE:
                op = CLISwitch(engine, row["id"], kind=kind, reason=f"{row['label']} is on this Mac now.")
                op.quiet = quiet
                engine.submit(op)
                if engine.inline:
                    engine.runner.wait(30)
            else:
                plan = switch_codex.dispatch(engine, "switch-plan", {"id": row["id"]})["plan"]
                consent = "now" if plan["idle"] else "idle"
                switch_codex.dispatch(engine, "switch", {"id": row["id"], "plan_id": plan["plan_id"],
                                                         "consent": consent}, quiet=quiet and consent == "now")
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

    def unused_for(self, link):
        """For how many seconds no session has used the account of this link row: 0 while one does."""
        return self._idle.get((link["provider"], link["identity"]), link["idle_s"] or 0.0)

    def _returns(self):
        """A Linked Mac gives back what its owner or a swap asked for, what the Main Mac asked for (§6.7: also when it is
        kept here), and what has been idle long enough."""
        me, limit = self.store.meta("mac"), self.engine.prefs.get("link_return_minutes") * 60
        for link in self.store.accounts():
            provider, identity = link["provider"], link["identity"]
            row = self.rows.find(provider, identity)
            if link["holder"] != me or row is None or is_frozen(row) or self.store.open_move(provider, identity):
                continue
            # `own` and `retire` are the merge plan's (§7.4): it tries them again itself, after its own checks, and a
            # wish of its that a crash left behind is never a give back of the pass's.
            reason = (link["back"] if link["back"] not in ("own", "retire") else None) or (
                "recall" if link["recall"] is not None else None) or (
                "idle" if link["status"] == "held" and not link["keep"] and self.unused_for(link) >= limit else None)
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
        self._alert("ghost", account=old and old["id"], label=old["label"] if old else "", provider=CLAUDE,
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
        is open or offered and not decided yet. An offer of a move that ended, or that was answered without a row,
        holds no key: else a Mac that goes on listing one would keep old keys here for good (§0A A34 point 6,
        REVIEW-SECURITY-2 V6)."""
        with self._key_lock:
            current = self._key and self._key["id"]
        made = (self._record(OTK + current) or {}).get("made") if current else None
        if made is None or self.engine.clock() - made < protocol.DECIDE_WITHIN:
            return                              # a clock that went back keeps them too: a note may be on its way (F5)
        needed = {current, *(move["otk"] for move in self.store.moves(open_only=True))}
        for name, offer in list(self._offers.items()):
            if self.store.move(name) is None and name not in self._unwritten.get(offer["giver"], {}):
                needed.add(offer["otk"])        # a take may still open it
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
        removed = [{"id": name, "outcome": "declined", "epoch": epoch, "reason": reason} for name, (epoch, reason) in
                   self._unwritten.get(peer, {}).items() if listed is None or name in listed]
        return [{"id": move["id"], "outcome": move["state"], "epoch": move["epoch"],
                 "reason": move["reason"] if move["state"] == "declined" else None} for move in chosen] + removed

    def _works(self, row):
        """This Mac's own sign-in of the account works, as far as it knows: the provider hasn't said otherwise. A refused
        look (`_refused`) is not its word (§0A A29 point 1)."""
        return row is not None and not is_frozen(row) and row["credential_state"] != "reauth_required" and (
            row["flags"].get("health", "ok") != "needs_signin")

    @staticmethod
    def _refused(row):
        """The provider refused a look at the Codex sign-in in this Mac's own auth.json although its access token had
        more than an hour left (accounts.py notes when). Not dead, as only the provider's word on a sign-in makes it
        dead; but nothing goes by itself, and it counts as working for nobody (§0A A28 point 7, A29 point 1)."""
        return row["provider"] == CODEX and row["flags"].get("refused") is not None

    def holdings(self):
        """A Linked Mac: what it holds, as ctl.holdings items (protocol.HOLDING), by its rows. An account whose move is
        still `freezing` is one of them, since nothing was sent. From U5 of Unlink on (LinkService.unlinked), the last
        word of this Mac: each account it had borrowed and keeps, with status `kept`, and not its own (`adopted`), which
        the Main Mac would take for an account it has just lent here (§6.8, §0A A14). A sign-in whose record is being
        repaired is not said to be dead (`repairing`)."""
        items, me, unlinked = [], self.store.meta("mac"), getattr(self.service, "unlinked", False)
        for link in self.store.accounts():
            provider, identity = link["provider"], link["identity"]
            row, move = self.rows.find(provider, identity), self.store.open_move(provider, identity)
            if link["holder"] != me or link["status"] not in protocol.HOLDING_STATUSES or row is None or (
                    move["state"] != "freezing" if move else is_frozen(row)) or unlinked and link["status"] == "adopted":
                continue
            about = {part: row[part] or None for part in ("email", "plan", "org")} if link["status"] == "adopted" else {}
            items.append({
                "provider": provider, "identity": identity, "main_id": link["main_id"], "epoch": link["epoch"],
                "status": "kept" if unlinked else link["status"], "keep": link["keep"],
                "idle_s": self.unused_for(link),
                "login_ends_at": login_ends(row["flags"]) if provider == CLAUDE else None,
                "health": ("ok" if self.repairing(row) else "needs_signin") if not self._works(row) else (
                    "refused" if self._refused(row) else row["flags"].get("health", "ok")),
                **({"label": row["label"] or APPS[provider], **about} if about else {})})
        return items

    def repairing(self, row):
        """The row says that its sign-in doesn't work only as its record is gone or can't be read, while the app here is
        signed in to that account: the live login puts the record right (engine._follow_record, then the next save),
        and none of that is the provider's word, which alone makes a sign-in dead (REVIEW-CODE-2 R2-6, §0A A29 point
        1). Else T7 on the Main Mac could bring back a put-away copy that is the very login this app uses. The one
        exception to "a row with no record is never said to work" (§0A A40 point 1), for the deck, `dead` and the
        holdings alike (`LinkService.recordless`)."""
        return self.engine.active_identity.get(row["provider"]) == row["identity"] and self._record(row["id"]) is None

    def accounts_for(self, peer):
        """The Main Mac: who has each account with a link row, as ctl.accounts items (protocol.ACCOUNT_STATE). Nobody is
        named while a move of it is open, as a "took" may be on its way (§6.11), and this Mac names itself only while its
        own sign-in works. To a removed Mac not the accounts it had when it was removed (`info.had`, §6.9 M3): with
        them in, a sign-in made here since would name this Mac at a higher epoch, and that Mac would put away what it
        was told it keeps."""
        items, me, known = [], self.store.meta("mac"), self.store.peer(peer)
        had = set((known["info"].get("had") or ()) if known is not None and known["removed"] is not None else ())
        for link in self.store.accounts():
            provider, identity, holder, status = link["provider"], link["identity"], link["holder"], link["status"]
            if protocol.account_ref(provider, identity) in had:
                continue                        # M3: what it had when it was removed is not named to it (§0A A12)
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
        """The Main Mac: what Linked Mac `peer` says it holds, gone by at once (`_holders`) and again by each pass."""
        self._held_there[peer] = {(one["provider"], one["identity"]): one for one in holdings}
        self._soon(self._holders)

    def on_accounts(self, accounts):
        """A Linked Mac: who has each account, as the Main Mac says, gone by at once (`_outdated`) and again by each
        pass."""
        self._accounts = {one["ref"]: one for one in accounts}
        self._soon(self._outdated)

    def _soon(self, work):
        """`work` on the move thread right after the note that asks for it, as a pass would do it: a copy that the note
        outdates goes out of use before anything else can use it."""
        def job(_tell):
            if self.started and not self.engine.stopping.is_set() and self._settled():
                self._try(work)
        self.queue.add(job)

    # ---- the highest epoch wins, on every fresh ctl (§6.11) ----
    def _outdated(self):
        """A Linked Mac, by the Main Mac's newest fresh `accounts`. A sign-in held here that another Mac has at the same
        epoch or a higher one, or that is in `conflict`, goes out of use at once and waits for no session: Claude Code's
        is put away (T2 to T5 at that epoch; B3 takes a live login out, and `ghost` says so), Codex's deleted, as it can
        be the very sign-in that the other Mac has. Only an open move of the account, a switch of that app and an
        unfinished transaction come first. Where this Mac is named at a higher epoch, it takes that epoch over. Where
        nobody is named, or another Mac at a lower epoch, nothing changes: the copy here may be the only one that
        works, and the Main Mac takes this Mac as the holder once it has read its holdings. An account nobody had here
        since its move was forgotten (§6.9) is the Main Mac's where it names itself at that epoch or a higher one: it
        took that move after all."""
        me, main = self.store.meta("mac"), self.store.meta("main")
        for link in self.store.accounts():
            provider, identity = link["provider"], link["identity"]
            entry = self._accounts.get(protocol.account_ref(provider, identity))
            if entry is not None and (link["holder"], link["status"], entry["holder"]) == (None, "signin", main) and (
                    entry["epoch"] >= link["epoch"] and self.store.open_move(provider, identity) is None) and (
                    (row := self.rows.find(provider, identity)) is None or is_frozen(row)):
                with self._step():
                    self.store.set_account(provider, identity, holder=main, status="held", epoch=entry["epoch"])
                diagnostics.log("link.given_back", provider=provider)
                self._changed()
                continue
            if entry is None or link["holder"] != me or link["status"] != "held" or self._switching(provider) or (
                    self.store.open_move(provider, identity) is not None):
                continue
            if entry["holder"] == me:
                if entry["epoch"] > link["epoch"]:
                    self._take_epoch(provider, identity, entry["epoch"])
            elif entry["status"] == "conflict" or entry["holder"] is not None and entry["epoch"] >= link["epoch"]:
                self._out_of_use(provider, identity, entry)

    def _switching(self, provider):
        """A switch of this app runs, or one that was cut short isn't settled yet."""
        engine = self.engine
        return bool(engine.recovery) or self.unsettled(provider) or engine.runner.busy and (
            (job := engine.runner.pending()) is None or job["provider"] in (None, provider))

    def _out_of_use(self, provider, identity, entry):
        row = self.rows.find(provider, identity)
        if row is None or is_frozen(row):
            return
        live = provider == CLAUDE and bool(self.cli._live) and self.cli._live[0] == row["id"]
        answer = {}
        self._retire(provider, identity, answer.update, epoch=entry["epoch"], checks=False)
        move = self.store.move(answer["move"]) if "move" in answer else None
        if move is None or move["state"] != "retired":
            return
        diagnostics.log("link.outdated", provider=provider, acct=diagnostics.account_ref(row["id"]),
                        conflict=entry["status"] == "conflict")
        if live and not self.cli._live:
            holder = entry["holder"]
            self._alert("ghost", account=row["id"], label=row["label"], provider=CLAUDE, mac=self.service.name(),
                        uses=None, holder=self._name(holder) if holder is not None else None)

    def _take_epoch(self, provider, identity, epoch):
        """The Main Mac names this Mac at a higher epoch than its own (it took this Mac as the holder, §6.11): beside
        the sign-in first, then in the row (§6.1)."""
        row = self.rows.find(provider, identity)
        if row is None or is_frozen(row):
            return
        with self._account(row["id"]):
            self.set_epoch(row, epoch)
            with self._step():
                self.store.set_account(provider, identity, epoch=epoch)
        diagnostics.log("link.epoch_taken", provider=provider, acct=diagnostics.account_ref(row["id"]))
        self._changed()

    def _holders(self):
        """The Main Mac, by each Linked Mac's newest fresh ctl. An account that Mac holds is nobody's (`signin`) when it
        lists it neither in `holdings` nor in `moves`, or says its sign-in is dead: a holder without a working sign-in
        does not hold. A `refused` one still holds (§0A A29 point 1). Then each of its holdings (`_holding`), and each
        sign-in of its own (`adopted`, `_shown`); one that it no longer names goes (`_unshown`). An open move of the
        account comes first. A claim's notice goes once that Mac no longer names the account, in its holdings or in its
        moves: one on its way is in neither, and a claim made as its return is declined (`_own_out`) stands."""
        for peer, held in list(self._held_there.items()):
            known = self.store.peer(peer)
            if known is None or known["removed"] is not None:
                continue
            listed = set(self._listed.get(peer, {}).values())
            for link in self.store.accounts():
                key = (link["provider"], link["identity"])
                if link["holder"] != peer or link["status"] not in ("lent", "adopted") or self.store.open_move(
                        *key) is not None:
                    continue
                one = held.get(key)
                if link["status"] == "adopted":
                    if one is None and key not in listed:
                        self._unshown(peer, link)
                    continue
                if one is None and key not in listed or one is not None and one["status"] == "held" and (
                        one["health"] == "needs_signin"):
                    with self._step():
                        self.store.set_account(*key, holder=None, status="signin")
                    diagnostics.log("link.nobodys", provider=key[0], mac=protocol.short_ref("mac", peer))
                    self._changed()
            for one in held.values():
                if self.store.open_move(one["provider"], one["identity"]) is not None:
                    continue
                if one["status"] == "held":
                    self._holding(peer, one)
                elif one["status"] == "adopted":
                    self._shown(peer, one)
            claimed = self.store.peer(peer)["info"].get("claimed") or {}     # with the claims made just now
            refs = {protocol.account_ref(*key) for key in (*held, *listed)}
            ended = {ref: self.engine.clock() for ref, gone in claimed.items() if gone is None and ref not in refs}
            if ended:
                self.store.note_peer(peer, claimed={**claimed, **ended})
                self._changed()

    def _holding(self, peer, one):
        """One holding of Linked Mac `peer` (status `held`). Above the account's row: that Mac is the holder, and a usable
        copy here is put away; without a lend to that Mac at exactly that epoch on record here, that is only a claim:
        told wherever it is met, and what is put away is kept (§0A A10, A38 point 1). A claim never takes the account
        from another Mac that the row names: that Mac keeps it, and the claim is only told (§0A A38 point 2; also
        where this Mac named that Mac itself, as its sign-in may be the only one that works). At the row's epoch or a lower one it counts only where this Mac's books
        explain it (`_explained`); else it is passed over, with a log line, and epoch 0 never counts (§0A A34 point 3).
        Explained, at the same epoch as another holder's: nobody can tell which copy is the newer one, so the row says
        `conflict`, at next_epoch(), and this Mac's own copy is put away. Otherwise, where the row names nobody, or this
        Mac with a sign-in that doesn't work, and the holding's sign-in works: that Mac is the holder, at the holding's
        epoch when it is the row's, else at next_epoch() (§0A A11, A14, A15). A row in `conflict`, or one the owner
        removed here (§5.3), stays as it is; a dead sign-in holds nothing, and a `refused` one counts as working for
        nobody (§0A A29 point 1)."""
        provider, identity, epoch = one["provider"], one["identity"], one["epoch"]
        row, link, me = self.rows.find(provider, identity), self.store.account(provider, identity), self.store.meta("mac")
        if link is None and row is not None and not is_frozen(row):
            link = {"holder": me, "epoch": 0, "status": "held"}     # this Mac's own, which no move has touched yet
        if row is None or link is None or link["status"] == "conflict" or one["health"] == "needs_signin":
            return
        holder = link["holder"]
        if holder == peer and epoch == link["epoch"]:
            return
        works, mine = one["health"] == "ok", holder == me and self._works(row)
        if epoch > link["epoch"]:
            claim = not self._lent_to(peer, provider, identity, epoch)
            if claim and holder not in (None, me, peer):
                self._claim_told(peer, row, epoch)      # that Mac keeps the account (§0A A38 point 2)
            else:
                self._now_there(peer, row, epoch, status="lent", claim=claim)
        elif not self._explained(peer, provider, identity, epoch):
            self._passed_over(peer, provider, identity, epoch)
        elif epoch == link["epoch"] and holder not in (None, peer) and (holder != me or mine) and works:
            self._now_there(None, row, self.store.next_epoch(), status="conflict")
        elif works and (holder is None or holder == me and not mine):
            self._now_there(peer, row, epoch if epoch == link["epoch"] else self.store.next_epoch(), status="lent")

    def _lent_to(self, peer, provider, identity, epoch):
        """A lend of this account to Mac `peer` at exactly `epoch` is on record here, which that Mac may have taken."""
        return any((move["kind"], move["provider"], move["identity"], move["receiver"], move["epoch"]) == (
            "lend", provider, identity, peer, epoch) and move["state"] in ("sent", "took", "forgotten")
            for move in self.store.moves(peer=peer))

    def _explained(self, peer, provider, identity, epoch):
        """This Mac's books say that Mac `peer` may hold the account at `epoch` (§0A A34 point 3): the link row names it
        the holder there, a lend to it at exactly that epoch is on record (the moves, or the ledger item's mark), or
        this Mac named it the holder at that epoch without a lend (`named`, `_now_there`: a claim it believed, or
        `_holding`'s next epoch), which still counts once the row names nobody. Epoch 0 is never a holding's."""
        if epoch < 1:
            return False
        link, ref = self.store.account(provider, identity), protocol.account_ref(provider, identity)
        if link is not None and (link["holder"], link["epoch"]) == (peer, epoch) or self._lent_to(
                peer, provider, identity, epoch):
            return True
        ledger, known = self.service.keyring.load_ledger(), self.store.peer(peer)
        mark = ledger and ledger.out.get(ref)
        return bool(mark) and (mark.to, mark.epoch) == (peer, epoch) or known is not None and (
            known["info"].get("named") or {}).get(ref) == epoch

    def _passed_over(self, peer, provider, identity, epoch):
        """A holding that no give explains changes nothing (§0A A34 point 3). The log says so, once for each epoch."""
        if self._passed.get((peer, provider, identity)) != epoch:
            self._passed[peer, provider, identity] = epoch
            diagnostics.log("link.holding_passed_over", lvl="warning", provider=provider,
                            mac=protocol.short_ref("mac", peer))

    def _named_holder(self, holder, provider, identity, epoch):
        """Mac `holder` is named the holder at `epoch` by this Mac itself: noted in its `info.named`, one epoch for each
        account, so that its holding there is explained also when the row names nobody by then (`_explained`)."""
        known = self.store.peer(holder)
        if known is not None:
            named = known["info"].get("named") or {}
            self.store.note_peer(holder, named={**named, protocol.account_ref(provider, identity): epoch})

    def _shown(self, peer, one):
        """§7.4 on the Main Mac: Linked Mac `peer`'s own sign-in (`adopted`) counts only where nobody else has the
        account. Without a row here a frozen one is made that only shows it (`flags.shows`), from the holding's `label`,
        `plan` and `org`, never its e-mail, which is that Mac's word: R5 gives the row the provider's once the sign-in
        comes (§0A A21, A23 point 3); at most ADOPTED_ROWS_MAX of them for one Mac (§0A A11). A frozen row whose link row
        names that Mac `adopted`, or nobody at the same epoch (its own sign-in, which died and works again), shows it
        too. A row this Mac holds, one another Mac holds or that is in `conflict`, and one that 2.3 froze, without a
        link row, stay as they are; a holding whose sign-in is dead holds nothing.

        It is no way round a claim (§0A A45 point 1, REVIEW-RECHECK-END N2): where the link row names that Mac `lent`,
        by a lend or by a claim, it changes nothing; where the row names nobody and the holding's epoch is above the
        row's, it is the claim it is, believed and told as any claim (`_now_there`, A10, A38 points 1 and 4). The row's
        epoch never goes down. One honest case is no claim (added 00:43, the second re-check's N-B): a Mac that the
        owner removed here while it had the account, and linked again since (`_here_again`). Its holding is shown, as
        before, and the merge plan there gives the account to this Mac."""
        provider, identity = one["provider"], one["identity"]
        row, link = self.rows.find(provider, identity), self.store.account(provider, identity)
        if one["health"] == "needs_signin" or row is not None and (not is_frozen(row) or link is None) or (
                link is not None and (link["holder"] not in (None, peer) or link["status"] == "conflict")):
            return
        if link is not None and (one["epoch"] < link["epoch"] or link["holder"] == peer and (
                link["status"] != "adopted" or link["epoch"] >= one["epoch"])):
            return
        if row is not None and link["holder"] is None and one["epoch"] > link["epoch"] and not self._here_again(
                peer, provider, identity):
            self._now_there(peer, row, one["epoch"], status="lent", claim=not self._lent_to(
                peer, provider, identity, one["epoch"]))
            return
        if row is None:
            if sum(other["flags"].get(SHOWS) == peer for other in self.rows.accounts()
                   if is_frozen(other)) >= protocol.ADOPTED_ROWS_MAX:
                return
            label = one.get("label") if isinstance(one.get("label"), str) and one["label"].strip() else APPS[provider]
            key = self.rows.save_account(provider, identity, label[:64], plan=one.get("plan") or "",
                                         org=one.get("org") or "", owner="moved")
            self.rows.update(key, flags={**self.rows.account(key)["flags"], SHOWS: peer})
        else:
            key = row["id"]
        with self._step():
            self.store.set_account(provider, identity, main_id=key, holder=peer, status="adopted", epoch=one["epoch"],
                                   **NEW_HOLDING)
        diagnostics.log("link.shown", provider=provider, acct=diagnostics.account_ref(key),
                        mac=protocol.short_ref("mac", peer))
        self._changed()

    def _here_again(self, peer, provider, identity):
        """Linked Mac `peer` is one that the owner removed here while it had this account, linked again since (§0A A45
        point 1, added 00:43): the `had` of a removed Mac names the account, that removal isn't later than this Mac's
        linking, and both gave themselves one name (`own_name`, `same_name`), as a Mac that is linked again has a new
        id. This Mac does have a record of lending it then. Not a Mac linked before the removal, also one that calls
        itself by that name now; not an account the removed Mac didn't have."""
        known, ref = self.store.peer(peer), protocol.account_ref(provider, identity)
        return known is not None and any(
            gone["removed"] is not None and gone["removed"] <= known["added"] and ref in (gone["info"].get("had") or ())
            and same_name(own_name(gone), own_name(known)) for gone in self.store.peers(removed=True))

    def _unshown(self, peer, link):
        """Linked Mac `peer` names its own sign-in no more (it is removed there, or put away): a row that only showed it,
        which never held a sign-in here, goes with its link row; any other row's account is nobody's (`signin`)."""
        provider, identity = link["provider"], link["identity"]
        row = self.rows.find(provider, identity)
        only_shows = row is not None and is_frozen(row) and row["flags"].get(SHOWS) == peer and not (
            self.vault.path(row["id"]).exists())
        with self._step():
            if only_shows:
                self.store.drop_account(provider, identity)
            else:
                self.store.set_account(provider, identity, holder=None, status="signin")
        if only_shows:
            self.rows.remove(row["id"])
        diagnostics.log("link.unshown", provider=provider, mac=protocol.short_ref("mac", peer), removed=only_shows)
        self._changed()

    def _now_there(self, holder, row, epoch, *, status, claim=False, next_to=None):
        """The Main Mac writes who has the account now. Its own usable copy is put away first, in the same retire (T3,
        T4): else the next `/login` here would be saved as this Mac's own, and two Macs would have the account. A claim
        is told in the same step, wherever it is met (§0A A38 point 1): by `_retired` where this Mac's own sign-in was
        put away for it, else here, where nothing of this Mac's own was. A Mac named the holder is noted as such
        (`_named_holder`). `next_to`: `_begin`'s."""
        provider, identity = row["provider"], row["identity"]
        if not is_frozen(row):
            if holder is not None:
                self._named_holder(holder, provider, identity, epoch)
            self._retire(provider, identity, lambda _answer: None, epoch=epoch, checks=False, receiver=holder,
                         status=status, claim=claim and holder is not None, next_to=next_to)
            return
        new = False
        with self._step():
            if holder is not None:
                self._named_holder(holder, provider, identity, epoch)
                if claim:
                    fields, new = self._claim_note(holder, provider, identity, epoch)
                    if fields:
                        self.store.note_peer(holder, **fields)
            self.store.set_account(provider, identity, main_id=row["id"], holder=holder, status=status, epoch=epoch,
                                   **NEW_HOLDING)
        diagnostics.log("link.holder", provider=provider, acct=diagnostics.account_ref(row["id"]), status=status)
        if new:
            self._claim_line(holder, row)
        self._changed()

    def _claim_told(self, peer, row, epoch):
        """§0A A38 point 2: a claim of Mac `peer` that changes nothing here, as another Mac that the row names has the
        account, is told all the same (point 1). It ends as any claim does."""
        provider, identity = row["provider"], row["identity"]
        with self.store.transaction():
            fields, new = self._claim_note(peer, provider, identity, epoch)
            if fields:
                self.store.note_peer(peer, **fields)
        if new:
            self._claim_line(peer, row)
            self._changed()

    def _claim_note(self, peer, provider, identity, epoch):
        """(`note_peer`'s arguments, whether the claim is new) for a claim of Mac `peer` at `epoch` (§0A A38 point 1).
        `info.claimed` has it standing (None) until it ends (that Mac no longer names the account, Remove This Mac,
        Dismiss), and `info.told` the highest epoch told for it, so that a claim is told once and not at each ctl,
        also after it ended: only one at a higher epoch is new."""
        ref, info = protocol.account_ref(provider, identity), self.store.peer(peer)["info"]
        claimed, told = info.get("claimed") or {}, info.get("told") or {}
        last = told.get(ref) if _number(told.get(ref)) else 0
        higher = {"told": {**told, ref: epoch}} if epoch > last else {}
        if ref in claimed and claimed[ref] is None or not higher:
            return higher, False
        return {"claimed": {**claimed, ref: None}, **higher}, True

    def _claim_line(self, peer, row):
        """The history line of a claim that put nothing of this Mac's own away (§0A A38 point 4), in that Mac's count
        of lines an hour (A34 point 2)."""
        diagnostics.log("link.claim", mac=protocol.short_ref("mac", peer), provider=row["provider"], away=False)
        self.service._line(peer, CLAIM_UNLENT.format(mac=self._name(peer), label=row["label"]))

    def on_recall(self, recall):
        """A Linked Mac: what the Main Mac asks for now (§6.7). Its own rows copy it, so the wish outlives a restart; one
        the Main Mac no longer lists was taken back (Never Mind), or is back there."""
        me, asked = self.store.meta("mac"), {(one["provider"], one["identity"]): one["at"] for one in recall}
        changed = False
        for link in self.store.accounts():
            at = asked.get((link["provider"], link["identity"])) if link["holder"] == me else None
            if link["recall"] != at and (at is not None or link["recall"] is not None):
                self.store.set_account(link["provider"], link["identity"], recall=at)
                changed = True
        if changed:
            self._changed()

    # ---- each tick ----
    def tick(self, now, machine):
        """Once per engine tick: counts the idle time, and queues one `_pass`. `machine` is the tick's observation of the
        processes."""
        self._count_idle(machine)
        if not self._passing:
            self._passing = True                # before: inline, the pass runs inside `add` and clears it
            try:
                self.queue.add(lambda _tell: self._pass(machine))
            except BaseException:               # not queued (no thread could start, say): the next tick tries again
                self._passing = False
                raise

    def _pass(self, machine):
        """Whatever may have to be done, or done again: each part on its own, so that one that fails doesn't stop the
        others, and all of it cheap when there is nothing to do."""
        self._passing = False
        # A copied Mac's database names the link it came with, in which it never speaks (§6.11): its pass is that of a
        # Mac without a link, `copied.tick` alone.
        linked = self.store.role() != "standalone" and not self.service.keyring.copied(self.store)
        ending = linked and self.store.role() == "linked" and self._ending()
        if not self.started or self.engine.stopping.is_set():
            return
        if linked and not self._settled():
            self._raise()
            if not self._settled():
                return                          # the keychain is locked: no note leaves, and nothing is deleted
            self._changed()
        if not linked:
            from . import copied                # here, not at the top: copied.py reads this module's names
            self._try(copied.tick, self, machine)     # a copied Mac: F3 and F4; after Use Them Here, C5 (§6.11)
            if self.service.keyring.copied(self.store):
                return                          # nothing of the copied link goes before its owner has decided
        self._try(self._leftovers)
        if linked:
            self._try(self._expire)
        if self._haunted is not None:
            self._try(self._lay_ghost)
        if not linked:
            return
        for move in self.store.moves(open_only=True):
            if (move["side"], move["state"]) == ("giver", "freezing") and (move["kind"] in ("lend", "return") or (
                    move["kind"] == "retire" and move["reason"] != TYPED)):
                self._try(self._undo, move)     # only one that was cut short is still there
            elif (move["kind"], move["reason"], move["state"]) == ("retire", TYPED, "freezing"):
                self._try(self._typed_leftover, move)
            elif move["state"] == "taking":
                if ending and not self.vault.path(IN + move["id"]).exists():
                    self._try(self._decline, move, "not_linked")        # U3: one without its sign-in ends (§0A A10)
                else:
                    self._try(self._take, move)
        self._try(self._codex_by_hand)
        self._try(self._deliveries)
        for peer in self.store.peers(removed=True):
            self._try(self._hear, peer["mac"])
            if peer["mac"] in self._listed:
                self._try(self._consider, peer["mac"])
        if self.store.role() == "main":
            self._try(self._goodbyes)
            self._try(self._holders)
            self._try(self._bring_back)
            self._try(self._watch_codex, machine)
            if self.store.meta("status") == "leaving":
                self._try(self._stopping)       # X2 to X4 again, after a crash or while a leftover waits (§6.8)
            else:
                self._try(self._lend_again)
        else:
            self._try(self._adopt_rows)
            self._try(self._outdated)
            if not ending:                      # nothing new goes by itself once Unlink has begun: U2 decides
                self._try(self._offer_back)
                self._try(self._swapped)
                self._try(self._returns)
            self._try(self._use)
            self._try(self._resume)
            if ending:
                self._try(self._unlinking)
        self._try(self._codex_back_in)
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
            if (move["side"], move["state"]) == ("giver", "freezing") and (move["kind"] in ("lend", "return") or (
                    move["kind"] == "retire" and move["reason"] != TYPED)):
                try:
                    self._undo(move, locks=START_LOCKS)
                except KeychainError:
                    raise
                except (DeckError, OSError, sqlite3.Error) as exc:       # Claude Code's locks, say: each pass tries again
                    diagnostics.log("link.undo_waits", lvl="warning", code=getattr(exc, "code", None))
        from . import restore                   # here, not at the top: restore.py reads this module's names
        restore.vault_only(self)
        self.started = True
        if not self._settled():
            self.service.raise_ledger()

    def restore(self, standing) -> dict:
        """Puts a data folder right that is older than the ledger item. `standing` is Keyring.check's answer with
        `data` "restored", and its docstring says what each row asks for. The database's `ledger` is raised last, so a
        crash makes the next start do it all again; after a link's end that last step is Keyring.forget(store).
        {"away": [labels put away], "signin": [labels that ask for a sign-in]}, for the event, the alert and the
        notice. It is built in link/restore.py, beside the moves (reports/P3.md, "For the lead" 19)."""
        from . import restore                   # here, not at the top: restore.py reads this module's names
        return restore.restore(self, standing)

    # ---- a copied Mac (§6.11): built in link/copied.py (reports/P3.md, "For the lead" 21) ----
    def freeze_copy(self, standing) -> None:
        """F1 and F2, once, at the first start on a copied Mac; F3 and F4 run from `tick`. Then its moves have started:
        `__init__` went by the role of the link the copy came with, and `recover()` never runs on a copy."""
        from . import copied
        answer = copied.freeze_copy(self, standing)
        self.started = True
        return answer

    def copy_plan(self) -> dict:
        """The plan of Use Them Here (§8.3)."""
        from . import copied
        return copied.copy_plan(self)

    def copy_use(self) -> None:
        """Use Them Here, C1 to C4, on the move thread (§6.11, §0A A32 point 4), so never beside F3 and F4: `busy` when
        that thread can't take it now. C5 runs from `tick`."""
        from . import copied
        if self.queue.ask(lambda tell: tell(copied.copy_use(self) or True), None) is None:
            raise DeckError(self._say(BUSY), "busy")

    def signing_out(self, provider):
        """The words for a switch of `provider` on a copied Mac while F3 or F4 isn't done with it: the next pass takes
        the copied login out of the app first (§6.11). None otherwise."""
        from . import copied
        if not copied.signing_out(self, provider):
            return None
        from .pairing import SIGNING_OUT
        return SIGNING_OUT.format(app=APPS[provider])

    def copy_away(self) -> list:
        """J1, for P7's join: [{"move", "provider", "identity", "fingerprint", "spent"}] of each `link-retired` written."""
        from . import copied
        return copied.copy_away(self)

    def copy_gone(self) -> None:
        """J3."""
        from . import copied
        return copied.copy_gone(self)

    # ---- deliver (§6.5) ----
    @contextmanager
    def _deliver_lock(self, provider):
        """What decides about a new sign-in: Claude Code's mutex first, as a window's poll holds it, then this one."""
        with self.cli.mutex if provider == CLAUDE else nullcontext(), self._delivering:
            yield

    def deliver(self, provider: str, record: dict, *, discard) -> dict:
        """A new sign-in made on this Mac (Add, Sign In Again), §6.5, wherever 2.3 would have saved it. `record` is what
        it would have saved: a terminal record (claude_cli.profile) or Codex's auth.json. `discard()` is the caller's
        clean-up of the sign-in folder (D3), called once the sign-in is stored and only then. Runs on the caller's
        thread; a window's poll holds `cli.mutex`.

        {"kept": <account id>} when it is now that account's record here, as Sign In Again saves one ({"kept": None}:
        it was not new); else {"move": <id>, "message": <for the window>}: it waits sealed, for the Main Mac or, on the
        Main Mac, for the Mac that has the account, or it was put away."""
        fp, identity = _fingerprint(provider, record), _account_of(provider, record)
        if fp is None or not identity:
            raise DeckError("This sign-in is incomplete. Sign in again.", "login_needed")
        with self._deliver_lock(provider):
            row, known = self.rows.find(provider, identity), self._delivered(provider, identity, fp)
            if self._has_login(row, fp) or self.store.ghost_of(provider, fp) is not None or (
                    known is not None and known["closed"] is not None):
                discard()                       # not new: it lies in a folder whose clean-up had failed
                return {"kept": None}
            if known is None and (self._holds(row) or row is None and self.store.role() == "main"):
                key = self._sign_in_here(provider, record)
                discard()
                return {"kept": key}
            if known is None:
                known = self._begin_delivery(provider, identity, record, fp)
            elif not self.vault.path(OUT + known["id"]).exists():
                self._seal_delivery(known, record)          # D1 was cut short
            discard()
            answer = self._decide_delivery(known) if self.started else None
        self._changed()
        if answer is None or answer.get("move") and answer["message"] is None:
            self.queue.add(lambda _tell: self._deliveries(), wait=True)
            answer = {"move": known["id"], "message": self._delivering_text(provider, identity, record)}
        return answer

    def _has_login(self, row, fp):
        """The account's usable row here has this very sign-in."""
        return row is not None and not is_frozen(row) and _fingerprint(row["provider"], self._record(row["id"])) == fp

    def _holds(self, row):
        """§6.1: this Mac holds the account: its row is usable and no move of it is open."""
        return row is not None and not is_frozen(row) and self.store.open_move(row["provider"], row["identity"]) is None

    def _delivered(self, provider, identity, fp):
        """The newest delivery of this very sign-in from here, open or closed, or None."""
        found = [move for move in self.store.moves() if (move["side"], move["kind"], move["provider"], move["identity"],
                                                         move["fingerprint"]) == ("giver", "deliver", provider, identity, fp)]
        return found[-1] if found else None

    def _sign_in_here(self, provider, record, *, epoch=None, later=False, back=False):
        """A new sign-in saved as 2.3 saves it: over the account's usable row (Sign In Again), or as a new account.
        `epoch`: the link's epoch it is saved at, beside it (§6.1). `later`: it waited sealed, so it is saved as one
        made on another Mac is, and never replaces a newer version of the same sign-in (`older`; §0A A24 point 3).
        `back`: a put-away one that T7 brings back, which `ghost_of` may name (§6.14)."""
        if provider == CLAUDE:
            record = {part: value for part, value in record.items() if part != "touched"}
            if epoch is not None:
                record["link_epoch"] = epoch
            return self.cli.save(record, source="delivery" if later else "enrollment")
        instead_of = None if back else self._codexs_away(record, later=later)
        key = self.engine.accounts.save(CODEX, record, codex.Codex.identity(record), source="login", owner="v2",
                                        back=back, instead_of=instead_of)
        if epoch is not None:
            self.vault.put(EPOCH + key, {"v": 1, "epoch": epoch})
        return key

    def _codexs(self, identity):
        """The login of this account that Codex here has; None: another account's, none, or one that can't be read."""
        try:
            login = self.engine.providers[CODEX].current()
        except DeckError:
            return None
        return login if codex.identity_key(login) == identity else None

    def _codexs_away(self, record, *, later=False):
        """Codex here may be signed in to the account of the new sign-in `record` with another login (§0A A53). Nothing
        else would put the new one into Codex, and whatever takes the account out of use here saves Codex's login over
        the row's record first, as that is normally the one in use (`_save_codex`): the new one would be lost. So
        Codex's is put away before the new one is saved, whether it still works or not: it is never saved again
        (`AccountService.left`), and Codex gets the new one once no Codex runs here (`_codex_back_in`). The row has it
        until then, also where Codex had renewed it by itself, so a crash in between leaves the account as it was. It
        gets the mark of a copied Mac's, so nothing brings it back (T7, Unlink, Stop Linking), and `replaced`, so
        nothing sends it (T6; §0A A56): the provider has mostly ended it, or Codex renews it and it is a used-up one.
        Returns Codex's login, which the new one takes the place of whichever ends later, or None where nothing is
        done.

        `later`: `record` waited sealed, so Codex's login may be the newer one: one that ends later stays, unless a look
        at it was refused. Nothing is done either where the row is frozen, or for a `record` that replaces no other
        (`codex.freshness`)."""
        identity, ends = codex.identity_key(record), codex.freshness(record)
        row, login = self.rows.find(CODEX, identity), self._codexs(identity)
        fp = codex.fingerprint(login)
        if fp in (None, codex.fingerprint(record)) or is_frozen(row) or ends is None or later and (
                codex.freshness(login) or 0.0) > ends and not (row and self._refused(row)):
            return None
        if all(_fingerprint(CODEX, one["record"]) != fp for _name, one in self._put_aways().get((CODEX, identity), ())):
            if row is not None:
                self._save_codex(row["id"])
            self._put_away(os.urandom(16).hex(), CODEX, identity, login, copied=True, replaced=True)
        return login

    def _begin_delivery(self, provider, identity, record, fp):
        """D1, then D2. A newer sign-in takes the place of a delivery of the account that still waits."""
        me = self.store.meta("mac")
        for older in self.store.waiting(provider, identity):
            if older["kind"] == "deliver":
                self._end_delivery(older)
        link, name = self.store.account(provider, identity), os.urandom(16).hex()
        self.store.add_move(name, kind="deliver", provider=provider, identity=identity, giver=me,
                            receiver=me if self.store.role() == "main" else self.store.meta("main"),
                            epoch=self.store.next_epoch(), side="giver", state="freezing",
                            main_id=link and link["main_id"], fingerprint=fp)
        move = self.store.move(name)
        self._seal_delivery(move, record)
        diagnostics.log("link.delivery", move=protocol.short_ref("mv", name), provider=provider)
        return move

    def _seal_delivery(self, move, record, *, rebuilt=False, retired=None):
        """D2: the sign-in kept as `link-out-<move>`, which no build reads as one, and never used or renewed here while
        it waits. `retired`: the `link-retired` it was made from (§6.14 T6, §0A A19 N65)."""
        if move["provider"] == CLAUDE:
            record = {**record, "touched": False}
        self.vault.put(OUT + move["id"], {
            "v": 1, "move": move["id"], "record": record, "rebuilt": bool(rebuilt),
            "waits": self._waits_there(move["provider"], move["identity"]),
            **({"retired": retired} if retired else {}), **{part: move[part] for part in (
                "kind", "provider", "identity", "main_id", "receiver", "epoch", "fingerprint", "spent", "swap_for")}})

    def _end_delivery(self, move):
        """A delivery that is never sent: its sign-in has its place by now, or a newer one took that."""
        self.store.set_move(move["id"], "aborted")
        self.vault.remove(OUT + move["id"])

    def _deliveries(self):
        """Each delivery in `freezing` is decided anew (§6.5): at each pass, so also after a move closed and at a start."""
        for move in self.store.moves(open_only=True):
            if (move["side"], move["kind"], move["state"]) == ("giver", "deliver", "freezing"):
                with self._deliver_lock(move["provider"]):
                    if (move := self.store.move(move["id"]))["state"] == "freezing":
                        self._try(self._decide_delivery, move)

    def _decide_delivery(self, move):
        """What becomes of a delivery in `freezing`. The caller has `_deliver_lock`. Answers as `deliver` does, with the
        message None while it only waits."""
        provider, identity, name = move["provider"], move["identity"], move["id"]
        waits = {"move": name, "message": None}
        out = self._record(OUT + name)
        if out is None:
            if not self._windows(provider):     # D1 was cut short, and its sign-in folder is gone too
                self.store.set_move(name, "aborted")
                self._changed()
            return waits
        if self.store.open_move(provider, identity) is not None:
            return waits                        # it waits beside that move (§0A A10)
        row = self.rows.find(provider, identity)
        if move["receiver"] == move["giver"]:
            return self._to_itself(move, out, row)
        if self._holds(row):                    # a "declined" brought the account back, or its move was undone
            return self._keep_delivery(move, out)
        if self._ending() and not out.get("rebuilt"):
            return self._own_delivery(move, out)       # U2: not sent any more (§6.8, §0A A10)
        self._send_delivery(move)
        return waits

    def _windows(self, provider):
        """A sign-in window or folder of this app is still there, which may hold the sign-in of a delivery (D1)."""
        if provider == CLAUDE:
            return bool(self.cli.enrollment) or self.vault.path("cli-enrollment").exists()
        return bool((self.engine.login or {}).get("_flow")) or any(
            self.engine.providers[CODEX].workspace.glob("login-*"))

    def _send_delivery(self, move):
        """D4: no other move of the account is open, fewer than MOVES_MAX are on their way to the Main Mac, and a try
        that came to nothing has had its pause (§6.2). One transaction: `sent`, `ledger` + 1; then the ledger item, then
        the note."""
        provider, identity, main = move["provider"], move["identity"], move["receiver"]
        try:
            self._may_move(provider, identity, peer=main, move=move["id"])
        except _Wait:
            return
        on_the_way = [one for one in self.store.moves(open_only=True, peer=main)
                      if (one["side"], one["state"]) == ("giver", "sent")]
        if len(on_the_way) >= protocol.MOVES_MAX or self._rest(provider, identity, move["fingerprint"], but=move["id"]):
            return
        with self._step():
            self.store.set_move(move["id"], "sent")
        diagnostics.log("link.sent", kind="deliver", move=protocol.short_ref("mv", move["id"]))
        self._changed()

    def _keep_delivery(self, move, out):
        """This Mac holds the account by now: the new sign-in replaces the record here, as Sign In Again does. One that
        came with a folder put back by hand is never saved here: it is put away (§0A A16), and one that T6 made of a
        put-away sign-in with the mark stays where it lay. One that T6 made of any other takes that `link-retired` with
        it, right after its record is saved (§6.14, N58), and comes back as T7 brings one: the retire that put it away
        gave it to no other Mac, so `left` doesn't hold it (P8-5).

        A sign-in that came back into the row by a declined give is replaced whatever a renewal since did to it (§6.5,
        P8-1): the owner made the new one on purpose while the account was away, and the Laptop's question to Claude
        (`_whose_fault`) renews the one that came back. That one is put away first while it works, as `_keep_out`
        puts away what isn't in the row (§0A A27 point 1). Only a newer version of this very sign-in stays (`older`,
        §0A A24 point 3)."""
        provider, identity, key = move["provider"], move["identity"], None
        if out.get("rebuilt") and not out.get("retired"):
            self._put_away(move["id"], provider, identity, out["record"], copied=True if provider == CODEX else None)
        elif not out.get("rebuilt"):
            row = self.rows.find(provider, identity)
            back = self._came_back(provider, row, _fingerprint(provider, out["record"]), move["created"])
            if back is not None and self._works(row):
                self._put_away(back["id"], provider, identity, self._record(row["id"]))
            key = self._sign_in_here(provider, out["record"], later=back is None, back=bool(out.get("retired")))
            if out.get("retired") and _fingerprint(provider, self._record(key)) == _fingerprint(provider, out["record"]):
                self.vault.remove(RETIRED + out["retired"])     # T6 made it of that one, which is in its row now (N58)
        self._end_delivery(move)
        self._changed()
        return {"kept": key}

    def _came_back(self, provider, row, fp, since):
        """The give of this Mac's that was declined at `since` or later and whose sign-in the row's record holds, also
        after a renewal; None when the record holds none of those, or holds the sign-in `fp` itself or a newer version
        of it."""
        held = _fingerprint(provider, row and self._record(row["id"]))
        if held is None:
            return None
        known = {held, *self._older(provider, row["id"], held)}
        if fp in known:
            return None
        return next((move for move in reversed(self.store.moves()) if move["side"] == "giver" and move["kind"] in (
            "lend", "return") and move["state"] == "returned" and move["closed"] >= since and (
            move["provider"], move["identity"]) == (provider, row["identity"]) and move["fingerprint"] in known), None)

    def _to_itself(self, move, out, row):
        """The Main Mac's own sign-in of an account it doesn't hold (§6.5, §0A A11). The Mac that has the account is
        there: it is put away. Nobody has it, that Mac is silent, or it says that its own sign-in is dead: it is taken,
        as Sign In Again. While the Main Mac can't tell yet, it waits."""
        provider, identity, me = move["provider"], move["identity"], move["giver"]
        if row is None or self._holds(row):
            # The record first, then one transaction that names this move as how the account came to be held here, so
            # the ledger item knows the Add was decided and a start deletes a `link-out` left of it (§0A A24 point 3).
            epoch = self.store.next_epoch()
            key = self._sign_in_here(provider, out["record"], epoch=epoch, later=True)
            self._saved_add(move, key, out["record"])
            with self._step():
                self.store.set_account(provider, identity, main_id=key, holder=me, status="held", epoch=epoch,
                                       **NEW_HOLDING)
                self.store.note_move(move["id"], epoch=epoch)
                self.store.set_move(move["id"], "aborted")
            self.vault.remove(OUT + move["id"])
            self._changed()
            return {"kept": key}
        link = self.store.account(provider, identity)
        if link is None:                        # frozen before this link, by 2.3: not the link's to give back
            return {"move": move["id"], "message": ELSEWHERE}
        holder = link["holder"]
        if holder not in (None, me) and link["status"] not in NOBODYS and not self.service.dead(
                protocol.account_ref(provider, identity)):
            there, words = self.service.there(holder), {"label": row["label"], "mac": self._name(holder)}
            if there is None:
                return {"move": move["id"], "message": HOLDER_SILENT.format(**words)}
            if there:
                self._put_away(move["id"], provider, identity, out["record"])
                self._end_delivery(move)
                self._changed()
                return {"move": move["id"], "message": HOLDER_HAS_IT.format(**words)}
        return {"kept": self._sign_in_again(move, out["record"])}

    def _sign_in_again(self, move, record):
        """Sign In Again on the Main Mac (§6.5): the record first, with its epoch, while the row is still frozen; then one
        transaction: owner "v2", held here at next_epoch(), the delivery to itself `aborted`; then the ledger item."""
        provider, identity, me = move["provider"], move["identity"], move["giver"]
        key, epoch = self.rows.find(provider, identity)["id"], self.store.next_epoch()
        with self._record_lock(provider, key):
            fields, digest, saved = self._fill(key, provider, record, epoch=epoch, signed_in=True)
            self._saved_add(move, key, record)
            with self._step():
                self.store.update_account(key, owner="v2", **fields)
                self.store.set_account(provider, identity, main_id=key, holder=me, status="held", epoch=epoch,
                                       **NEW_HOLDING)
                self.store.note_move(move["id"], epoch=epoch)       # the item names it (§0A A24 point 3)
                self.store.set_move(move["id"], "aborted")
            if digest is not None:
                self.rows.record_generation(key, digest, source="enrollment", health=saved["health"])
        self.vault.remove(OUT + move["id"])
        diagnostics.log("link.signed_in", acct=diagnostics.account_ref(key))
        self._changed()
        return key

    def _saved_add(self, move, key, record):
        """An Add that was put away and goes on again, after the database was put back, finds that copy beside its row
        once its sign-in is saved here: the same sign-in a second time, which T7 could bring back after a lend and a
        removal. It goes (§0A A28 point 1). One that `older()` kept out of the row stays put away."""
        fp = _fingerprint(move["provider"], record)
        if fp is not None and fp == _fingerprint(move["provider"], self._record(key)):
            self.vault.remove(RETIRED + move["id"])

    def _delivering_text(self, provider, identity, record):
        row = self.rows.find(provider, identity)
        label = row["label"] if row else self._label(provider, record)
        main = self._name(self.store.meta("main"))
        return (DELIVERING if self.service.reachable() else DELIVER_WAITS).format(label=label, main=main)

    # ---- D5: the answer to a delivery (§6.2) ----
    def _close_delivery(self, move, outcome, reason, epoch):
        """Only `taken` deletes the sign-in. One made of a sign-in that was put away here (T6) goes back there after any
        "declined", and that one goes too when the answer says so (`_drop_sent`)."""
        provider, identity, name = move["provider"], move["identity"], move["id"]
        out = self._record(OUT + name)
        rebuilt = bool((out or {}).get("rebuilt"))
        label = self._label_of(provider, identity, out)
        if outcome == "took" or reason == "taken" or out is None or out.get("retired"):
            with self._step():
                if outcome == "took" and self.store.account(provider, identity) is not None:
                    self.store.set_account(provider, identity, holder=move["receiver"], status="held",
                                           epoch=max(epoch or 0, move["epoch"]), **NEW_HOLDING)
                self.store.set_move(name, "took" if outcome == "took" else "returned", reason=reason)
        elif reason in DELIVER_AGAIN or rebuilt and reason in REBUILT_AGAIN:
            self._deliver_again(move, out, reason)
        elif reason == "held_elsewhere" or rebuilt:
            self._put_away(name, provider, identity, out["record"], copied=True if rebuilt and provider == CODEX else None)
            with self._step():
                self.store.set_move(name, "returned", reason=reason)
            if reason == "held_elsewhere":
                self._alert("put_away", label=label, mac=self._holder_name(provider, identity), provider=provider)
        else:
            self._adopt_delivery(move, out, reason)
        move = self.store.move(name)
        diagnostics.log("link.closed", kind="deliver", move=protocol.short_ref("mv", name), state=move["state"],
                        reason=reason)
        self._drop_sent(move)
        self._changed()
        if outcome == "took":
            self._alert("delivered", label=label, main=self._name(move["receiver"]), provider=provider,
                        waits=bool((out or {}).get("waits")))
            self.try_again(move["receiver"], provider)              # what works clears the mark (§7.2)
        elif reason == "unusable" and provider == CLAUDE and not rebuilt and out is not None and not out.get("retired"):
            self._unusable_there(move, label)       # for Codex the answer is about the sign-in alone (§0A A18)
        elif reason == "unusable" and out is not None and not out.get("retired"):
            row = self.rows.find(provider, identity)
            self._read_soon(row and row["id"])  # its look says whether it is dead (§0A A24 point 2, N71)
        elif reason == "capacity" and not rebuilt and out is not None:
            self.engine.notice(FULL_THERE.format(main=self._name(move["receiver"]), count=protocol.BROUGHT_MAX),
                               "warning")

    def _waits_there(self, provider, identity):
        """For the alert `delivered` (§6.5): the Main Mac's last deck lists no row of the account, so the delivery
        makes one, and the Main Mac's `link_accept_new` isn't off (the deck's own `accept_new`: the setting is each
        Mac's own, so it isn't in `settings`), so it waits there for the owner. Asked when the delivery is sealed: by its
        answer a newer deck may list it already. Without a deck nobody can say: False."""
        deck = self.service.deck
        if not isinstance(deck, dict):
            return False
        ref = protocol.account_ref(provider, identity)
        listed = any((one.get("link") or {}).get("ref") == ref for one in deck.get("accounts") or ())
        return not listed and deck.get("accept_new") is not False

    def _label_of(self, provider, identity, out):
        row = self.rows.find(provider, identity)
        return row["label"] if row else self._label(provider, (out or {}).get("record") or {})

    def _holder_name(self, provider, identity):
        """The name of the Mac that has the account, as the last deck says."""
        deck, ref = self.service.deck or {}, protocol.account_ref(provider, identity)
        holder = next(((one.get("link") or {}).get("holder") for one in deck.get("accounts") or ()
                       if (one.get("link") or {}).get("ref") == ref), None)
        return next((mac["name"] for mac in deck.get("macs") or () if mac["mac"] == holder), "Another Mac")

    def _deliver_again(self, move, out, reason):
        """The same record again (§6.2), as a new move, so never the same id with another key (§0A A12): in `freezing`
        beside the one that closes, and D4 sends it after `_rest`'s pause. The new `link-out` is there before the old
        one goes. A newer sign-in of the account that waits already takes its place."""
        provider, identity = move["provider"], move["identity"]
        waiting = [one for one in self.store.waiting(provider, identity) if one["kind"] == "deliver"]
        again = next((one for one in waiting if one["fingerprint"] == move["fingerprint"]), None)
        if not waiting:
            name = os.urandom(16).hex()
            self.store.add_move(name, kind="deliver", provider=provider, identity=identity, giver=move["giver"],
                                receiver=move["receiver"], epoch=self.store.next_epoch(), side="giver",
                                state="freezing", main_id=move["main_id"], fingerprint=move["fingerprint"])
            again = self.store.move(name)
        if again is not None and not self.vault.path(OUT + again["id"]).exists():
            self._seal_delivery(again, out["record"], rebuilt=out.get("rebuilt"))
        with self._step():
            self.store.set_move(move["id"], "returned", reason=reason)

    def _adopt_delivery(self, move, out, reason, *, state="returned"):
        """A declined delivery that this Mac keeps as an account it holds (`adopted`, §6.2), as `adopt` keeps a login
        (§7.4): the record first, while the row is frozen (a new one is made so); then one transaction: owner "v2", the
        link row `adopted` here at next_epoch(), the move `returned`, or `state` ("aborted" for one never sent, U2). If
        this Mac holds the account by now, it goes in as Sign In Again puts one. Returns the account's id."""
        provider, identity, name = move["provider"], move["identity"], move["id"]
        record, row = out["record"], self.rows.find(provider, identity)
        if self._holds(row):
            with self._deliver_lock(provider):
                key = self._sign_in_here(provider, record, later=True)
            self._saved_add(move, key, record)
            with self._step():
                self.store.set_move(name, state, reason=reason)
            return key
        if row is None:
            says = codex.Codex.identity(record) if provider == CODEX else {**record, "org": record.get("organizationUuid")}
            key = self.rows.save_account(provider, identity, self._label(provider, record), owner="moved",
                                         **{part: says.get(part) or "" for part in ("email", "plan", "org")})
        else:
            key = row["id"]
        epoch = self.store.next_epoch()
        with self._account(key), self._record_lock(provider, key):
            fields, digest, saved = self._fill(key, provider, record, epoch=epoch, signed_in=True)
            self._saved_add(move, key, record)
            with self._step():
                self.store.update_account(key, owner="v2", **fields)
                self.store.set_account(provider, identity, main_id=move["main_id"], holder=move["giver"],
                                       status="adopted", epoch=epoch, **NEW_HOLDING)
                self.store.set_move(name, state, reason=reason)
            if digest is not None:
                self.rows.record_generation(key, digest, source="enrollment", health=saved["health"])
        return key

    def _own_delivery(self, move, out):
        """U2 (§6.8) and `keep_deliveries`: a new sign-in that waited to be sent to the Main Mac isn't sent any more. It
        is saved here as this Mac's own (`adopted`), as a declined one is kept, and the delivery is `aborted` (§0A A10);
        one that T6 made of a put-away sign-in takes that `link-retired` with it, right after its record (N58). The
        caller has `_deliver_lock`. Answers as `deliver` does."""
        provider = move["provider"]
        key = self._adopt_delivery(move, out, None, state="aborted")
        if out.get("retired") and _fingerprint(provider, self._record(key)) == _fingerprint(provider, out["record"]):
            self.vault.remove(RETIRED + out["retired"])
        self.vault.remove(OUT + move["id"])
        diagnostics.log("link.delivery_kept", move=protocol.short_ref("mv", move["id"]), provider=provider)
        self._changed()
        return {"kept": key}

    def _unusable_there(self, move, label):
        """The Main Mac refused a sign-in made here: sign-ins of this app don't work there, and none goes by itself
        until the owner says Try Again (§6.2, §7.2)."""
        provider, main = move["provider"], move["receiver"]
        marks = (self.store.peer(main) or {"info": {}})["info"].get("unusable") or {}
        if provider not in marks:
            self.store.note_peer(main, unusable={**marks, provider: self.engine.clock()})
            row = self.rows.find(provider, move["identity"])
            self._alert("unusable", account=row and row["id"], giver=self.service.name(), mac=self._name(main),
                               label=label, provider=provider)

    def retire(self, provider: str, identity: str) -> dict:
        """Puts a Linked Mac's own sign-in away without sending it, for RETIRED_DAYS (§6.14): {"move": <id>}, a move of
        protocol.LOCAL_KINDS, {"waiting": <text>} while it can't go now (a session uses it, say), or {"refused": <text>}.
        The provider is never told."""
        answer = self.queue.ask(lambda tell: self._retire(provider, identity, tell), None)
        return {"waiting": self._say(BUSY)} if answer is None else answer

    def _retire(self, provider, identity, tell, *, epoch=None, checks=True, receiver=None, status=None, claim=False,
                next_to=None):
        """T1 to T4 of §6.14: B1 to B5 of §6.4 with a move of kind `retire`, whose giver is this Mac, then the sign-in is
        put away and the account is nobody's here. `checks`: T1, and the sessions of B2 and B4; a copy that a higher
        epoch elsewhere outdated goes without them, a running session going on with the access token it has, and a
        Codex one is not kept: it may be the very sign-in the other Mac has (§6.11). `epoch`: the move's, else the
        account's own. On the Main Mac (§6.11) its own sign-in is kept, Codex's too, and a login that is live in Claude
        Code is a ghost from then on (§6.1) instead of being taken out; `receiver` is the Mac that has the account now,
        `status` what T4 writes into the link row, and `claim` says that Mac's word alone tells it (§0A A10). A row whose
        record is gone goes as a dead one does; a login live in the app is saved again first, as always. `next_to`:
        `_begin`'s."""
        me, main = self.store.meta("mac"), self.store.role() == "main"
        row, link = self.rows.find(provider, identity), self.store.account(provider, identity)
        if row is None or is_frozen(row) or link is not None and link["holder"] not in (None, me):
            tell({"refused": NOT_HERE})
            return
        key, move = row["id"], None
        own = link["epoch"] if link is not None else 0
        try:
            with self._account(key):
                if checks:
                    self._may_retire(row)
                with self._record_lock(provider, key, look=True):
                    live, fp = self._live(provider)
                    live = live == identity
                    if live and provider == CODEX and (checks or main):
                        fp = self._save_codex(key)
                    row = self.rows.account(key)
                    if checks:
                        self._may_retire(row)
                    record = self._record(key)
                    if checks and not live and fp is not None and fp == _fingerprint(provider, record):
                        raise _Wait(CHANGED)            # in use under another account's name
                    # A login live in Codex is taken out whenever its sign-in is put away: a Codex that starts reads
                    # auth.json, and the sign-in can be the very one the other Mac has. One live in Claude Code on the
                    # Main Mac is a ghost from then on, which `_lay_ghost` replaces with the next account's.
                    clear = live and (checks or provider == CODEX or not main)
                    with self._claude_locks() if clear and provider == CLAUDE else nullcontext(lambda: None) as check:
                        if checks and (live or provider == CODEX):
                            self._unused(provider, record, live)
                        # On the Main Mac its own row's id is the account's `main_id`, by which readings are found.
                        move = self._begin("retire", row, receiver or me, epoch=max(own, epoch or 0),
                                           main_id=key if main else link and link["main_id"], next_to=next_to)
                        tell({"move": move["id"]})
                        if clear:
                            self._clear(move, check, sessions=checks)
                    away = self._put_aside(move, key, keep=checks or main or provider == CLAUDE)
                    self._retired(move, receiver, status=status, claim=claim, away=away)
                if clear and provider == CLAUDE:
                    self.engine.bump()
        except Exception as exc:
            if move is not None:
                self._failed(move, exc)
            elif isinstance(exc, DeckError):
                tell({"waiting": str(exc)})
            if not isinstance(exc, DeckError):
                raise

    def _may_retire(self, row):
        """T1: no "never" of §6.1 and no quiet time after a switch, and the reason still holds: the current deck shows a
        healthy sign-in of this account on another Mac. A dead one here goes too: T3 keeps nothing of it."""
        provider, identity = row["provider"], row["identity"]
        self._may_move(provider, identity, peer=self.store.meta("main"), sends=False)
        if provider == CLAUDE and self.cli.clock() < self.cli.quiet["until"]:
            raise _Wait(SILENT)
        if not self._healthy_elsewhere(provider, identity):
            raise _Wait(NOT_ELSEWHERE)

    def _healthy_elsewhere(self, provider, identity):
        """The current deck (`deck_is_current`, §6.11) shows a healthy sign-in of this account on another Mac: one that
        Mac holds, and not one whose move is open (`moving`) or has had no answer for a while (`unknown`)."""
        current = getattr(self.service, "deck_is_current", None)
        if current is None or not current():
            return False
        entry = self._in_deck(provider, identity) or {}
        link = entry.get("link") or {}
        return link.get("holder") not in (None, self.store.meta("mac")) and not link.get("dead") and not link.get(
            "refused") and entry.get("health", "ok") == "ok" and link.get("status") in ("held", "lent", "kept", "adopted")

    def _in_deck(self, provider, identity):
        """The account's entry in the last deck, or None."""
        ref = protocol.account_ref(provider, identity)
        return next((one for one in (self.service.deck or {}).get("accounts") or ()
                     if (one.get("link") or {}).get("ref") == ref), None)

    def _put_aside(self, move, key, *, keep=True):
        """T3: the record as `link-retired-<move>`, then owner `moved`, then the record and its stash go. `seen`: when
        the access token of the working sign-in elsewhere ends, as the deck says (T5 asks whether it was renewed since),
        or null. A sign-in that is itself dead is not kept, nor one that `keep` says not to keep. Answers whether one
        was kept."""
        provider, row, record = move["provider"], self.rows.account(key), self._record(key)
        dead = row["credential_state"] == "reauth_required" if provider == CODEX else (
            (record or {}).get("health") == "needs_signin")
        kept = keep and record is not None and not dead
        if kept:
            ends = ((self._in_deck(provider, move["identity"]) or {}).get("credential") or {}).get("expires_at")
            self._put_away(move["id"], provider, move["identity"], record,
                           seen=ends if _number(ends) else None)
        self.rows.update(key, owner="moved")
        for spare in (key, STASH[provider] + key, EPOCH + key):
            self.vault.remove(spare)
        return kept

    def _retired(self, move, receiver=None, *, status=None, claim=False, away=True):
        """T4: one transaction: the move `retired`, the link row nobody's (`retired`) at the move's epoch, or `receiver`'s
        on the Main Mac (§6.11), or `status`; the ledger's next number. Then the ledger item. A claim (§0A A10) gets its
        notice in the same transaction (`info.claimed` of that Mac, §3.1), and a line in the history: CLAIM where this
        Mac's own sign-in was put away for it (`away`), else CLAIM_UNLENT, as the notice then says (§0A A38 point 4)."""
        provider, identity = move["provider"], move["identity"]
        ref = protocol.account_ref(provider, identity)
        with self._step():
            self.store.set_move(move["id"], "retired")
            self.store.set_account(provider, identity, holder=receiver, status=status or (
                "lent" if receiver else "retired"), epoch=move["epoch"], **NEW_HOLDING)
            # The ledger item says it went at 1 at least (0 would mean that no link took it), and this Mac's notes carry
            # a floor as high: else the other Mac's next lend of the account would come at that epoch (P8-4).
            self.store.raise_epoch_floor(max(1, move["epoch"]))
            if claim:
                claimed = self.store.peer(receiver)["info"].get("claimed") or {}
                self.store.note_peer(receiver, claimed={**claimed, ref: None})
        diagnostics.log("link.retired", provider=provider, move=protocol.short_ref("mv", move["id"]))
        if claim:
            row = self.rows.find(provider, identity)
            diagnostics.log("link.claim", mac=protocol.short_ref("mac", receiver), provider=provider, away=away)
            self.engine.store.event("link", (CLAIM if away else CLAIM_UNLENT).format(
                mac=self._name(receiver), label=row["label"] if row else APPS[provider]))
        self._changed()

    def _unretire(self, move, reason=None, *, locks=None):
        """A retire cut short before T4 (§6.14, T3's crash column): the record comes back from `link-retired`, owner
        `v2`, then `link-retired` goes, `aborted`, and `resume` as B3 set it. With no row it stays put away; after a
        dead one, of which nothing was kept, the retire goes on to T4."""
        provider, identity, name = move["provider"], move["identity"], RETIRED + move["id"]
        kept, row = self._record(name), self.rows.find(provider, identity)
        if row is None:
            with self._step():
                self.store.set_move(move["id"], "aborted", reason=reason)
            return
        key = row["id"]
        with self._account(key), self._record_lock(provider, key):
            self._settle_clear(move, locks)
            if kept is None and not self.vault.path(key).exists():
                self._retired(move, None if move["receiver"] == move["giver"] else move["receiver"])
                return
            if kept is not None and not self.vault.path(key).exists():
                self.vault.put(key, kept["record"], generation=False)
            with self.store.transaction():
                self.store.update_account(key, owner="v2")
                self.store.set_move(move["id"], "aborted", reason=reason)
        self.vault.remove(name)
        diagnostics.log("link.aborted", kind="retire", move=protocol.short_ref("mv", move["id"]), reason=reason)
        self._changed()

    # ---- put away is not final while nobody has a working sign-in (§6.14, T7) ----
    def _put_aways(self):
        """Each account's `link-retired` records, the newest first: {(provider, identity): [(move id, record)]}."""
        found = {}
        for name in self._ids(RETIRED):
            one = self._record(RETIRED + name)
            if one is not None and one.get("provider") in APPS and one.get("identity"):
                found.setdefault((one["provider"], one["identity"]), []).append((name, one))
        for kept in found.values():
            kept.sort(key=lambda each: each[1].get("at") or 0, reverse=True)
        return found

    def _expire(self):
        """T5, on both Macs: a put-away sign-in goes after RETIRED_DAYS only if somebody has a working sign-in of the
        account at that moment, renewed since it was put away: its access token ends at another time than `seen` says,
        by more than a minute (§0A A14). A `seen` that is null is filled in by the first pass that can. Never by the
        clock alone (§0A A13), nor on the strength of a refused look, which counts as working for nobody (§0A A29
        point 1). While a sign-in of the account was put away for a claim, all of it waits until 7 days after the notice
        went (§6.11; on a Linked Mac while the deck's `link.claimed` names it, N64). After DECIDED_DAYS it goes in any
        case, by the wall clock, so only where its time lies after the link began, and at the second pass that finds
        it that old, 7 days after the first (`aged`): a clock that was far behind when it was put away, or that is far
        ahead for a while, deletes nothing (REVIEW-CODE-2 R2-5). Not one whose own move is open, nor one that a delivery
        of T6 waiting for its answer carries; a leftover `link-out` doesn't hold it back (§0A A28 point 4). Nor the one
        that Codex here still has: only this record says that it is nobody's (`_codex_behind`, §0A A53). A crash
        anywhere: the next pass does it."""
        put_aways = self._put_aways()
        if not put_aways:
            return
        now, began, in_codex = self.engine.clock(), self.store.meta("created"), self._live_fp(CODEX)
        carried = {(self._record(OUT + move["id"]) or {}).get("retired") for move in self.store.moves(open_only=True)
                   if (move["side"], move["kind"]) == ("giver", "deliver")}
        for (provider, identity), kept in put_aways.items():
            ends, claim = self._working_end(provider, identity), self._claimed_until(provider, identity)
            for name, one in kept:
                move = self.store.move(name)
                if name in carried or move is not None and move["closed"] is None or provider == CODEX and (
                        in_codex is not None and _fingerprint(CODEX, one["record"]) == in_codex):
                    continue
                at, seen, aged = (value if _number(value) else None for value in (
                    one.get("at"), one.get("seen"), one.get("aged")))
                age = now - at if at is not None else 0.0      # a record without its time is kept: U4 decides
                old = age >= protocol.DECIDED_DAYS * DAY and _number(began) and at >= began
                if old and aged is not None and now - aged >= protocol.RETIRED_DAYS * DAY:
                    self.vault.remove(RETIRED + name)
                    event = "link.put_away_gone"
                elif old and aged is None:
                    self.vault.put(RETIRED + name, {**one, "aged": now})
                    event = "link.put_away_old"
                elif seen is None and ends is not None:
                    self.vault.put(RETIRED + name, {**one, "seen": ends})
                    event = "link.put_away_seen"
                elif seen is not None and ends is not None and age >= protocol.RETIRED_DAYS * DAY and (
                        abs(ends - seen) > RENEWED_BY and now >= claim):
                    self.vault.remove(RETIRED + name)
                    event = "link.put_away_gone"
                else:
                    continue
                diagnostics.log(event, provider=provider, move=protocol.short_ref("mv", name), days=int(age // DAY))

    def _working_end(self, provider, identity):
        """When the access token of a working sign-in of this account ends, as this Mac can tell now, or None: its own
        usable row's; on the Main Mac that of the Linked Mac that has it, lent or its own, while it is there and its
        newest holdings say it works, by its newest reading; on a Linked Mac the current deck's healthy one on another
        Mac (T1). A refused look is none."""
        row = self.rows.find(provider, identity)
        if self._works(row) and not self._refused(row):
            ends = row["expires_at"]
        elif self.store.role() == "main":
            link = self.store.account(provider, identity) or {}
            holder = link.get("holder")
            said = self._held_there.get(holder, {}).get((provider, identity)) if holder not in (
                None, self.store.meta("mac")) else None
            if said is None or said["health"] != "ok" or link["status"] not in ("lent", "adopted") or (
                    self.service.there(holder) is not True):
                return None
            ends = ((self.service.reading(link["main_id"]) or {}).get("credential") or {}).get("expires_at")
        elif self._healthy_elsewhere(provider, identity):
            ends = ((self._in_deck(provider, identity) or {}).get("credential") or {}).get("expires_at")
        else:
            return None
        return ends if _number(ends) else None

    def _claimed_until(self, provider, identity):
        """Until when a claim holds back what was put away of this account (§6.11): 7 days after its notice went; for
        ever while it stands. On the Main Mac by each Mac's `info.claimed`, a removed one's too (a goodbye's claim,
        §0A A34 point 3), on a Linked Mac by the deck's `link.claimed` (N64). Long ago when there is none."""
        ref = protocol.account_ref(provider, identity)
        if self.store.role() == "main":
            gone = [(peer["info"].get("claimed") or {})[ref] for peer in self.store.peers(removed=True)
                    if ref in (peer["info"].get("claimed") or {})]
        else:
            claimed = ((self._in_deck(provider, identity) or {}).get("link") or {}).get("claimed")
            gone = [claimed.get("gone")] if isinstance(claimed, dict) else []
        if any(not _number(when) for when in gone):
            return float("inf")
        return max(gone, default=float("-inf")) + protocol.RETIRED_DAYS * DAY

    def _offer_back(self):
        """T6, on a Linked Mac whose merge plan is confirmed: an account that it has no working sign-in of, which the
        current deck lists and says nobody has, gets the newest of its put-away sign-ins that the deck's `link` sends:
        on `dead` any, on `conflict` one without the mark of a copied Mac, on `signin` (merely nobody's) a Claude Code
        one without it, on `kept` none. It goes as a delivery (§6.5) whose `link-out` names it (`retired`; N63, N65), and
        stays put away until the answer (`_goes_with`). Not while a move of the account is open or a leftover `link-out`
        holds it, nor on a refused look, which is nobody's word on the sign-in (§0A A29 point 1). A Codex one of another
        account is never sent (§0A A28 point 6): the Main Mac would decline it each time. Nor one that a new sign-in
        replaced (§0A A56), nor one with the mark while this Mac has the account, where it would stay as it lay
        (`_keep_delivery`) and be offered again at each pass. After a try that came to nothing it waits 10 minutes,
        doubling to 60 (§6.2). A Claude Code one also waits while nothing of Claude Code starts by itself here
        (`silent`, §6.1)."""
        merge = self.store.meta("merge")
        current = getattr(self.service, "deck_is_current", None)
        if self.store.role() != "linked" or isinstance(merge, dict) and merge.get("state") in ("waiting", "ready") or (
                current is None or not current()):
            return
        for (provider, identity), kept in self._put_aways().items():
            row = self.rows.find(provider, identity)
            if self.silent(provider) or self._works(row) or self._left_out(provider, identity) or any(
                    (move["provider"], move["identity"]) == (provider, identity)
                    for move in self.store.moves(open_only=True)):
                continue
            link = (self._in_deck(provider, identity) or {}).get("link") or {}
            dead, status = bool(link.get("dead")), link.get("status")
            if link.get("refused") or not dead and status not in ("conflict", "signin"):
                continue
            held = self._holds(row)
            for name, one in kept:
                if one.get("replaced") or one.get("copied") and (not dead or held) or provider == CODEX and (
                        status == "signin" and not dead or codex.identity_key(one.get("record")) != identity):
                    continue
                self._send_back(name, one)
                break

    def _send_back(self, name, one):
        """T6's delivery of `link-retired-<name>`: D1 and D2 as for a new sign-in, its `link-out` naming that record. One
        with the mark goes `rebuilt` (§0A A16). A Claude Code one that a session here may remember is renewed first
        (`_fresh`)."""
        provider, identity, record = one["provider"], one["identity"], one["record"]
        pause = min(protocol.RETURN_RETRY * 2 ** max(one.get("tries", 0) - 1, 0), protocol.RETURN_RETRY_MAX)
        if one.get("tried") is not None and self.engine.clock() < one["tried"] + pause or self._rest(
                provider, identity, _fingerprint(provider, record)):
            return                              # whatever the clock says, as `_rest`
        if provider == CLAUDE and self.cli.touched(record):
            record = self._fresh(name, one)
            if record is None:
                return
        link, move_id = self.store.account(provider, identity), os.urandom(16).hex()
        self.store.add_move(move_id, kind="deliver", provider=provider, identity=identity, giver=self.store.meta("mac"),
                            receiver=self.store.meta("main"), epoch=self.store.next_epoch(), side="giver",
                            state="freezing", main_id=link and link["main_id"], fingerprint=_fingerprint(provider, record))
        move = self.store.move(move_id)
        self._seal_delivery(move, record, rebuilt=bool(one.get("copied")), retired=name)
        diagnostics.log("link.offered_back", provider=provider, move=protocol.short_ref("mv", move_id))
        with self._deliver_lock(provider):
            self._decide_delivery(self.store.move(move_id))
        self._changed()

    def _fresh(self, name, one):
        """§6.1 rule 1 for a put-away Claude Code sign-in that a session here may remember (`touched`): it is renewed
        with `prove` before it leaves, which uses up what a session has; it is no account's record, so `renew_now`
        can't. That it asks is on record first (`proof`). Refused, the sign-in is dead and goes. The new login takes its
        place in `link-retired` before D1. Any other answer leaves it there, and T6 tries again later. Answers the
        record to send, or None."""
        key = RETIRED + name
        if one.get("proof") != "sent":
            one = {**one, "proof": "sent"}
            self.vault.put(key, one)
        try:
            record = self.cli.prove(one["record"])
        except DeckError as exc:
            if exc.outcome == "no_answer":
                self._no_answer()
            if exc.outcome == "refused":
                self.vault.remove(key)
                diagnostics.log("link.put_away_dead", provider=CLAUDE, move=protocol.short_ref("mv", name))
            else:
                self.vault.put(key, {**one, "tries": one.get("tries", 0) + 1, "tried": self.engine.clock()})
            return None
        self.vault.put(key, {**one, "record": record, "proof": None, "tries": 0, "tried": None})
        return record

    def _bring_back(self):
        """T7, on the Main Mac: an account whose link row says `signin`, or that is `dead` (§5.1) on the Mac that has it
        or here, gets the newest of its put-away sign-ins back, one without the mark of a copied Mac (§0A A24 point 5).
        Codex only on `dead`, and only one that names the account itself (§0A A28 point 6): nothing renews a Codex
        sign-in on its way, so the Mac that has the account may go on using the very same one. Not after `conflict`,
        where nobody knows which copy is the newer one, nor on a `refused` look, which is not the provider's word on the
        sign-in (§0A A29 point 1), nor while a move of the account is open or a leftover `link-out` holds it (§0A A26
        point 1). A put-away one that the account's usable row has already goes: a crash cut the last step short."""
        for (provider, identity), kept in self._put_aways().items():
            row, link = self.rows.find(provider, identity), self.store.account(provider, identity)
            if row is None or link is None:
                continue                        # removed here: what it had put away went with it (§5.3)
            if not is_frozen(row):
                fp = _fingerprint(provider, self._record(row["id"]))
                for name, one in [each for each in kept if fp is not None and _fingerprint(
                        provider, each[1].get("record")) == fp]:
                    self.vault.remove(RETIRED + name)
                    kept.remove((name, one))
            if not kept or link["status"] == "conflict" or self.store.open_move(provider, identity) is not None or (
                    self._left_out(provider, identity)):
                continue
            if not self.service.dead(protocol.account_ref(provider, identity)) and (
                    provider == CODEX or link["status"] != "signin" or not is_frozen(row)):
                continue
            for name, one in kept:
                if not one.get("copied") and (provider == CLAUDE or codex.identity_key(one.get("record")) == identity):
                    self._bring(name, one, row["id"])
                    break

    def _bring(self, name, one, key, status="held"):
        """Into a frozen row as M2 puts one back (§6.9): the record first, with its epoch, then one transaction (owner
        "v2", `status` here at next_epoch(): `held`, at Unlink `adopted`) and the ledger item. Into a usable one, whose
        sign-in is dead, as Sign In Again saves it, so that the repair of a live login applies and the dead one goes,
        whichever ends later (§6.5). Its `link-retired` goes last: after a crash the next pass finds it in the row.
        True when it is back; False when the vault kept the one it had, so it stays put away; None when the row has
        changed meanwhile, as a working sign-in is never replaced. On a Linked Mac the link row keeps its `main_id`."""
        provider, identity, me = one["provider"], one["identity"], self.store.meta("mac")
        record, epoch = one["record"], self.store.next_epoch()
        ids = {"main_id": key} if self.store.role() == "main" else {}
        with self._account(key):
            row = self.rows.account(key)
            if row is None or not is_frozen(row) and not self.service.dead(protocol.account_ref(provider, identity)):
                return None
            if is_frozen(row):
                with self._record_lock(provider, key):
                    fields, digest, saved = self._fill(key, provider, record, epoch=epoch)
                    with self._step():
                        self.store.update_account(key, owner="v2", **fields)
                        self.store.set_account(provider, identity, holder=me, status=status, epoch=epoch, **ids,
                                               **NEW_HOLDING)
                    if digest is not None:
                        self.rows.record_generation(key, digest, source="link", health=saved["health"])
            else:
                self._sign_in_here(provider, record, epoch=epoch, back=True)
                if _fingerprint(provider, self._record(key)) != _fingerprint(provider, record):
                    return False
                with self._step():
                    self.store.set_account(provider, identity, holder=me, status=status, epoch=epoch, **ids,
                                           **NEW_HOLDING)
        self.vault.remove(RETIRED + name)
        diagnostics.log("link.brought_back", provider=provider, move=protocol.short_ref("mv", name))
        self._changed()
        return True

    def turned_up(self, provider: str, record: dict, *, signed_in: bool = False, now: bool = False):
        """A login that turns up on a copied Mac after F3 and F4 (§6.11, §0A A12 point 1), judged by its fingerprint
        (copied.turned_up): one that came along goes out again, any other of a frozen row's account is this Mac's own.
        Whose a Claude Code login is may have to be asked, which a look of the mirror doesn't do while it holds Claude
        Code's mutex: then it is queued, as `adopt` is, and this answers None. Else, and with `now` (a save that has to
        know, and asks under the mutex as a switch does), what copied.turned_up answers: True when it was the copy's
        business and is done."""
        from . import copied
        owned = getattr(self.cli.mutex, "_is_owned", None)
        if provider == CLAUDE and not now and (owned is None or owned()):
            self.queue.add(lambda _tell: copied.turned_up(self, provider, record, signed_in=signed_in), wait=True)
            return None
        return copied.turned_up(self, provider, record, signed_in=signed_in)

    def adopt(self, provider: str, record: dict) -> None:
        """A login made by hand for an account whose row is frozen here (§7.4), with a fingerprint this Mac never gave
        away: `mirror()` found it in Claude Code (LinkService.frozen_live). Its caller holds `cli.mutex`, and whose login
        it is has to be asked, so it is queued (`_adopt_live`); until then it stays in Claude Code, unsaved, as in 2.3."""
        if _fingerprint(provider, record) is None or not _account_of(provider, record):
            return
        queued = provider in self._by_hand
        self._by_hand[provider] = record
        if not queued:
            self.queue.add(lambda _tell: self._adopt_live(provider), wait=True)

    def _adopt_live(self, provider):
        """§7.4. On a Linked Mac the record first, while the row is still frozen, with its epoch; then one transaction:
        owner "v2", the link row `adopted`, held here, at next_epoch(); then the ledger item. The merge's two rules
        decide what becomes of it, and its alert `by_hand` says so (link/merge.py). On the Main Mac, for an account
        that nobody holds (`signin`, `kept`, `conflict`) it counts as Sign In Again: the same, but `held`. For one that
        another Mac uses it stays in Claude Code, unsaved, and the Main Mac asks for the account back (`recall`); once it
        is back, `mirror()` saves the newer login as today. While a move of the account is open nothing happens: nobody
        knows yet whether the old sign-in comes back, and the next look finds the login again once it has closed (§6.1,
        §0A A10)."""
        record = self._by_hand.pop(provider, None)
        engine, me, main = self.engine, self.store.meta("mac"), self.store.role() == "main"
        if record is None or self.store.role() == "standalone" or not engine.owns_login or engine.recovery or getattr(
                self.service, "copied", False):
            return
        fp, identity = _fingerprint(provider, record), _account_of(provider, record)
        row, link = self.rows.find(provider, identity), self.store.account(provider, identity)
        if row is None or not is_frozen(row) or link is None or self._gave_away(provider, fp) or (
                self.store.open_move(provider, identity) is not None):
            return                              # a row frozen by 2.3, without a link row, is not the link's
        if main and link["status"] not in NOBODYS:
            if link["holder"] not in (None, me) and link["recall"] is None:
                self.store.set_account(provider, identity, recall=engine.clock())
                engine.notice(TYPED_HERE.format(label=row["label"], mac=self._name(link["holder"])), "warning")
                diagnostics.log("link.typed_recall", provider=provider, acct=diagnostics.account_ref(row["id"]))
                self._changed()
            return
        if provider == CLAUDE:
            if self.cli.owner(record["credentials"]) != identity:
                return                          # whose it is, Claude doesn't say yet, or it is another account's
            record = {**{k: v for k, v in record.items() if k not in ("touched", "signed_in")}, "verified": fp}
        key, epoch = row["id"], self.store.next_epoch()
        with self._account(key), self._record_lock(provider, key):
            if not is_frozen(self.rows.account(key)) or self.store.open_move(provider, identity) is not None or (
                    self._live_fp(provider) != fp):
                return                          # changed meanwhile: the next look decides anew
            fields, digest, saved = self._fill(key, provider, record, epoch=epoch)
            with self._step():
                self.store.update_account(key, owner="v2", **fields)
                self.store.set_account(provider, identity, holder=me, status="held" if main else "adopted",
                                       epoch=epoch, **NEW_HOLDING, **({"main_id": key} if main else {}))
            if digest is not None:
                self.rows.record_generation(key, digest, source="mirror", health=saved["health"])
            if provider == CLAUDE:
                self.cli._note_live(key, fp)
        diagnostics.log("link.adopted", provider=provider, acct=diagnostics.account_ref(key), role=self.store.role())
        self._changed()

    # ---- a login typed by hand that the app leaves (§6.14) ----
    def leaves_typed(self, provider, row):
        """A switch away from the live login of `row`'s account puts it away (§6.14, §0A A11): it can't be saved as the
        account's, because the row is frozen here (on the Main Mac another Mac holds the account) or a move of the
        account is open. Only while linked: a standalone Mac refuses that switch as 2.3 does, and so does a copied Mac,
        whose moves never write in the link it came with (§6.11)."""
        return row is not None and self.store.role() != "standalone" and (
            is_frozen(row) or self.store.open_move(provider, row["identity"]) is not None) and (
            not self.service.keyring.copied(self.store))

    def put_typed_away(self, provider, record):
        """The switch's step before it writes anything (§6.14): a retire in `freezing` with the login's fingerprint and
        from the start the reason TYPED, by which it may stand beside an open move of the account; then
        `link-retired-<move>` from the live login, `touched` for Claude Code. No row and no epoch changes: the account
        is where it was. Returns the move's id, for `typed_left` once the switch is over."""
        fp, identity = _fingerprint(provider, record), _account_of(provider, record)
        link, me, move_id = self.store.account(provider, identity), self.store.meta("mac"), os.urandom(16).hex()
        self.store.add_move(move_id, kind="retire", provider=provider, identity=identity, giver=me, receiver=me,
                            epoch=link["epoch"] if link else 0, side="giver", state="freezing", reason=TYPED,
                            main_id=link and link["main_id"], fingerprint=fp)
        self._put_away(move_id, provider, identity, {**record, "touched": True} if provider == CLAUDE else record)
        diagnostics.log("link.typed_put_away", provider=provider, move=protocol.short_ref("mv", move_id))
        return move_id

    def typed_left(self, move_id):
        """Decides such a put-away by what the app holds now. The login is still there (the switch came to nothing, or
        was put back): the record goes, then `aborted`. It is gone: `retired`, and the record is its only copy, which T6
        and T7 offer back once nobody has a working sign-in of the account. The caller makes sure that no switch of the
        app runs and that none waits for Recover."""
        move = self.store.move(move_id)
        if move is None or move["closed"] is not None:
            return
        if self._live_fp(move["provider"]) == move["fingerprint"]:
            self.vault.remove(RETIRED + move_id)
            self.store.set_move(move_id, "aborted")
        else:
            self.store.set_move(move_id, "retired")
        diagnostics.log("link.typed_left", provider=move["provider"], move=protocol.short_ref("mv", move_id),
                        state=self.store.move(move_id)["state"])
        self._changed()

    def _typed_leftover(self, move):
        """A put-away of a login typed by hand whose switch was cut short: decided once no switch runs and Recover has
        nothing left of it."""
        engine = self.engine
        if engine.runner.busy or engine.recovery or self.unsettled(move["provider"]):
            return
        with self.cli.mutex if move["provider"] == CLAUDE else nullcontext():
            self.typed_left(move["id"])

    def _codex_by_hand(self):
        """§7.4: a Codex login made by hand (`codex login`). On a Linked Mac the tick saves one of an account that has no
        row here, as Claude Code's mirror() saves its own (2.3 only shows it as unsaved), and `_adopt_rows` takes it in.
        One of an account whose row is frozen here goes to `adopt`, on either Mac, as mirror() hands over one of Claude
        Code's. Not one this Mac gave away, used up or put away (§6.1 rule 3), and not while a switch runs."""
        engine = self.engine
        if not engine.owns_login or engine.recovery or engine.runner.busy or self.unsettled(CODEX):
            return
        try:
            auth = engine.providers[CODEX].current()
        except DeckError:
            return                              # none, or one that can't be read: 2.3's own reading says so
        fp, identity = codex.fingerprint(auth), codex.identity_key(auth)
        if fp is None or not identity or self._gave_away(CODEX, fp):
            return
        row = self.rows.find(CODEX, identity)
        if row is None and self.store.role() == "linked":
            engine.accounts.capture("codex")
            diagnostics.log("link.codex_saved", acct=diagnostics.account_ref(self.rows.find(CODEX, identity)["id"]))
        elif row is not None and is_frozen(row):
            self.adopt(CODEX, auth)

    def _adopt_rows(self):
        """§7.4 "Later", on a Linked Mac: each usable row of Claude Code or Codex without a link row becomes `adopted`,
        held here, at next_epoch(), which goes beside its sign-in first (§6.1); `ledger` + 1 and the ledger item right
        after, because the item has to name it (§3.4). So none is missed: one made by hand, one whose step was cut short,
        one that `_readopt` brought back, one added under 2.3 (§0A A15). Then the merge's two rules decide. While the
        merge plan waits for the owner such a one joins the plan instead (link/merge.py), and one whose account has a
        move open waits for its end.

        Not one that the ledger item names `held` here by a move of another Mac while the folder doesn't know that take
        (`taken_here`): for it the pass writes what step 4 of §6.11 writes, also while the plan waits (§0A A43)."""
        merge, me = self.store.meta("merge"), self.store.meta("mac")
        waits, taken = isinstance(merge, dict) and merge.get("state") in ("waiting", "ready"), self.taken_here()
        for row in self.rows.accounts():
            provider, identity = row["provider"], row["identity"]
            if provider not in protocol.LINK_PROVIDERS or is_frozen(row) or self.store.open_move(
                    provider, identity) is not None:
                continue
            if (provider, identity) in taken:
                self._from_item(provider, identity, taken[provider, identity], row=row)
                continue
            if waits or self.store.account(provider, identity) is not None:
                continue
            epoch = self.store.next_epoch()
            with self._account(row["id"]):
                if is_frozen(self.rows.account(row["id"])) or self.store.account(provider, identity) is not None:
                    continue
                self.set_epoch(row, epoch)
                with self._step():
                    self.store.set_account(provider, identity, holder=me, status="adopted", epoch=epoch,
                                           **NEW_HOLDING)
            diagnostics.log("link.adopted", provider=provider, acct=diagnostics.account_ref(row["id"]), role="linked")
            self._changed()

    def taken_here(self) -> dict:
        """{(provider, identity): the ledger item's `held` mark} of each usable row here whose account the item names
        `held` here by a move of another Mac, while the folder doesn't know that take: no link row, or one at a lower
        epoch. A folder put back from before the take (§0A A43): such a row is not this Mac's own, and neither the pass
        (`_adopt_rows`) nor the merge plan (`merge._plan`) makes it `adopted` (points 1 and 4); the pass writes what the
        item says (`_from_item`)."""
        ledger = self.service.keyring.load_ledger()
        if ledger is None:
            return {}
        me, links = self.store.meta("mac"), {(one["provider"], one["identity"]): one for one in self.store.accounts()}
        found = {}
        for row in self.rows.accounts():
            who = row["provider"], row["identity"]
            if who[0] not in protocol.LINK_PROVIDERS or is_frozen(row):
                continue
            mark = ledger.held.get(protocol.account_ref(*who))
            if mark is not None and mark.move is not None and mark.origin not in (None, me) and (
                    who not in links or links[who]["epoch"] < mark.epoch):
                found[who] = mark
        return found

    def _from_item(self, provider, identity, mark, *, row=None, offer=None):
        """What step 4 of §6.11 writes for an account whose record was in the folder (`Restore._link_rows`, `_took`),
        for one that the ledger item names `held` here by move `mark.move` of another Mac while the folder doesn't know
        that take (§0A A43): the move, closed `took`, where it is missing; for a usable row with its record, whose link
        row is missing or lower, the epoch beside its sign-in first, then the link row as the mark has it (this Mac,
        the mark's status and epoch). The mark stays as it is. `offer`: the giver's offer of that move, which says what
        the move was (point 2); else it was a lend (point 1 is a Linked Mac's). Nothing while another move of the
        account is open: it ends first."""
        me, main = self.store.meta("mac"), self.store.role() == "main"
        key = row["id"] if row is not None else None
        with self._account(key) if key else nullcontext():
            if self.store.open_move(provider, identity) is not None:
                return
            link = self.store.account(provider, identity)
            if key is not None:
                row = self.rows.account(key)
                if row is None or is_frozen(row) or not self.vault.path(key).exists() or (
                        link is not None and link["epoch"] >= mark.epoch):
                    key = None                  # the move alone: no usable row, or the folder knows the take
            missing, said = self.store.move(mark.move) is None, offer or {}
            if not missing and key is None:
                return
            if key is not None:
                self.set_epoch(row, mark.epoch)
            with self._step():
                if missing:
                    self.store.add_move(mark.move, kind=said.get("kind", "lend"), provider=provider, identity=identity,
                                        giver=mark.origin, receiver=me, epoch=mark.epoch, side="receiver",
                                        state="taking", main_id=said.get("main_id") or (link or {}).get("main_id"),
                                        fingerprint=said.get("fingerprint"), otk=said.get("otk"),
                                        swap_for=said.get("swap_for"))
                    self.store.set_move(mark.move, "took")
                if key is not None:
                    self.store.set_account(provider, identity, holder=me, epoch=mark.epoch,
                                           status=mark.status if mark.status in protocol.ACCOUNT_STATUSES else "held",
                                           main_id=(link or {}).get("main_id") or said.get("main_id") or (
                                               key if main else None), **NEW_HOLDING)
        diagnostics.log("link.took_from_item", provider=provider, move=protocol.short_ref("mv", mark.move),
                        acct=key and diagnostics.account_ref(key), offer=offer is not None)
        self._changed()

    def _gone(self, fp):
        """`AccountService.gone`: a Codex login that this Mac gave away, used up or put away is nobody's here, and it is
        never saved again (§6.1), also not by a switch away from it (§0A A39 point 4). A put-away one counts while this
        Mac is linked: on a Mac without a link, what stays put away is left alone (§0A A40 point 3)."""
        if self.store.ghost_of(CODEX, fp) is not None:
            return True
        return self.store.role() != "standalone" and any(
            _fingerprint(CODEX, one["record"]) == fp for (provider, _identity), kept in self._put_aways().items()
            if provider == CODEX for _name, one in kept)

    def _back_to_row(self, fp, row):
        """`AccountService.came_back`, asked by `left` for a Codex login that `_gone` names, where its account's usable
        row has no record (§0A A43 point 6): it has come back, and it is this Mac's again, where all of this holds. The
        link row names this Mac the holder, at an epoch above that of every give and put-away of that login in a state
        that `ghost_of` counts. No give used it up (`spent`). No `link-retired` record has it. A folder put back from
        before the take that brought it back has lost the record, while Codex here works with that login: it came back
        unchanged, as a Codex login mostly does, by a return to the Main Mac or a second lend to a Linked Mac. Without
        this, the repair after a restore would leave the account asking, and a claim, a Put Away or a switch would take
        the only copy out of Codex without saving it. Never on a Mac without a link, or a copy whose owner hasn't
        decided: there another Mac may have the account."""
        identity, me = row["identity"], self.store.meta("mac")
        link = self.store.account(CODEX, identity)
        if row["provider"] != CODEX or self.store.role() == "standalone" or self.service.keyring.copied(
                self.store) or link is None or link["holder"] != me:
            return False
        if any(_fingerprint(CODEX, one["record"]) == fp for kept in self._put_aways().values() for _name, one in kept):
            return False
        return not any(move["side"] == "giver" and move["provider"] == CODEX and (fp in move["spent"] or (
            move["fingerprint"] == fp and move["state"] in ("sent", "took", "forgotten", "retired") and (
                move["identity"] != identity or move["epoch"] >= link["epoch"]))) for move in self.store.moves())

    def _gave_away(self, provider, fp):
        """This Mac gave the login away, used it up or put it away: a ghost, not a sign-in made by hand (§6.1 rule 3)."""
        if provider == CLAUDE:
            return self.cli.ghost(fp)
        return self.store.ghost_of(provider, fp) is not None or self.engine.accounts.gone(fp)

    def _live_fp(self, provider):
        """The fingerprint of the login the app holds here now, or None."""
        if provider == CLAUDE:
            return self.cli.live_fingerprint()
        try:
            return codex.fingerprint(self.engine.providers[CODEX].current())
        except DeckError:
            return None

    # ---- the owner's decisions on a move or a Mac ----
    def forget_plan(self, move_id: str) -> dict:
        """The plan of Forget This Move: {"move", "account", "label", "mac", "since"} (§8.3); its id, its 300 seconds and
        its one use are the service's. `account`: the row's id, or None when the row is gone; `mac`: the receiver."""
        move = self._forgettable(move_id)
        provider, identity = move["provider"], move["identity"]
        row = self.rows.find(provider, identity)
        return {"move": protocol.short_ref("mv", move["id"]), "account": row and row["id"],
                "label": self._label_of(provider, identity, self._record(OUT + move["id"])),
                "mac": self._name(move["receiver"]), "since": move["updated"] or move["created"]}

    def forget(self, move_id: str) -> None:
        """Forget This Move (§6.9), on the move thread: the giver gives up on an answer that hasn't come for a day."""
        self._forgettable(move_id)
        if self.queue.ask(lambda tell: tell(self._forget(self._forgettable(move_id)) or True), None) is None:
            raise DeckError(self._say(BUSY), "busy")

    def _forgettable(self, move_id):
        """The move, when this Mac sent it to another one and nobody has confirmed it for FORGET_AFTER."""
        move = self.store.move(move_id)
        if move is None or move["closed"] is not None:
            raise DeckError("That move is over.", "not_found")
        if (move["side"], move["state"]) != ("giver", "sent") or move["kind"] not in protocol.MOVE_KINDS or (
                move["receiver"] == move["giver"] or self.engine.clock() - (
                move["updated"] or move["created"]) < protocol.FORGET_AFTER):
            raise DeckError(FORGET_NOT_YET, "invalid")
        return move

    def _forget(self, move):
        """One transaction: the move `forgotten`, and the account nobody's at the move's epoch (`signin`) while its row
        is still frozen by that move. A row usable again or at a higher epoch keeps what it has, and only the move
        closes (§0A A11); a delivery never froze one. Then the ledger item, which keeps the account in `out` for nobody
        (§0A A8), and `_drop_sent`: the `link-out` goes without being put away, as the other Mac may have the sign-in,
        and a Codex delivery takes the put-away sign-in it was made of along (§0A A16). Unlink Anyway's too (U3)."""
        provider, identity, name = move["provider"], move["identity"], move["id"]
        row = self.rows.find(provider, identity)
        with self._account(row["id"]) if row else nullcontext():
            move = self.store.move(name)
            if (move["side"], move["state"]) != ("giver", "sent"):
                return                          # its answer came first
            row, link = self.rows.find(provider, identity), self.store.account(provider, identity)
            ours = move["kind"] != "deliver" and (row is None or is_frozen(row)) and (
                link is None or link["epoch"] <= move["epoch"])
            with self._step():
                if ours:
                    self.store.set_account(provider, identity, holder=None, status="signin", epoch=move["epoch"],
                                           **NEW_HOLDING)
                self.store.set_move(name, "forgotten")
        diagnostics.log("link.forgotten", kind=move["kind"], move=protocol.short_ref("mv", name), only_the_move=not ours)
        self._drop_sent(self.store.move(name))
        self._changed()

    # ---- the Main Mac, when a Linked Mac has left (§6.8) ----
    def left(self, mac: str, holdings: list, answers: list) -> None:
        """The last ctl of Linked Mac `mac`, which left by Unlink (§6.8). The service has kept its `holdings` and `answers`
        as `info.goodbye` of that Mac, in the transaction that accepted it, and they are read from there: the steps run
        on the move thread, so never in the middle of a lend, and each pass runs them again while that key is there,
        also after a crash (`_goodbyes`). From a Mac removed before, the note only says that it knows: M4 (§6.9)."""
        self.queue.add(lambda _tell: self._goodbye(mac))

    def _goodbyes(self):
        """The Main Mac's pass: each goodbye that isn't through (§6.8), and M4 for each removed Mac whose relay member is
        still there, once it has said that it left or after REMOVED_KEEP (§6.9)."""
        now = self.engine.clock()
        for peer in self.store.peers(removed=True):
            info = peer["info"]
            if peer["removed"] is None and isinstance(info.get("goodbye"), dict):
                self._try(self._goodbye, peer["mac"])
                continue
            if peer["removed"] is not None and "had" in info:      # removed by the owner: M2's end, after a crash too
                self._try(self._claims_back, peer["mac"])
            if peer["removed"] is not None and "gone" not in info and (
                    "unlinked" in info or now - peer["removed"] >= protocol.REMOVED_KEEP):
                self._try(self._drop_member, peer["mac"])

    def _goodbye(self, mac):
        """The Main Mac's five steps after a Linked Mac's last word (§6.8), from `info.goodbye`: its answers; each take
        from it that is still open, as M1 (§6.9); each lend to it that is still `sent`, which is `took` when the note
        names its account `kept` at exactly that lend's epoch, as R5 writes it, and else counts as `declined`,
        `not_linked`, so its sign-in comes back here (§0A A10); then what it holds (`_kept_there`); last, the peer is
        removed, `info.goodbye` goes, each claim of an account it doesn't keep ends (§0A A36), and its relay member
        goes with it (§0A A11). A step that can't be done now leaves the rest for the next pass. Marked removed first, a
        crash would leave a lend `sent` to a Mac that is gone."""
        peer = self.store.peer(mac)
        if peer is None or "gone" in peer["info"] or self.store.role() != "main":
            return
        if peer["removed"] is not None:         # removed before: it knows now, and its relay member can go (M4)
            if "unlinked" not in peer["info"]:
                self.store.note_peer(mac, unlinked=self.engine.clock())
            self._drop_member(mac)
            return
        said = peer["info"].get("goodbye")
        if not isinstance(said, dict):
            return
        kept = self._last_moves(mac, said)
        if self.store.moves(open_only=True, peer=mac):
            return                              # the next pass goes on
        kept = self._believed(mac, kept)
        self._kept_there(mac, kept)
        with self.store.transaction():
            self.store.remove_peer(mac)
            self.store.note_peer(mac, goodbye=None, unlinked=self.engine.clock(), **self._claims_end(
                mac, keep={protocol.account_ref(*who) for who in kept}))
        self._forget_peer(mac)
        diagnostics.log("link.goodbye", mac=protocol.short_ref("mac", mac), kept=len(kept))
        self._changed()
        self._drop_member(mac)

    def _last_moves(self, mac, said):
        """Steps 1 to 3 of the goodbye `said` of Mac `mac` (§6.8): its answers; each take from it that is still open, as
        M1; each lend to it that is still `sent`, `took` when the note names its account `kept` at exactly that lend's
        epoch, as R5 writes it, and else `declined`, `not_linked`. Remove This Mac and X1 run them first too (§0A A40
        point 7). A step that can't be done now leaves its move open. Answers the note's `kept`, by account."""
        holdings, answers = said.get("holdings") or [], said.get("answers") or []
        self._heard[mac] = {answer["id"]: answer for answer in answers}
        self._hear(mac)
        kept = {(one["provider"], one["identity"]): one for one in holdings if one.get("status") == "kept"}
        for move in self.store.moves(open_only=True, peer=mac):
            if (move["side"], move["state"], move["giver"]) == ("receiver", "taking", mac):
                if self.vault.path(IN + move["id"]).exists():
                    self._try(self._take, move)
                else:
                    self._try(self._decline, move, "not_linked")
            elif (move["side"], move["state"], move["receiver"]) == ("giver", "sent", mac):
                one = kept.get((move["provider"], move["identity"]))
                took = move["kind"] == "lend" and one is not None and one["epoch"] == move["epoch"]
                self._try(self._close, move, "took" if took else "declined", None if took else "not_linked")
        return kept

    def _claims_end(self, mac, keep=()):
        """`info.claimed` of Mac `mac` with the time written into each claim that still stands, but those of the refs in
        `keep`, as `note_peer`'s argument; none when nothing ends. A claim without its time on a removed Mac is one its
        goodbye left standing, and nothing else (§0A A36): Remove This Mac ends them all, a goodbye those of accounts its
        last word doesn't name `kept`, as a ctl that no longer lists them would."""
        claimed, now = self.store.peer(mac)["info"].get("claimed") or {}, self.engine.clock()
        ended = {ref: now for ref, gone in claimed.items() if gone is None and ref not in keep}
        return {"claimed": {**claimed, **ended}} if ended else {}

    def _believed(self, mac, kept):
        """§0A A41 point 1 (C3): of a goodbye's `kept`, those that no give on record explains (`_given`) are believed only
        where such a one is the only one of its app in the note, counting only accounts this Mac has a row of: a Linked
        Mac borrows one of each app at a time. Two or more of one app: none of that app's is, each is passed over, with a
        line in the log and one in the history for them all, and as the note no longer names them `kept`, an account
        that Mac held only by a claim becomes nobody's (`_kept_there`) and the claim ends (`_claims_end`), as M2 ends
        it. Answers `kept` without them."""
        loose = {}
        for who, one in kept.items():
            row = self.rows.find(*who)
            if row is not None and not self._given(mac, *who, one["epoch"]):
                loose.setdefault(who[0], []).append((who, one, row))
        dropped = set()
        for provider, found in loose.items():
            if len(found) < 2:
                continue
            for who, one, _row in found:
                dropped.add(who)
                self._passed_over(mac, *who, one["epoch"])
            labels = [row["label"] for _who, _one, row in found]
            text = NOT_BELIEVED.format(mac=self._name(mac), app=APPS[provider], labels=" and ".join(
                filter(None, (", ".join(labels[:-1]), labels[-1]))))
            try:
                self.service._line(mac, text)
            except Exception as exc:            # noqa: BLE001 - a history line never stops the goodbye
                diagnostics.log("link.history_failed", error=type(exc).__name__)
        return {who: one for who, one in kept.items() if who not in dropped}

    def _given(self, mac, provider, identity, epoch):
        """A give on record explains that Mac `mac` holds the account at `epoch`, for `_believed` only (§0A A41 point 1):
        a lend to it at exactly that epoch, or the ledger's out mark where it names a move. Never a mark without a move,
        `info.named` or a link row a claim wrote: a claim this Mac believed leaves all three, so `_explained`'s test
        would let a goodbye after fresh claims through. Nor that Mac's own `adopted` row, which only its word wrote: an
        honest goodbye never names its own sign-ins `kept` (`holdings`), so it only explained one that lies
        (REVIEW-RECHECK-END N2)."""
        if self._lent_to(mac, provider, identity, epoch):
            return True
        ledger = self.service.keyring.load_ledger()
        mark = ledger and ledger.out.get(protocol.account_ref(provider, identity))
        return bool(mark) and (mark.to, mark.epoch) == (mac, epoch) and mark.move is not None

    def _kept_there(self, mac, kept):
        """Step 4 of the goodbye (§6.8): each account that Mac names `kept` is `kept` there ("Kept by MacBook Pro after it
        was unlinked"), at the note's epoch, where this Mac's books explain it (`_explained`, §0A A34 point 3); each
        other one it held is nobody's (`signin`), and a row that only showed one of its own goes (`_unshown`). One that
        no give explains is a holding like any other: at the account's epoch or a lower one it is passed over; above it,
        it is a claim (told, what is put away is kept, `info.claimed`, which the removed peer keeps), which changes
        nothing where another Mac holds the account (§0A A38 point 2). Explained, where this Mac has a usable sign-in of it itself, it was put back whole and
        has forgotten the lend, and the epoch counts as for any holding (§6.11, §0A A14): not above its row's, nothing
        changes; above it, a Codex one of its own is put away first (T3, T4), as it can be the very same one, and a
        Claude Code one stays with its row, as a real lend has used it up (Seal, `prove`). An account with an open move
        is left alone, as is one that another Mac holds at the note's epoch or a higher one. `kept` is what `_believed`
        left of the note's (§0A A41 point 1)."""
        me = self.store.meta("mac")
        for link in self.store.accounts():
            who = link["provider"], link["identity"]
            if link["holder"] != mac or who in kept or self.store.open_move(*who) is not None:
                continue
            if link["status"] == "adopted":
                self._unshown(mac, link)
            elif link["status"] == "lent":
                with self._step():
                    self.store.set_account(*who, holder=None, status="signin")
                diagnostics.log("link.nobodys", provider=who[0], mac=protocol.short_ref("mac", mac))
        for who, one in kept.items():
            row, link, epoch = self.rows.find(*who), self.store.account(*who), one["epoch"]
            if row is None or self.store.open_move(*who) is not None:
                continue
            known = link["epoch"] if link else 0
            if not self._explained(mac, *who, epoch):
                if epoch <= known or link is not None and link["status"] == "conflict":
                    self._passed_over(mac, *who, epoch)
                elif link is not None and link["holder"] not in (None, me, mac):
                    self._claim_told(mac, row, epoch)       # that Mac keeps the account (§0A A38 point 2)
                else:
                    self._now_there(mac, row, epoch, status="kept", claim=True)
                continue
            if link is not None and link["holder"] not in (None, mac) and link["epoch"] >= epoch:
                continue
            if not is_frozen(row):
                if epoch <= known:
                    continue
                if who[0] == CODEX:
                    self._now_there(mac, row, epoch, status="kept")
                    continue
            with self._step():
                self.store.set_account(*who, main_id=row["id"], holder=mac, status="kept", epoch=epoch, **NEW_HOLDING)
            diagnostics.log("link.kept_there", provider=who[0], mac=protocol.short_ref("mac", mac))

    def _drop_member(self, mac):
        """M4 (§6.9): that Mac's relay member goes, and the slots with it; then it is `gone`, and nothing it sends is read
        any more. Tried again at the pass, at most every MEMBER_EVERY, while the carrier can't do it. A link that the
        relay has deleted has no member left."""
        carrier, now = self.service.carrier, self._now()
        if carrier is None or now - self._member_tried.get(mac, -MEMBER_EVERY) < MEMBER_EVERY:
            return
        self._member_tried[mac] = now
        try:
            carrier.remove_member(mac)
        except CarrierError as error:
            if error.kind != "gone":
                diagnostics.log("link.member_waits", lvl="warning", mac=protocol.short_ref("mac", mac), kind=error.kind)
                return
        self.store.note_peer(mac, gone=self.engine.clock())
        self._member_tried.pop(mac, None)
        diagnostics.log("link.member_gone", mac=protocol.short_ref("mac", mac))

    def remove_plan(self, mac: str) -> dict:
        """The plan of Remove This Mac (§6.9, §8.3), but for its id and end, which are the service's: what that Mac holds
        (`holds`); what comes back here because that Mac only claimed it (`back`, not in `holds`); what it had in the
        last LATELY_DAYS and has no more (`lately`, `until` its newest `closed`; an account removed here since is left
        out); what it brought (`brought`: those not accepted go with it); and its open moves (`moves`, refs). An account
        is {"account": its row here, "label", "provider"}."""
        self._removable(mac)
        now = self.engine.clock()
        back = {who for who, _name, _one in self.back_from(mac) if who[0] == CLAUDE}
        held = {(link["provider"], link["identity"]) for link in self.store.accounts() if link["holder"] == mac}
        lately = {}
        for move in self.store.moves(peer=mac):
            who = move["provider"], move["identity"]
            if move["state"] in ("took", "forgotten") and who not in held and move["closed"] is not None and (
                    now - move["closed"] < protocol.LATELY_DAYS * DAY):
                lately[who] = max(lately.get(who, move["closed"]), move["closed"])
        rows = {who: row for who in held | back | set(lately) if (row := self.rows.find(*who)) is not None}
        return {
            "mac": protocol.short_ref("mac", mac),
            "holds": [self._entry(rows[who]) for who in sorted(held - back) if who in rows],
            "back": [self._entry(rows[who]) for who in sorted(back) if who in rows],
            "lately": [{**self._entry(rows[who]), "until": until} for who, until in sorted(lately.items())
                       if who in rows],
            "brought": [{**self._entry(row), "accepted": bool(row["flags"][BROUGHT].get("accepted"))}
                        for row in self._brought_by(mac)],
            "moves": [protocol.short_ref("mv", move["id"]) for move in self.store.moves(open_only=True, peer=mac)
                      if move["kind"] in protocol.MOVE_KINDS]}

    @staticmethod
    def _entry(row):
        return {"account": row["id"], "label": row["label"], "provider": row["provider"]}

    def _removable(self, mac):
        peer = self.store.peer(mac) if self.store.role() == "main" else None
        if peer is None or peer["removed"] is not None:
            raise DeckError("That Mac isn't linked any more.", "not_found")

    def _brought_by(self, mac):
        """The rows of the accounts that Mac brought (`flags.brought`), accepted or not."""
        return [row for row in self.rows.accounts() if isinstance(mark := row["flags"].get(BROUGHT), dict) and (
            mark.get("mac") == mac)]

    def remove(self, mac: str) -> None:
        """Remove This Mac (§6.9), on the move thread: M1 and M2 here; M3 is the service's next ctl to it (its
        `accounts` by `accounts_for`, which leaves out `info.had`), M4 the pass's (`_goodbyes`)."""
        self._removable(mac)
        if self.queue.ask(lambda tell: tell(self._remove(mac) or True), None) is None:
            raise DeckError(self._say(BUSY), "busy")

    def _remove(self, mac, *, brought=True):
        """M1: each take from that Mac with a `link-in` is finished, any other is declined `removed`. M2: first each
        account it brought that waits for the owner goes, as Remove does, wherever its sign-in is (§0A A18, A21), but not
        at Stop Linking (`brought` False: they go on waiting, §0A A23 point 4); then one
        transaction: the peer `removed`, each lend still `sent` to it `forgotten`, each account it held, and each of
        those, nobody's (`signin`; those at the move's epoch; a row that only showed one of its own goes, as at its
        goodbye), their refs in `info.had` (§0A A12), and each claim of that Mac that still stands ends now (§0A A36
        point 3: its notice goes with the Mac, and what was put away for it is kept 7 more days); `ledger` + 1, then the
        ledger item. Then those lends' `link-out`, and what this run knew of that Mac (§0A A34 point 7: the service drops
        its own). Last, what this Mac put away on that Mac's word alone comes back (`_claims_back`). A crash: the pass
        does the rest. Before all that, while that Mac's goodbye isn't through, its steps 1 to 3 (`_last_moves`): a
        lend it says it never took comes back here, and is never `forgotten`; one of them that can't be done now
        refuses the removal as busy. The goodbye's step 4 is not run at a removal: the owner chose to remove that Mac,
        so its claims end as M2 ends them, and what it brought goes as the plan said. The removal notes that it left
        (§0A A40 point 7)."""
        if self.store.peer(mac)["removed"] is not None:
            return
        said = self.store.peer(mac)["info"].get("goodbye")
        if isinstance(said, dict):
            self._last_moves(mac, said)
            if self.store.moves(open_only=True, peer=mac):
                raise DeckError(self._say(BUSY), "busy")
        for move in self.store.moves(open_only=True, peer=mac):
            if (move["side"], move["state"], move["giver"]) == ("receiver", "taking", mac):
                if self.vault.path(IN + move["id"]).exists():
                    self._try(self._take, move)
                else:
                    self._try(self._decline, move, "removed")
        for row in self._brought_by(mac) if brought else ():
            if _waits(row) and row["identity"] != self.engine.active_identity.get(row["provider"]):
                self._try(self._remove_row, row["id"])  # one in use waits, as Remove refuses it (engine.py)
        sent = [move for move in self.store.moves(open_only=True, peer=mac)
                if (move["kind"], move["side"], move["state"], move["receiver"]) == ("lend", "giver", "sent", mac)]
        shown, refs = [], set()
        with self._step():
            self.store.remove_peer(mac)
            for move in sent:
                self.store.set_move(move["id"], "forgotten")
                who = move["provider"], move["identity"]
                row, link = self.rows.find(*who), self.store.account(*who)
                if (row is None or is_frozen(row)) and (link is None or link["epoch"] <= move["epoch"]):
                    self.store.set_account(*who, holder=None, status="signin", epoch=move["epoch"], **NEW_HOLDING)
                refs.add(protocol.account_ref(*who))
            for link in self.store.accounts():
                who = link["provider"], link["identity"]
                if link["holder"] != mac:
                    continue
                row = self.rows.find(*who)
                if link["status"] == "adopted" and row is not None and is_frozen(row) and (
                        row["flags"].get(SHOWS) == mac and not self.vault.path(row["id"]).exists()):
                    self.store.drop_account(*who)
                    shown.append(row["id"])
                else:
                    self.store.set_account(*who, holder=None, status="signin")
                refs.add(protocol.account_ref(*who))
            left = {"goodbye": None, "unlinked": self.engine.clock()} if isinstance(said, dict) else {}
            self.store.note_peer(mac, had=sorted(refs), **left, **self._claims_end(mac))
        for key in shown:
            self.rows.remove(key)
        for move in sent:
            self._drop_sent(self.store.move(move["id"]))
        self._forget_peer(mac)
        diagnostics.log("link.removed", mac=protocol.short_ref("mac", mac), had=len(refs), forgotten=len(sent))
        self._changed()
        self._claims_back(mac)

    def _remove_row(self, key):
        """An account goes as Remove does it: the record and the row, or only the row of a frozen one (engine.py)."""
        with self._account(key):
            row = self.rows.account(key)
            if row is None:
                return
            if is_frozen(row):
                self.rows.remove(key)
            else:
                self.engine.accounts.remove(key)
        self.engine.scheduler.forget(key)
        self.engine.resets.forget(key)

    def _forget_peer(self, mac):
        """What this run knew of a Mac that is no longer in the link: its offers, its answers, its holdings."""
        with self._lock:
            for name in self._listed.pop(mac, {}):
                self._offers.pop(name, None)
                self._since.pop(name, None)
        self._heard.pop(mac, None)
        self._held_there.pop(mac, None)

    def back_from(self, mac):
        """[(account, move id, record)]: each `link-retired` that this Mac put away on Mac `mac`'s word alone (its `retire`
        names that Mac as receiver) while the account's link row still has that move's epoch and nobody else holds it,
        and no leftover `link-out` holds it (§6.9 M2, §0A A26 point 1). `account` is (provider, identity). The
        service's notice `claimed` asks it which standing claims have something put away (§0A A38 point 4)."""
        found = []
        for who, kept in self._put_aways().items():
            link, row = self.store.account(*who), self.rows.find(*who)
            if link is None or row is None or link["holder"] not in (None, mac) or self._left_out(*who):
                continue
            for name, one in kept:
                move = self.store.move(name)
                if move is not None and (move["kind"], move["receiver"], move["epoch"]) == ("retire", mac, link["epoch"]):
                    found.append((who, name, one))
        return found

    def _claims_back(self, mac):
        """The end of M2, also at each pass after it (`_goodbyes`): a Claude Code sign-in put away on a removed Mac's word
        comes back, as T7 brings one (§6.14): the record first, then `held` here at next_epoch(). A Codex one is deleted
        instead: nothing renews a Codex sign-in on its way, so if the claim was true that Mac goes on using the very
        same one, and two Macs would have it. The account then asks for a sign-in (§0A A12)."""
        for (provider, _identity), name, one in self.back_from(mac):
            if provider == CODEX:
                self.vault.remove(RETIRED + name)
                diagnostics.log("link.put_away_gone", provider=provider, move=protocol.short_ref("mv", name))
            elif (row := self.rows.find(provider, one["identity"])) is not None and is_frozen(row):
                self._try(self._bring, name, one, row["id"])

    def stop_plan(self) -> dict:
        """The plan of Stop Linking (§6.8, §8.3), but for its id and end: for each Linked Mac the accounts it holds, the
        open moves, and the accounts that go on waiting for the owner on this Mac on its own (`waiting`, `mac` the Mac
        that brought it; §0A A21). Refused while a Linked Mac is left, unless the relay said the link is `gone`."""
        self._stoppable()
        macs = [{"mac": protocol.short_ref("mac", peer["mac"]), "holds": [
            self._entry(row) for link in self.store.accounts() if link["holder"] == peer["mac"] and (
                row := self.rows.find(link["provider"], link["identity"])) is not None]} for peer in self.store.peers()]
        waiting = [{**self._entry(row), "mac": protocol.short_ref("mac", mac) if isinstance(
            mac := row["flags"][BROUGHT].get("mac"), str) else None} for row in self.rows.accounts() if _waits(row)]
        return {"macs": macs, "moves": [protocol.short_ref("mv", move["id"]) for move in self.store.moves(
            open_only=True) if move["kind"] in protocol.MOVE_KINDS], "waiting": waiting}

    def _stoppable(self):
        """X1's refusals: only on the Main Mac; while a Linked Mac is left, or a move is open, only after the relay said
        that the link is `gone`, as then nobody can be unlinked or told any more (§0A A9)."""
        if self.store.role() != "main":
            raise DeckError("Stop Linking is done on the Main Mac.", "invalid")
        if getattr(self.service, "last_error", None) == "gone":
            return
        if self.store.peers():
            raise DeckError(STOP_LINKED, "invalid")
        if any(move["kind"] in protocol.MOVE_KINDS for move in self.store.moves(open_only=True)):
            raise DeckError(STOP_MOVING, "busy")

    def stop(self) -> None:
        """Stop Linking on the Main Mac (§6.8): X1 on the move thread, then X2 to X4 (`_stopping`), which each pass and
        each start (`finish_leaving`) do again until the link is over. It ends with Keyring.forget(store)."""
        if self.store.meta("status") != "leaving":
            self._stoppable()
        if self.queue.ask(lambda tell: tell(self._stop() or True), None) is None:
            raise DeckError(self._say(BUSY), "busy")

    def _stop(self):
        """X1: after `gone`, M1 and M2 for every Linked Mac, without M2's removal of the accounts they brought that wait
        (§0A A21, A23 point 4), one Mac after another; nobody is told. A goodbye that isn't through goes first, and busy
        while it can't (`_remove`, §0A A40 point 7). Then the invite goes and `status` is `leaving`."""
        if self.store.meta("status") != "leaving":
            self._stoppable()
            for peer in self.store.peers():
                self._remove(peer["mac"], brought=False)
            self.service.pairing.cancel_invite()
            self.store.set_meta(status="leaving")
            diagnostics.log("link.stopping")
        self._stopping()

    def _stopping(self):
        """X2 to X4 (§6.8). X2: the relay deletes the group, one try in each run, not after `gone`. X3: first the
        leftovers, and while one is left nothing after it runs; then what this Mac put away comes back only where T7
        would bring it back (`_all_back`, `_comes_back`, §0A A40 point 6), and every row the link froze becomes `v2`
        without a record (`_end_rows`). X4: the one-time keys
        and what is left of `link-retired-*`, then Keyring.forget."""
        store = self.store
        if store.role() != "main" or store.meta("status") != "leaving":
            return
        if not self._group_tried and getattr(self.service, "last_error", None) != "gone" and (
                self.service.carrier is not None):
            self._group_tried = True
            try:
                self.service.carrier.delete_group()
            except CarrierError as exc:
                diagnostics.log("link.group_kept", lvl="warning", code=exc.kind)
        self._leftovers()
        if self._leftovers_left() or not self._all_back():
            return
        with store.transaction():
            self._end_rows()
        self.service.connect(None)              # no note of this link leaves any more, and no new key
        for prefix in (OTK, RETIRED):           # first: once the tables are gone, no start comes back here
            for name in self._ids(prefix):
                self.vault.remove(prefix + name)
        self.service.keyring.forget(store)
        self._ended_here()
        self.service.connect(None)              # the service takes the role the database has now
        diagnostics.log("link.left", why="stopped")
        self.engine.bump()

    # ---- the end of a link ----
    def unlink(self, *, anyway: bool = False) -> None:
        """Unlink on a Linked Mac, U1 (§6.8): link_meta.status `unlinking`, from which on R1 declines lends
        (`not_linked`) and each pass does U2 to U6 (`_unlinking`). `anyway` is Unlink Anyway (U3): each give of this
        Mac's that nobody answered for UNLINK_WAIT is forgotten as Forget This Move forgets one (§6.9)."""
        if self.store.role() != "linked":
            return
        if self.store.meta("status") in (None, "active"):
            self.store.set_meta(status="unlinking")
            diagnostics.log("link.unlinking")
            self._changed()
        if anyway and self.queue.ask(lambda tell: tell(self._anyway() or True), None) is None:
            raise DeckError(self._say(BUSY), "busy")

    def _anyway(self):
        """Unlink Anyway (U3): what this Mac sent and nobody answered for UNLINK_WAIT is forgotten (`_forget`, §6.9); a
        delivery that a restore rebuilt and that can't be sent is put away as a declined one is (§6.2, `_keep_delivery`);
        and U2 waits for no give any more."""
        if self._giving is not None:
            self._giving["accounts"].clear()
        me, now = self.store.meta("mac"), self.engine.clock()
        for move in self.store.moves(open_only=True):
            if (move["side"], move["giver"]) != ("giver", me) or move["receiver"] == me:
                continue
            if move["state"] == "sent" and move["kind"] in protocol.MOVE_KINDS and (
                    now - (move["updated"] or move["created"]) >= protocol.UNLINK_WAIT):
                self._try(self._forget, move)
            elif (move["kind"], move["state"]) == ("deliver", "freezing"):
                out = self._record(OUT + move["id"])
                if out is not None and out.get("rebuilt"):
                    with self._deliver_lock(move["provider"]):
                        self._try(self._keep_delivery, move, out)

    def was_removed(self) -> None:
        """A fresh note of the Main Mac says `removed` (§6.9): this Mac leaves the link as Unlink does, with `left` saying
        why, and keeps what it holds: U2 gives nothing back. Its last word (U5) lets the Main Mac delete its relay
        member (M4)."""
        if self.store.role() != "linked" or self.store.meta("status") == "leaving" or (
                self.store.meta("left") or {}).get("why") == "removed":
            return
        with self.store.transaction():
            self.store.set_meta(status="unlinking", left={
                "why": "removed", "main": self._name(self.store.meta("main")), "at": self.engine.clock()})
        diagnostics.log("link.removed_here")
        self._changed()

    def _ending(self):
        """This Mac leaves its link: Unlink began (U1), the Main Mac removed it (§6.9), or U6 was cut short."""
        return self.store.meta("status") in ("unlinking", "leaving")

    def _unlinking(self):
        """U2 to U6 (§6.8), from each pass while this Mac leaves its link: each step goes as far as it can, and the next
        pass, or a start, goes on from there. Only U2's wait and U5's word live in memory, and both begin again."""
        if self.store.meta("status") == "leaving":
            self._leave()
            return
        if not self._unlink_gives():
            return
        if self.store.moves(open_only=True):    # U3: every move closed, a take and a delivery that waits too
            return
        self._leftovers()                       # U4: the leftovers first, and nothing after them while one is left
        if self._leftovers_left() or not self._all_back():
            return
        if self._say_unlinked():                # U5
            self._leave()                       # U6

    def _unlink_gives(self):
        """U2: once in this run, each account held here that no session uses goes back (`unlink`, §6.4), if the Main Mac
        was heard within REACHABLE_WITHIN; any other is kept, `v2`, this Mac's own from now on, as are its `adopted`
        ones. Nothing goes back when the Main Mac has removed this Mac (§6.9). A give that waits for something that
        passes (the Main Mac's first note since this start, a switch) is asked again at each pass, for UNLINK_WAIT at
        most. True once U2 is over."""
        me, main = self.store.meta("mac"), self.store.meta("main")
        if self._giving is None:
            self._giving = {"since": self._now(), "accounts": {
                (link["provider"], link["identity"]) for link in self.store.accounts()
                if (link["holder"], link["status"]) == (me, "held")}}
        giving = self._giving
        if (self.store.meta("left") or {}).get("why") == "removed" or not self.service.reachable(
                within=protocol.REACHABLE_WITHIN) or self._now() - giving["since"] >= protocol.UNLINK_WAIT:
            giving["accounts"].clear()
        if not giving["accounts"] or not self.service.fresh(main):
            return not giving["accounts"]
        for provider, identity in sorted(giving["accounts"]):
            link = self.store.account(provider, identity)
            if link is None or (link["holder"], link["status"]) != (me, "held") or self._session(provider, identity):
                giving["accounts"].discard((provider, identity))        # given already, gone, or kept: a session
                continue
            answer = {}
            self._try(self._give_back, provider, identity, "unlink", answer.update)
            if "move" in answer or "refused" in answer:
                giving["accounts"].discard((provider, identity))
        return not giving["accounts"]

    def _session(self, provider, identity):
        """A session may use the account's login here now (B2): Claude Code's while it is the live one, and any Codex,
        as it reads its login only when it starts."""
        if provider == CLAUDE and self.engine.active_identity.get(CLAUDE) != identity:
            return False
        return bool(self._in_use(provider))

    def _leftovers_left(self):
        """U4 and X3 (§0A A29 point 2): a `link-out` or `link-in` whose move is closed, or which the database doesn't
        know. The step waits while one is there, and the log names the records whenever they change."""
        left = sorted((prefix, name) for prefix in (OUT, IN) for name in self._ids(prefix)
                      if (move := self.store.move(name)) is None or move["closed"] is not None)
        if left and left != self._waits_told:
            diagnostics.log("link.leftovers_wait", lvl="warning",
                            records=[prefix + protocol.short_ref("mv", name) for prefix, name in left])
        self._waits_told = left or None
        return bool(left)

    def _all_back(self):
        """U4's put-back (§6.8): an account without a working sign-in here (its row frozen, or usable with a dead one,
        which it goes over) gets the newest of its put-away sign-ins that fits back, however old, as M2 brings one back:
        `adopted`. Nothing else is deleted that isn't shown to be spare (§0A A40 point 2): the account's other put-away
        sign-ins stay where they lie, and so do those of an account that has a working sign-in here, or whose row is
        gone (A27 point 1 may have kept the last copy there for T6). Only what was never this Mac's to use goes: one
        with the mark of a copied Mac, and a Codex one that names another account (§0A A28 point 6). Nor does one come
        back that a forgotten delivery carried (`sent_to`, §0A A40 point 4). An account that only a refused look leaves
        unsure (§0A A29 point 1), or whose usable row has no record that can be read (it is being repaired,
        REVIEW-CODE-2 R2-6), keeps them all. On the Main Mac (X3) one comes back only where T7 would bring it back
        (`_comes_back`), and X4 deletes the rest. True once nothing is left to do."""
        done = True
        for (provider, identity), kept in self._put_aways().items():
            row = self.rows.find(provider, identity)
            if row is None or not is_frozen(row) and (self._refused(row) or self._record(row["id"]) is None):
                continue
            fits = []
            for name, one in kept:
                if one.get("copied") or provider == CODEX and codex.identity_key(one.get("record")) != identity:
                    self.vault.remove(RETIRED + name)
                    diagnostics.log("link.put_away_gone", provider=provider, move=protocol.short_ref("mv", name))
                elif not one.get("sent_to"):
                    fits.append((name, one))
            if fits and (is_frozen(row) or not self._works(row)) and (
                    self.store.role() != "main" or self._comes_back(provider, identity, row)):
                if self._try(self._bring, *fits[0], row["id"], "adopted") is None:
                    done = False                # failed, or the row changed meanwhile: the next pass looks again
        return done

    def _comes_back(self, provider, identity, row):
        """X3 (§0A A40 point 6): on the Main Mac a sign-in put away here comes back only where T7 would bring it back
        in a link: the account is nobody's (`signin`, a Claude Code one) or its sign-in is dead by the provider's word
        (`LinkService.dead`; a Codex one only then). Never into a row another Mac kept or holds, never after
        `conflict`, never while a claim on the account stands (`_claimed_until`)."""
        link, ref = self.store.account(provider, identity), protocol.account_ref(provider, identity)
        if link is None or link["status"] == "conflict" or link["holder"] not in (None, self.store.meta("mac")) or (
                self._claimed_until(provider, identity) == float("inf")):
            return False
        return bool(self.service.dead(ref)) or provider == CLAUDE and link["status"] == "signin" and is_frozen(row)

    def _say_unlinked(self):
        """U5: this Mac's last word. From here on each ctl says `unlinked`, with `holdings` that name what this Mac keeps
        as `kept` (the service builds it, §0A A11); Unlink waits at most UNLINKED_SENT for the carrier to take one.
        True once one went, or that time is over."""
        if not getattr(self.service, "unlinked", False):
            self.service.unlinked = True
            self._unlinked_at = self._now()
            diagnostics.log("link.unlinked")
            self._changed()
            return False
        if self._unlinked_at is None:
            self._unlinked_at = self._now()
        return not getattr(self.service, "unsent", False) or self._now() - self._unlinked_at >= UNLINKED_SENT

    def _leave(self):
        """U6 (§6.8): `status` `leaving`, with `left`, and in the same transaction the rows that the link froze and that
        have no record go (`_end_rows`): those accounts live on the Main Mac. Then the carrier closes, the one-time keys
        go, Keyring.forget rewrites the ledger item and takes the link's tables and secrets, and `left` is written again
        (forget_link() takes it). The keys go first: once the tables are gone, no start comes back here. A start that
        finds `leaving` comes here (`finish_leaving`), as each pass does."""
        store = self.store
        left = store.meta("left")
        if not isinstance(left, dict) or left.get("why") not in ("removed", "unlinked"):
            left = {"why": "unlinked", "main": self._name(store.meta("main")), "at": self.engine.clock()}
        if store.role() != "standalone":
            with store.transaction():
                store.set_meta(status="leaving", left=left)
                gone = self._end_rows()
            for key in gone:
                self.engine.scheduler.forget(key)
            self.service.connect(None)          # no note of this link leaves any more, and no new key
            for name in self._ids(OTK):
                self.vault.remove(OTK + name)
            self.service.keyring.forget(store)
            store.set_meta(left=left)
        self._ended_here()
        self.service.connect(None)              # the service takes the role the database has now
        diagnostics.log("link.left", why=left["why"])
        self.engine.bump()

    def _ended_here(self):
        """What this run knew of the link that has ended here: nothing of it is asked again."""
        with self._key_lock:
            self._key = None
        for known in (self._listed, self._offers, self._since, self._heard, self._unwritten, self._held_there,
                      self._to_use, self._again, self._idle, self._member_tried):
            known.clear()
        self._went_idle.clear()
        self._newer.clear()
        self._accounts = {}
        self._giving = self._unlinked_at = self._waits_told = None
        if self._quit_codex is not None:
            self.engine.drop_notice(self._quit_codex)
            self._quit_codex = None
        self.service.unlinked = False
        self.started = self.store.role() == "standalone"

    def keep_deliveries(self) -> None:
        """Before a join on a Mac whose old link can't be used any more (Pairing._before_link): each new sign-in that
        waited to go to the old Main Mac is saved here as this Mac's own, as U2 saves one (`_own_delivery`); one that
        a restore rebuilt, or of an account this Mac holds, as `_keep_delivery` keeps one."""
        if self.queue.ask(lambda tell: tell(self._keep_deliveries() or True), None) is None:
            raise DeckError(self._say(BUSY), "busy")

    def _keep_deliveries(self):
        for move in self.store.moves(open_only=True):
            if (move["kind"], move["side"], move["state"]) != ("deliver", "giver", "freezing"):
                continue
            out = self._record(OUT + move["id"])
            if out is None:
                continue
            with self._deliver_lock(move["provider"]):
                if out.get("rebuilt") or self._holds(self.rows.find(move["provider"], move["identity"])):
                    self._keep_delivery(move, out)
                else:
                    self._own_delivery(move, out)

    def coming_back(self) -> int:
        """`link.setup.put_away` (a Linked Mac): of the accounts that have a sign-in put away here, how many U4 would
        bring one back to as things are now: frozen here, dead here, or borrowed where U2 would give it back now: no
        session uses it and the Main Mac is in reach (§6.8, §0A A40 point 5). Never with one that a forgotten delivery
        carried (`sent_to`), which U4 leaves where it lies."""
        me, count = self.store.meta("mac"), 0
        gives = (self.store.meta("left") or {}).get("why") != "removed" and self.service.reachable(
            within=protocol.REACHABLE_WITHIN)
        for (provider, identity), kept in self._put_aways().items():
            row, link = self.rows.find(provider, identity), self.store.account(provider, identity)
            if row is None or not is_frozen(row) and self._refused(row):
                continue
            borrowed = gives and link is not None and (link["holder"], link["status"]) == (me, "held") and not (
                self._session(provider, identity))
            if (is_frozen(row) or borrowed or not self._works(row)) and any(
                    not one.get("copied") and not one.get("sent_to") and (
                        provider == CLAUDE or codex.identity_key(one.get("record")) == identity) for _name, one in kept):
                count += 1
        return count

    def finish_leaving(self) -> None:
        """What is left to do when a start finds link_meta.status "leaving": U6 on a Linked Mac, X2-X4 on the Main
        Mac. On a copied Mac whose owner chose Use Them Here (`decided`), C4's end (§6.11): `Keyring.forget` writes the
        ledger item before the database, and a start after a crash in between comes here. Its pass does C5 then, on a
        Mac without a link."""
        if (self.store.meta("copied") or {}).get("decided"):
            from . import copied
            copied.finish_use(self)
            self.started = self.store.role() == "standalone"
            return
        self.started = True                     # should it fail now, each pass tries again
        self._try(self._leave if self.store.role() == "linked" else self._stopping)

    def end_rows(self, *, copied: bool = False) -> None:
        """The account rows as the end of this link leaves them: on the Main Mac each row the link froze becomes "v2"
        without a record (X3), and one that has none asks for a sign-in by its own state, as no link row is left to say
        it (P8-14); on a Linked Mac each frozen row with a link row and no record goes (U6,
        LinkStore.remove_account). Joins the caller's transaction and needs the link's tables as they were:
        Pairing._start_link calls it just before LinkStore.forget_link(), when a new link replaces one whose keys were
        lost (§6.11). It must do no I/O but the database's: whether a record is there it only looks up.
        With `copied` (a copied Mac's link, ask 5 of reports/P3-copied.md) always U6's rows, and never one that came
        with the copy (`flags.copied`): Use Them Here or the join decides those."""
        self._end_rows(copied=copied)

    def _end_rows(self, *, copied=False):
        """`end_rows`: answers the ids of the rows that went."""
        gone = []
        for link in self.store.accounts():
            row = self.rows.find(link["provider"], link["identity"])
            if row is None or row["owner"] != "moved":
                continue
            if self.store.role() == "main" and not copied:
                fields = {"owner": "v2"}
                if not self.vault.path(row["id"]).exists():
                    fields.update(_asking(row))         # X3: it asks for a sign-in, whatever it said before the link
                self.store.update_account(row["id"], **fields)
            elif not came_along(row) and not self.vault.path(row["id"]).exists():
                self.store.remove_account(row["id"])
                gone.append(row["id"])
        return gone
