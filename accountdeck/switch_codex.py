"""Consent-bound Codex switching; only auth.json is exchanged (docs/mac/PLAN.md §1.8).

The consumers are what the process controller classifies (ChatGPT.app, the codex processes it bundles,
Codex CLI terminals); Codex Desktop is never signalled, and the Codex CLI is the one
`Codex.executable()` resolves."""
from contextlib import ExitStack
from dataclasses import dataclass, replace
import json
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit
import uuid

from . import codex_auto
from .cli_accounts import ON_THE_MOVE
from .config import safe_mode
from .rules import age_text, clock_text, headroom_line, plan_current, plan_target
from .core import DeckError, FileTransaction, digest, is_frozen, json_bytes, placing_link
from .diagnostics import Manifest, log
from .operations import Operation, OperationCancelled
from .platform import facts_mac
from .procs import ProcessSet, unix_time
from .providers.codex import ACCESS_EXPIRY_MARGIN, RPC, Codex, daemon_settings, fingerprint, identity_key, token_state
from .sessions import valid_uuid
from .switching import DryRun, QuickOp, assemble, claim, context, note, register, submit

LOGIN_WAIT = 15 * 60
LOGIN_ACTIONS = ("add", "finish-login", "cancel-login")
SESSION_NAMES = {"codex_tui": "Codex terminal", "codex_app_server_child": "Codex app server",
                 "codex_desktop": "Desktop app"}


def processes(ctx):
    rows = ctx.procs.snapshot()
    kinds = ctx.procs.classify(rows)
    consumers = ctx.procs.codex_consumers(rows=rows)     # one look: a process seen by neither would be missed
    daemons = [row for row in kinds["codex_daemon"] if not ctx.procs.codex_elsewhere(row)]
    return consumers, daemons, ProcessSet.of(consumers + daemons)


def moving(engine, account):
    """True while a move of this Codex account to or from another Mac is open: its sign-in is the link's alone then."""
    row = engine.store.account(account)
    return row is not None and engine.link.store.open_move("codex", row["identity"]) is not None


def _left_live(ctx, account):
    """The login Codex has now is one this Mac gave away or put away, and the account's row has another (`left`)."""
    try:
        return ctx.accounts.left(ctx.codex.current(), ctx.engine.store.account(account))
    except DeckError:
        return False


@dataclass(frozen=True)
class NewLogin:
    """A sign-in just added for the workspace already in use. The two file digests stay in
    memory, including in the plan registry. Only the local account id reaches the dashboard."""
    account: str
    before: str
    saved: str

    @classmethod
    def remember(cls, ctx, account, profile):
        if ctx.engine.link.role != "standalone" or ctx.engine.link.copied:
            return
        try:
            live = ctx.codex.current()
            if (identity_key(live) == identity_key(profile) and live != profile
                    and ctx.vault.get(account) == profile and not ctx.accounts.left(live, ctx.store.account(account))):
                ctx.engine.codex_new_login = cls(account, digest(json_bytes(live)), digest(json_bytes(profile)))
        except DeckError:
            pass     # the Add succeeded, but there is no current sign-in we can offer to update

    def current(self, adapter):
        try:
            return digest(json_bytes(adapter.current())) == self.before
        except DeckError:
            return False

    def check(self, ctx):
        if (ctx.engine.codex_new_login != self or ctx.engine.link.role != "standalone"
                or not self.current(ctx.codex)
                or digest(json_bytes(ctx.vault.get(self.account))) != self.saved):
            if ctx.engine.codex_new_login == self:
                ctx.engine.codex_new_login = None
                ctx.engine.bump()
            raise DeckError("Codex updated its sign-in. The one in use was left alone.", "stale_plan")


def build_plan(ctx, account, purpose="switch", *, ignore_op=None):
    if purpose not in ("switch", "capture", "add", "finish-login", "cancel-login", "recover"):
        raise DeckError("That Codex action is unavailable.", "invalid")
    engine = ctx.engine
    if purpose == "switch" and is_frozen(engine.store.account(account)):
        raise DeckError("This account's sign-in belongs to another computer.", "read_only")
    if purpose == "switch" and moving(engine, account):
        raise DeckError(ON_THE_MOVE, "busy")
    isolated = purpose in LOGIN_ACTIONS
    if not isolated:
        engine.sense_active(only="codex")
    views = [a for a in engine.snapshot()["accounts"] if a["provider"] == "codex"]
    current = next((a for a in views if a["active"]), None)
    target = next((a for a in views if a["id"] == account), None) if purpose == "switch" else None
    if purpose == "switch" and (target is None or not target["switchable"]):
        raise DeckError("Choose a saved Codex account.", "not_found")
    # Codex on the account with a login that this Mac gave away or put away, while the row has another: the switch
    # puts the row's sign-in in, and the login Codex had is never saved (§0A A39 point 4, `AccountService.left`).
    replacement = None
    if target and target["active"] and not _left_live(ctx, account):
        replacement = engine.codex_new_login
        if replacement is None or replacement.account != account:
            raise DeckError("This account is already active.", "invalid")
        replacement.check(ctx)
    # A sign-in in a private home neither touches nor stops a running Codex. A session starting
    # or ending must not invalidate Save or leave an Add that can't be cancelled.
    consumers, daemons, found = ([], [], ProcessSet(())) if isolated else processes(ctx)
    blockers = []
    if engine.read_only:
        blockers.append(note("read_only", "Another AccountDeck 2 is managing your sign-ins. Quit it to make changes here."))
    if not engine.identity_known["codex"] and purpose != "recover" and not isolated:
        blockers.append(note("identity", "The current Codex sign-in cannot be identified. Nothing will change."))
    if engine.recovery and purpose not in ("recover", "cancel-login"):
        blockers.append(note("recovery", "Finish the pending recovery first."))
    if purpose == "recover" and found.pairs:
        blockers.append(note("busy", "Close Codex and its daemon before recovering the previous sign-in."))
    if (engine.login and purpose not in ("finish-login", "cancel-login")) or engine.pending and engine.pending["id"] != ignore_op:
        blockers.append(note("busy", "Finish or cancel the current action first."))
    # ctime 0 means "start time unknown" (on macOS, e.g. another user's process): unverifiable, so it blocks.
    if len(daemons) > 1 or any(not r.ctime or r.family == "?" or r.kind == "unknown" for r in consumers + daemons):
        blockers.append(note("safety", "The Codex process set cannot be verified."))
    try:
        if purpose not in ("finish-login", "cancel-login"):
            ctx.codex.validate_store()
        if purpose in ("switch", "add"):
            ctx.codex.command()
        if target:
            profile = ctx.vault.get(account)
            if identity_key(profile) != engine.store.account(account)["identity"]:
                raise DeckError("The saved sign-in has a different identity.", "identity")
            if target["credential"]["state"] == "reauth_required":
                raise DeckError("Sign in again before switching to this account.", "reauth_required")
            ctx.codex.restore(profile, DryRun())
    except DeckError as exc:
        blockers.append(note(exc.code, str(exc)))
    running = {"desktop": False, "sessions": [], "busy": 0, "unknown": 0, "foreign_claude": 0,
               "codex_consumers": [{"pid": r.pid, "kind": r.kind.removeprefix("codex_"),
                                    "started": unix_time(r.ctime),
                                    "parent": None} for r in consumers]}
    saved = current is not None and not current["saved"] and purpose == "switch"
    headroom, tip, warnings = None, None, []
    if target:
        now = ctx.clock()
        headroom = {"now": headroom_line(current, now) or None if current else None,
                    "after": headroom_line(target, now) or None}
        if target.get("restriction"):
            warnings.append(note("restriction", target["restriction"] + "."))
        if target["error"] or target["last_good_at"] is None:
            warnings.append(note("usage", "Codex hasn’t confirmed this account’s current limits."))
        elif target["stale"]:
            ago = age_text(now - target["last_good_at"])
            warnings.append(note("stale", f"Codex last reported this account’s limits {ago} ago."))
        if consumers:
            tip = (f"Close the listed sessions yourself. AccountDeck waits up to {ctx.timings.consent_ttl / 60:g} minutes. "
                   "If a new session starts, you’ll be asked to review the switch again.")
        if daemons:
            warnings.append(note("daemon", "AccountDeck will restart the background Codex daemon after all sessions close."))
    result = assemble(ctx, provider="codex", purpose=purpose, account=account, target=plan_target(target) if target else None,
                      current=plan_current(current) if current else None, headroom=headroom, running=running,
                      pairs=found.pairs, blockers=blockers, warnings=warnings, tip=tip,
                      will=(["Wait for Codex sessions to close.", "Save the outgoing sign-in.",
                             "Replace only auth.json and verify the selected account."] if purpose == "switch" else
                            ["Use an isolated sign-in folder. The current Codex sign-in stays in place."]),
                      preserved=["Codex configuration, MCP servers, plugins and session history"],
                      account_bound=["ChatGPT workspace, limits and credits"],
                      invisible=None, stop_tier="not_running", saves_outgoing=saved)
    if warnings and purpose == "switch":
        result.plan["confirmation_required"] = True
    if replacement:
        result.plan.update(confirmation_required=True, remember_available=False,
                           will=["Check the new sign-in with OpenAI.", "Update only auth.json for the current workspace."])
    result.entry["identity"] = ((engine.login or {}).get("_ticket") if isolated else
                                (engine.active_identity["codex"], replacement))
    return result


def plan_codex_switch(ctx, account=None, purpose="switch", *, ignore_op=None):
    return register(ctx, build_plan(ctx, account, purpose, ignore_op=ignore_op))


WAIT_EXPIRED = ("Codex sessions were still open when this switch's confirmation expired. Nothing was changed; "
                "review the switch again.")
RESTORED = "The previous Codex sign-in was restored."
KEPT = "Codex changed its sign-in after the interrupted switch, so AccountDeck left that sign-in in place and saved it."
LEFT = ("Codex changed after the interrupted switch and holds no sign-in AccountDeck can save, so AccountDeck left "
        "Codex as it is. Your saved accounts are unchanged.")
RECOVERED = (RESTORED, KEPT, LEFT)      # what Recover says, the one furthest from "restored" when records differ


def recover_one(ctx, tx):
    """Recover for one interrupted Codex switch (`tx`); returns what to say: RESTORED, KEPT or LEFT. auth.json gets
    the login from before the switch while it still holds the one the switch wrote. When Codex wrote another since
    (it renewed the login it was given, or was signed in again), that one is newer than anything the record could
    put back, so it stays: it is saved under the account its own tokens name (KEPT), and the record is closed
    ("kept"), as a record is never put back once it was found in conflict. Nothing is written to auth.json then, so
    no Codex session is touched. The login from before the switch was saved by the switch before it wrote anything.
    The record is closed in the same way when Codex holds nothing AccountDeck can save (LEFT)."""
    try:
        tx.rollback()
        return RESTORED
    except DeckError as exc:
        if exc.code != "recovery":
            raise
    said = KEPT
    try:
        ctx.accounts.capture("codex", owner="v2")
    except DeckError as exc:
        # Signed out, an API key, a file that cannot be read, or a login only another computer's AccountDeck
        # saves: nothing to keep here. Anything else (the vault, the keychain) leaves the record open for the
        # next Recover.
        if exc.code not in ("login_needed", "read_only"):
            raise
        said = LEFT
    tx.doc["status"] = "kept"
    tx.save()
    log("codex.recover_kept", saved=said is KEPT)
    return said


class CodexSwitch(Operation):
    preemptible = True        # nothing changes while it waits for Codex sessions to close (the "wait" step)

    def __init__(self, ctx, claimed, target, *, automatic=False):
        super().__init__("switch", provider="codex", account=target["id"], label=target["label"],
                         consent=claimed.mode, token=claimed.token,
                         steps=(("wait", "Waiting for Codex sessions"), ("save", "Saving the current sign-in"),
                                ("restore", "Restoring the selected sign-in"), ("verify", "Checking the sign-in")))
        self.ctx, self.claimed, self.target = ctx, claimed, target
        self.original, self.replacement = claimed.entry["identity"]
        self.automatic = automatic
        self.target_checked = False
        self.reason = None

    def _before_write(self, path, before, live, profile):
        """The write-ahead backup can take time. Check again after it, including a renewal by
        the same account: a workspace id alone does not identify the sign-in we saved."""
        ctx, engine = self.ctx, self.ctx.engine
        if engine.read_only or time.time() >= self.token.expires:
            raise DeckError("The switch confirmation expired. Review it again.", "stale_plan")
        row = engine.store.account(self.account)
        if not row or is_frozen(row) or row["identity"] != self.target["identity"] or moving(engine, self.account):
            raise DeckError("The selected Codex account changed. Review the switch again.", "identity")
        if ctx.vault.get(self.account) != profile:
            raise DeckError("The saved sign-in changed. Review the switch again.", "identity")
        if self.automatic:
            self.reason = codex_auto.check(engine, self)
        if self.replacement:
            self.replacement.check(ctx)
        ctx.codex.validate_store()
        if processes(ctx)[2].pairs:
            if self.automatic:
                raise OperationCancelled("Codex opened. Auto-switch will wait for it to close.")
            raise DeckError("Codex started again. Nothing was changed.", "busy")
        try:
            same = (before is None if live is None else before is not None and json.loads(before) == live)
            same = same and (path.read_bytes() if path.exists() else None) == before
        except (OSError, ValueError):
            same = False
        if not same:
            raise DeckError("Codex updated its sign-in. Review the switch again.", "identity")

    def _lock_accounts(self, stack):
        ctx, engine = self.ctx, self.ctx.engine
        ctx.scheduler.pause("codex")
        self.paused = True
        for row in engine.store.accounts():
            if row["provider"] == "codex":
                lock = ctx.scheduler.account_lock(row["id"])
                if not lock.acquire(timeout=ctx.timings.lock_wait):
                    raise DeckError("A Codex usage check is still running.", "busy")
                stack.callback(lock.release)
        row = engine.store.account(self.account)
        if not row or row["identity"] != self.target["identity"]:
            raise DeckError("The selected Codex account changed. Review the switch again.", "identity")
        if is_frozen(row):
            raise DeckError("This account's sign-in belongs to another computer.", "read_only")
        if moving(engine, self.account):
            raise DeckError(ON_THE_MOVE, "busy")
        if row["credential_state"] == "reauth_required":
            raise DeckError("Sign in again before switching to this account.", "reauth_required")
        self.target = row
        moves = engine.link.moves
        if moves is not None and (busy := moves.signing_out("codex")):
            raise DeckError(busy, "busy")   # a copied Mac: F4 takes the copied login out first (§6.11)
        if self.automatic:
            codex_auto.check(engine, self)

    def _wait(self, stack):
        """Leave usage checks running during a long wait, except on a link, where the locks
        also keep a second Mac from taking one of these accounts. Look again under the locks."""
        ctx, engine = self.ctx, self.ctx.engine
        allowed = set(self.token.pairs)
        if engine.link.role != "standalone" or engine.link.copied:
            self._lock_accounts(stack)
        while True:
            self.checkpoint()
            consumers, daemons, found = processes(ctx)
            if self.automatic and found.pairs:
                raise OperationCancelled("Codex opened. Auto-switch will wait for it to close.")
            if not set(found.pairs) <= allowed:
                raise DeckError("The Codex process set changed. Review the switch again.", "needs_reconfirm",
                                plan=plan_codex_switch(ctx, self.account, ignore_op=self.id))
            if time.time() >= self.token.expires:
                raise DeckError(WAIT_EXPIRED, "stale_plan")
            if not consumers:
                if self.paused:
                    break
                self._lock_accounts(stack)
                continue
            if self.consent != "idle":
                raise DeckError("Close the Codex sessions or choose Wait.", "busy")
            waiting = [{"pid": r.pid, "name": f"{SESSION_NAMES[r.kind]} (PID {r.pid})", "status": "busy"}
                       for r in consumers]
            if self.waiting_on != waiting:
                self.set_waiting(waiting)
            self.sleep(.25)
        engine.sense_active(only="codex")
        if not engine.identity_known["codex"] or engine.active_identity["codex"] != self.original:
            raise DeckError("The outgoing sign-in changed. Review the switch again.", "identity")
        if engine.read_only:
            raise DeckError("Codex sign-ins are read-only.", "read_only")
        if self.replacement:
            self.replacement.check(ctx)
        return daemons

    def _checked_profile(self):
        """Confirm the selected workspace before writing. An explicit switch can proceed
        offline with a warning. A refused login or a different workspace never proceeds."""
        ctx, engine = self.ctx, self.ctx.engine
        profile = ctx.accounts.codex_profile(self.target)
        if identity_key(profile) != self.target["identity"]:
            raise DeckError("The saved sign-in identity changed.", "identity")
        remaining = token_state(profile, ctx.clock()).remaining
        self.set_phase("restoring", "Checking the selected account with OpenAI…")
        if self.replacement:
            # A normal read of the active account would check its old, live login.
            if remaining is None or remaining <= ACCESS_EXPIRY_MARGIN:
                raise DeckError("The new Codex sign-in has expired. Sign in again.", "login_needed")
            reading = ctx.codex.usage(profile, mode="read_only")
            if reading.error or not reading.usage:
                raise DeckError("OpenAI couldn’t confirm the new sign-in. The current one stays in place.", "codex")
            return profile, "verified"
        if self.automatic:
            if remaining is None or remaining <= codex_auto.LOGIN_MARGIN:
                raise OperationCancelled("Codex auto-switch needs a longer-lasting sign-in.")
        elif remaining is not None and remaining < codex_auto.LOGIN_MARGIN:
            reading = ctx.accounts.renew_codex(self.target, profile)
            if reading.error is not None:
                raise reading.error
            profile = ctx.accounts.codex_profile(self.target)
            if identity_key(profile) != self.target["identity"]:
                raise DeckError("The renewed sign-in belongs to another account.", "identity")
        # Keep this reading, including a reset outcome or a request to wait, instead of
        # probing again immediately after the switch. Only transient failures may
        # leave an explicit switch unconfirmed. An unknown answer fails closed.
        status = engine._refresh(self.account, read_only=True)
        self.target_checked = True
        if status != "ok":
            if not self.automatic and status in ("network", "timeout", "outage", "rate_limited"):
                return profile, "unconfirmed"
            reason = ("Codex returned a different workspace." if status == "identity" else
                      "OpenAI couldn’t confirm the selected Codex sign-in.")
            self.report.update(verified="failed", verify_reason=reason)
            raise DeckError(reason + " The current sign-in stays in place.", "identity" if status == "identity" else "codex")
        if self.automatic:
            codex_auto.check(engine, self)
        return profile, "verified"

    def run(self):
        ctx, engine = self.ctx, self.ctx.engine
        manifest = Manifest.start(self.id, "switch", directory=Path(ctx.paths.data_dir) / "logs" / "manifests")
        self.report["manifest"] = self.id
        manifest.set("consent.mode", self.consent).set("consent.pair_count", len(self.token.pairs))
        tx, stopped, outcome, typed = None, False, "failed", None
        moves = getattr(engine.link, "moves", None)
        codex_exe = ctx.codex.executable()
        self.paused = False
        try:
            with ExitStack() as stack:
                until = clock_text(self.token.expires, time.time())
                with self.step("wait", phase="waiting_idle", message=f"Close these sessions by {until} to switch."):
                    daemons = self._wait(stack)
                    # The wait ends before the cancel is checked: a cancel, or a preempt (allowed only while
                    # waiting), that came first ends the job here; after the phase change both are refused.
                    self.set_phase("stopping", "Stopping the Codex daemon…" if daemons else
                                   "Checking that Codex is closed…", cancellable=False)
                    self.checkpoint()
                    if daemons:
                        result = ctx.procs.codex_daemon_stop(codex_exe, ctx.paths.codex_home,
                                                            daemon_settings(ctx.paths.codex_home))
                        if result == "timeout":
                            raise DeckError("The Codex daemon is still running. Nothing was changed.", "busy")
                        stopped = result == "stopped"
                    if processes(ctx)[2].pairs:
                        raise DeckError("Codex is still running. Nothing was changed.", "busy")
                with self.step("save", phase="saving", message="Saving the current Codex sign-in…"):
                    current = engine.active_identity["codex"]
                    outgoing = engine.store.find("codex", current) if current is not None else None
                    live = ctx.codex.current() if current is not None else None
                    if live is not None and identity_key(live) != current:
                        raise DeckError("The outgoing sign-in changed. Review the switch again.", "identity")
                    if self.automatic and (not fingerprint(live) or not outgoing or is_frozen(outgoing)
                                           or ctx.accounts.left(live, outgoing)
                                           or moves is not None and moves.leaves_typed("codex", outgoing)):
                        raise OperationCancelled("The current Codex sign-in is unavailable for auto-switch.")
                    # One that this Mac gave away is nobody's here: it isn't saved, and after this Codex has it no more.
                    if self.replacement:
                        # The vault already has the new sign-in. Capturing the outgoing login
                        # over it would undo Add. The transaction still backs up the live file.
                        self.replacement.check(ctx)
                    elif live is not None and not ctx.accounts.left(live, outgoing):
                        if moves is not None and moves.leaves_typed("codex", outgoing):
                            # Typed by hand, it can't be saved as its account's: put away, and the switch goes on (§6.14).
                            typed = moves.put_typed_away("codex", live)
                        else:
                            ctx.accounts.save("codex", live, ctx.codex.identity(live), owner="v2")
                with self.step("restore", phase="restoring", message="Restoring the selected sign-in…"):
                    if processes(ctx)[2].pairs:
                        raise DeckError("Codex started again. Nothing was changed.", "busy")
                    active = ctx.codex.active_identity()
                    if active.status == "unknown" or active.identity != self.original:
                        raise DeckError("The outgoing sign-in changed.", "identity")
                    profile, verified = self._checked_profile()
                    tx = FileTransaction(ctx.vault, engine.roots(),
                                         before_write=lambda path, before: self._before_write(path, before, live, profile))
                    # The accounts it goes from and to, as Claude Desktop's record names them: the state says so of
                    # one that is cut short (`recovery.from`, `to`). A record without them is read as before.
                    outgoing = engine.store.find("codex", self.original) if self.original else None
                    tx.doc.update(provider="codex", purpose="switch", target_id=self.account,
                                  outgoing_id=outgoing and outgoing["id"])
                    ctx.codex.restore(profile, tx)
                with self.step("verify", phase="verifying", message="Checking the selected Codex account…"):
                    if ctx.codex.current() != profile:
                        raise DeckError("Codex did not retain the selected sign-in.", "identity")
                    summary = (f"Codex is ready as {self.label}." if verified == "verified" else
                               f"Codex switched to {self.label} locally. OpenAI couldn’t confirm the sign-in yet.")
                    if self.automatic:
                        summary = f"Codex switched automatically to {self.label}. {self.reason}"
                    elif self.replacement:
                        summary = f"Codex is using the new sign-in for {self.label}."
                    self.report.update(verified=verified, verified_at=ctx.clock() if verified == "verified" else None,
                                       verify_reason=None if verified == "verified" else "Only the local sign-in could be checked.",
                                       summary=summary +
                                       (" The outgoing account was saved." if self.claimed.plan["saves_outgoing"] and (
                                           typed is None) else ""))
                    tx.commit()
                    engine.codex_new_login = None
                    if engine.link.moves is not None:
                        engine.link.moves.codex_switched(self.target["identity"])
                    manifest.set("verification.result", verified)
                    outcome = "success"
        except BaseException:
            if tx is not None and tx.doc["status"] != "complete":
                try:
                    if tx.doc["changes"] and processes(ctx)[2].pairs:
                        tx.doc["status"] = "conflict"
                        tx.save()
                    else:
                        tx.rollback()
                finally:
                    # Left for Recover, which holds the renewal of the login it puts back (engine.login_held). Set
                    # before reads of Codex resume below, so that login is not renewed in between.
                    engine.recovery = engine._scan_recovery()
            raise
        finally:
            # A login typed by hand that this switch put away is decided by what Codex holds now; one that Recover still
            # has waits for the link's pass (Moves._typed_leftover).
            if typed is not None and (tx is None or tx.doc["status"] in ("complete", "rolled_back")):
                try:
                    moves.typed_left(typed)
                except Exception as exc:        # noqa: BLE001 - the switch is over either way; the pass decides it then
                    log("link.typed_left_failed", lvl="warning", error_type=type(exc).__name__)
            if stopped:
                try:
                    restarted = ctx.procs.codex_daemon_start(codex_exe, ctx.paths.codex_home)
                except Exception as exc:
                    log("codex.restart_failed", lvl="warning", error_type=type(exc).__name__)
                    restarted = False
                if not restarted:
                    engine.notice("The Codex daemon didn’t restart. Open Codex to start it again.", level="warning")
            if self.paused:
                ctx.scheduler.resume_provider("codex")
            manifest.set("outcome", outcome).finish()


def start_automatic(engine, account):
    """Only the local tick may ask for this. No API field turns a user's switch into an automatic one."""
    ctx = context(engine)
    claimed = claim(ctx, "switch", {}, account=account, provider="codex", build=build_plan,
                    families=ctx.paths.codex_families, optional=True)
    target = engine.store.account(account)
    if not target or claimed.token.pairs or engine.runner.pending():
        raise DeckError("Codex is busy.", "busy")
    return submit(ctx, claimed, CodexSwitch(ctx, claimed, target, automatic=True))


def dispatch(engine, name, body, *, quiet=False):
    ctx = context(engine)
    account = body.get("id")
    if name == "switch-plan":
        return {"plan": plan_codex_switch(ctx, account, body.get("purpose", "switch"))}
    if name == "recover":
        claimed = claim(ctx, "recover", body, provider="codex", build=build_plan)
        def recover():
            if processes(ctx)[2].pairs or engine.read_only:
                raise DeckError("Close Codex before recovering.", "busy")
            said = RESTORED
            for key in engine.recovery:
                tx = FileTransaction.load(ctx.vault, engine.roots(), key)
                if tx.doc.get("provider") == "codex":
                    said = max(said, recover_one(ctx, tx), key=RECOVERED.index)
            return said
        return submit(ctx, claimed, QuickOp("recover", recover, provider="codex", message="Recovering Codex…",
                                           step=("recover", "Restoring the previous sign-in")))
    if name in LOGIN_ACTIONS:
        claimed = claim(ctx, name, body, provider="codex", build=build_plan, families=ctx.paths.codex_families)
        device = body.get("device_code") is True or body.get("method") == "device_code"
        return submit(ctx, claimed, login_job(ctx, name, claimed.entry["identity"], device=device))
    if name in ("switch", "capture"):
        claimed = claim(ctx, name, body, account=account if name == "switch" else None,
                        provider="codex", build=build_plan, families=ctx.paths.codex_families)
        if name == "switch":
            op = CodexSwitch(ctx, claimed, engine.store.account(account))
            op.quiet = quiet        # R7's switch after a borrow: the borrow's notice tells it (link/moves.py `_use`)
            return submit(ctx, claimed, op)
        def capture():
            ctx.accounts.capture("codex", label=body.get("label"), owner="v2")
            return "The current Codex account was saved."
        return submit(ctx, claimed, QuickOp("capture", capture, provider="codex", message="Saving Codex…",
                                           step=("capture", "Saving the sign-in")))
    if name == "open":
        if engine.read_only or engine.pending or engine.recovery:
            raise DeckError("Finish the current action before opening Codex.", "busy")
        session = body.get("session")
        if session is not None and not valid_uuid(session):
            raise DeckError("Choose a valid session.", "invalid")
        ctx.procs.launch_codex(ctx.codex.executable(), ctx.paths.codex_home, ctx.settings.get("cwd"), session)
        return {}
    if name == "stop-consumer":
        entry = engine.plans.get(body.get("plan_id"))
        if (not entry or entry["provider"] != "codex" or entry["purpose"] != "switch"
                or engine.clock() >= entry["expires"]):
            raise DeckError("Review the Codex switch again.", "stale_plan")
        claimed = claim(ctx, entry["purpose"], {**body, "consent": "now"}, account=entry["account"],
                        provider="codex", build=build_plan, families=ctx.paths.codex_families)
        row = next((r for r in ctx.procs.codex_consumers() if r.pid == body.get("pid")), None)
        if row is None:
            raise DeckError("That Codex session has ended.", "not_found")
        def stop():
            ctx.procs.stop_consumer(claimed.token, row)
            return "The selected Codex session was stopped."
        return submit(ctx, claimed, QuickOp("stop-consumer", stop, provider="codex", message="Stopping the selected session…",
                                           step=("stop", "Stopping the selected session")))
    raise DeckError("Sign in using Codex, then save the signed-in account here.", "unsupported")


def login_job(ctx, name, ticket, *, device=False, failure=None):
    """One Add and its completion share a ticket. A delayed Save or Cancel must never end a later Add."""
    engine = ctx.engine

    def act():
        login = engine.login or {}
        if engine.read_only or login.get("_ticket") != ticket:
            raise DeckError("This Codex sign-in is no longer open.", "stale_plan")
        if name == "add":
            if login:
                raise DeckError("Finish the current sign-in first.", "busy")
            flow = Enrollment(ctx, device=device)
            now = ctx.clock()
            engine.login = {"provider": "codex", "started": now, "expires": now + LOGIN_WAIT,
                            "url": flow.url, "user_code": flow.user_code, "automatic": bool(flow.login_id),
                            "_flow": flow, "_ticket": op.id}
            engine.closers.append(flow.close)
            return "Sign in with ChatGPT. Your current Codex account stays in place."
        flow = login.get("_flow")
        if flow is None:
            raise DeckError("No Codex sign-in is waiting.", "invalid")
        said = None
        if name == "finish-login":
            try:
                said = flow.save()
            except Exception:
                # A completed sign-in that couldn't be placed (e.g. while its account moves)
                # stays available for an explicit retry. Never repeat the operation on every tick.
                if flow.stopped:
                    engine.login = {**login, "automatic": False, "url": None, "user_code": None, "expires": None}
                raise
        flow.close()
        engine.login = None
        engine.closers.remove(flow.close)
        if flow.saved is not None:
            key, label = engine.link.account_of("codex", flow.saved)
            op.account, op.label = key, label if key else None
            if key is not None:
                ctx.scheduler.request(key, ctx.clock())
            return said or "Codex account saved."
        if failure:
            raise DeckError(failure, "login_needed")
        return "Sign-in cancelled."

    op = QuickOp(name, act, provider="codex", message="Updating the Codex sign-in…",
                 step=("login", "Codex sign-in"))
    return op


def poll_enrollment(engine):
    """A matching app-server notification and the completed login in its private home finish Add,
    even with the window closed. The tick never waits for the helper or performs the save."""
    login = engine.login or {}
    flow = login.get("_flow")
    if (login.get("provider") != "codex" or flow is None or not login.get("expires") or engine.read_only
            or engine.runner.busy or engine.runner.pending()):
        return
    result = flow.rpc.login_result(flow.login_id) if login.get("automatic") else None
    if result is True and flow.ready():
        action, failure = "finish-login", None
    elif result is False or login.get("automatic") and flow.rpc.process.poll() is not None:
        action, failure = "cancel-login", "Codex ended the sign-in. Start again to get a new sign-in page."
    elif engine.clock() >= login["expires"]:
        action, failure = "cancel-login", "The Codex sign-in expired. Start again to get a new sign-in page."
    else:
        return
    try:
        engine.submit(login_job(context(engine), action, login["_ticket"], failure=failure))
    except DeckError as exc:
        if exc.code != "busy":
            raise


def _sign_in_page(url):
    """Only offer a browser jump to an HTTPS sign-in page on one of OpenAI's domains."""
    if not isinstance(url, str) or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
        return False
    try:
        page = urlsplit(url)
        if page.scheme != "https" or page.username is not None or page.port not in (None, 443):
            return False
    except ValueError:
        return False
    domains = ("openai.com", "chatgpt.com") + (("example.test",) if safe_mode() else ())
    host = page.hostname or ""
    return any(host == domain or host.endswith("." + domain) for domain in domains)


class Enrollment:
    """A fresh helper home prevents the official login flow from revoking the current account. The sign-in made in it is
    stored once (`saved`, then its identity): when the clean-up fails, the account may have a newer one by the next
    try, or be on another Mac."""
    def __init__(self, ctx, *, device=False):
        self.ctx, self.rpc, self.closed, self.saved = ctx, None, False, None
        work = Path(ctx.paths.data_dir) / "work"
        work.mkdir(parents=True, exist_ok=True)
        self.home = Path(tempfile.mkdtemp(prefix="login-", dir=work))
        self.url, self.user_code, self.login_id, self.stopped = None, None, None, False
        self.adapter = Codex(replace(ctx.paths, codex_home=self.home), ctx.procs)
        try:
            ctx.codex.setup_home(self.home)
            if ctx.engine.mode == "demo":
                from .config import Paths
                from .providers.fake import build_fake_home
                fake = Paths.synthetic(self.home / "synthetic")
                build_fake_home(fake, claude_identity=str(uuid.uuid4()), claude_org=str(uuid.uuid4()),
                                codex_identity=str(uuid.uuid4()))
                self.adapter = Codex(fake, ctx.procs)
                return
            self.rpc = RPC(ctx.codex.command(), self.home, procs=ctx.procs, grace=ctx.timings.helper_refresh_grace)
            method = "chatgptDeviceCode" if device else "chatgpt"
            response = self.rpc.call("account/login/start", {"type": method})
            if not isinstance(response, dict):
                raise DeckError("Codex could not start sign-in. Try again.", "codex")
            self.url = response.get("verificationUrl" if device else "authUrl")
            self.user_code = response.get("userCode") if device else None
            self.login_id = response.get("loginId")
            if (response.get("type", method) != method or not _sign_in_page(self.url)
                    or device and (not isinstance(self.user_code, str) or not self.user_code.strip())
                    or self.login_id is not None and (not isinstance(self.login_id, str) or not self.login_id)):
                raise DeckError("Codex did not return a sign-in page. Try again.", "codex")
        except BaseException:
            self.close()
            raise

    def ready(self):
        try:
            return bool(fingerprint(self.adapter.current()))
        except DeckError:
            return False

    def stop(self):
        if self.rpc is not None and not self.stopped:
            self.rpc.close()
        self.stopped = True

    def save(self):
        """Stores the sign-in made in the helper's home, once. Its helper ends first, so the file read here is final.
        On a linked Mac the link places it (SPEC §6.5); what its window says then is returned, else None."""
        if self.saved is not None:
            return None
        # An early click must not close the helper that's still waiting on the browser.
        if not self.ready():
            raise DeckError("Finish signing in with ChatGPT, then try again. Your sign-in page is still open.", "busy")
        self.stop()
        profile = self.adapter.current()
        if not fingerprint(profile):
            raise DeckError("Codex did not finish signing in. Try again.", "login_needed")
        info = self.adapter.identity(profile)
        link = placing_link(getattr(self.ctx.engine, "link", None))
        if link is not None:
            answer = link.deliver("codex", profile, discard=lambda: setattr(self, "saved", info["identity"]))
            return answer.get("message")
        row = self.ctx.engine.store.find("codex", info["identity"])
        if row is not None and moving(self.ctx.engine, row["id"]):
            raise DeckError(ON_THE_MOVE, "busy")
        key = self.ctx.accounts.save("codex", profile, info, source="login", owner="v2")
        self.saved = info["identity"]
        NewLogin.remember(self.ctx, key, profile)
        return None

    def close(self):
        if self.closed:
            return
        self.stop()
        # Preserve any completed sign-in before deleting a helper home, even on cancel/shutdown.
        auth = self.adapter.codex_home / "auth.json"
        if auth.exists() and self.saved is None:
            try:
                self.save()
            except Exception:
                self.ctx.vault.quarantine("codex-login", auth.read_bytes())
        facts_mac.remove_work_directory(self.home, Path(self.ctx.paths.data_dir) / "work")
        self.closed = True
