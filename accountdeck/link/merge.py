"""What becomes of a Linked Mac's own sign-ins (SPEC §7.4): those it had when it was linked, and those made there later.

Each one either goes to the Main Mac ("coming": a give back of reason "own"), or is put away for RETIRED_DAYS because
the Main Mac, or another Mac known to be there, has a healthy one ("retired": Moves.retire). One without a working login
asks for a sign-in ("signin"). Both rules wait until no session has used the sign-in here for OWN_SETTLE.

Those it had when it was linked are the merge plan: nothing of it happens before the owner has confirmed it, on the new
Mac and only there. How far the plan is stands in link_meta's `merge`: {"state": "waiting" | "ready" | "running" |
"done", "outcomes": {<account_ref>: <outcome>}}, and once it is done `at`, when. The plan's accounts are this Mac's own
sign-ins that are not merged yet. Those it had when it was linked are `unmerged` (P7). Until the owner first confirms,
one made here by hand joins them, with a link row or none yet. From then on only those the confirm named: one leaves
the plan when it is put away (`retired`) or given back (the Main Mac holds it), or when this Mac keeps it as its own
(`signin`: `adopted`, and its outcome goes). A `coming` one that the Main Mac declined is back in this Mac's vault,
`adopted` (§6.2), and is tried again after the pause `Moves.rest` gives it.

Every other sign-in this Mac holds as its own (`adopted`, and not the plan's) goes by the two rules without asking
anybody: one made here by hand since the plan was confirmed, which the moves adopt; a plan's `signin` once Sign In Again
gave it a working login; a declined delivery. They are judged against the current deck, where the Main Mac is always
known to be there and another Mac when the deck's `macs[].there` is true; the alert and the notice `by_hand` say what
will happen. One without a working login here waits for Sign In Again; once such a Mac has the account, rule 1 ends it
at once and says nothing, as nobody signed in here. Nothing that came with a copied Mac is ever one of them, nor of the
plan (keyring.came_along).

`rows`, `by_hand` and `confirm` run on the caller's thread. `step` runs once per engine tick: it counts the time
without a session there, and puts the rest on the moves' thread (Moves.queue) as one job, as a give back or a retire can
take minutes: one account per tick, the plan's first. The merge drives each try itself, so the moves' own `back` is not
left set for it (Moves._returns would go without OWN_SETTLE and without the check of K4). Nothing here sends a note: a
step that changes what the ctl says calls `send_soon()`.
"""
from __future__ import annotations

import sqlite3
import threading
import weakref

from .. import diagnostics
from ..core import DeckError, is_frozen
from ..switching import STALE_PLAN_MESSAGE
from . import protocol, words
from .keyring import came_along

STATES = ("waiting", "ready", "running", "done")
OUTCOMES = ("retired", "coming", "signin")
HOLDS = ("held", "lent", "kept", "adopted")     # a deck status whose holder has the sign-in (Moves._healthy_elsewhere)
DONE_KEEP = 600.0                               # K5: the key `merge` goes this long after `done`
RETRY = 60.0                                    # awake seconds before an account whose step had to wait is tried again
MAIN = "the Main Mac"                           # the Main Mac's name while the link doesn't know it


class _Ticks:
    """What one LinkService's merge knows since its start: the awake seconds since a session last used each sign-in
    here (`idle`, §7.4 OWN_SETTLE, counted as `idle_s` is in §6.10), which of them a session used (`used`), the
    accounts whose step had to wait, and until when (`paused`), those whose alert `by_hand` went (`told`), the step of
    each that the log had last (`logged`), and whether a job of the merge is queued."""

    def __init__(self):
        self.lock = threading.Lock()
        self.idle, self.used, self.paused, self.told, self.logged = {}, set(), {}, set(), {}
        self.ticked, self.queued = None, False


_TICKS, _TICKS_LOCK = weakref.WeakKeyDictionary(), threading.Lock()


def _ticks(service):
    with _TICKS_LOCK:
        found = _TICKS.get(service)
        if found is None:
            found = _TICKS[service] = _Ticks()
        return found


# ---- K1: the plan ----

def rows(service, deck: dict) -> list[dict]:
    """The plan against the newest fresh deck, one row per account not merged yet: {"account", "label", "provider",
    "outcome", "text", "waits", "changed"} (§8.1). Changes nothing, and never raises: the state asks for it all the
    time. `changed`: the owner confirmed the plan with another outcome for it, or without it, and confirms again (K4)."""
    try:
        store = service.store
        merge = store.meta("merge")
        if store.role() != "linked" or not isinstance(merge, dict) or not isinstance(deck, dict):
            return []
        main, ticks = service.main_name() or MAIN, _ticks(service)
        return [_row(service, deck, row, merge, main, ticks) for row, _link in _plan(service, merge)]
    except Exception as exc:        # noqa: BLE001 - a plan that can't be worked out shows no row, and the state goes on
        diagnostics.log_exception("link.merge_rows_failed", exc)
        return []


def _row(service, deck, row, merge, main, ticks):
    provider, identity = row["provider"], row["identity"]
    ref = protocol.account_ref(provider, identity)
    entry, confirmed = _entry(deck, ref), (merge.get("outcomes") or {}).get(ref)
    if confirmed is not None and _under_way(service, row):
        outcome, waits = confirmed, None        # its move is on its way
    else:
        outcome, waits = _judge(service, deck, row)
    if waits is None and outcome != "signin" and _in_session(ticks, (provider, identity)):
        waits = "session"
    # A usable row here is this Mac's own account in the state; a frozen one isn't, and the deck's own entry stands
    # for it, if any (deck.state_ids).
    label = _label(entry, row)
    # A row the Main Mac never had waits there for the owner (§6.5), unless its `accept_new` is off.
    text = words.merge_row(outcome, label, provider, main, waits=waits, works=_works(row),
                           accept=outcome == "coming" and entry is None and deck.get("accept_new") is not False)
    return {"account": (entry or {}).get("id") if is_frozen(row) else row["id"], "label": label,
            "provider": provider, "outcome": outcome, "text": text, "waits": waits is not None,
            "changed": _asked(merge) and confirmed != outcome}


def _plan(service, merge):
    """[(row, link)], in the order of this Mac's account rows: the accounts the plan is about (see the top). `link` is
    None for one made here by hand before the first confirm that has no link row yet. One the owner confirmed stays the
    plan's while a move of it is open, whatever its link row says meanwhile: a restore writes that row from the ledger
    item, naming the receiver of a give it offers again (§6.11 step 4), and the plan waits for the answer (REVIEW-CODE-2
    R2-3). Empty once the plan is done. Never one that the ledger item names `held` here by a move of another Mac while
    the folder doesn't know that take (`Moves.taken_here`): the item decides it, not the plan (§0A A43 point 4)."""
    store = service.store
    if not isinstance(merge, dict) or merge.get("state") == "done":
        return []
    me, outcomes, asked = store.meta("mac"), merge.get("outcomes") or {}, _asked(merge)
    links, taken = {(one["provider"], one["identity"]): one for one in store.accounts()}, service.moves_say(
        "taken_here", {})
    found = []
    for row in service.engine.store.accounts():
        who = row["provider"], row["identity"]
        if row["provider"] not in protocol.LINK_PROVIDERS or came_along(row) or who in taken:
            continue
        link = links.get(who)
        if link is None:
            if not asked and not is_frozen(row):
                found.append((row, None))
        elif link["holder"] == me and (link["status"] == "unmerged" or link["status"] == "adopted" and (
                not asked or protocol.account_ref(*who) in outcomes)) or (
                protocol.account_ref(*who) in outcomes and store.open_move(*who) is not None):
            found.append((row, link))
    return found


def _asked(merge):
    """The owner has confirmed this plan once: from then on it is only about what they confirmed."""
    return bool(merge.get("outcomes")) or merge.get("state") in ("running", "done")


def _judge(service, deck, row):
    """(outcome, waits) of one of this Mac's own sign-ins by the two rules of §7.4 against `deck`. `waits` is "mac"
    while a Mac that has a healthy one isn't known to be there yet (`link.sure` null), or a move of the account is open
    there: then the row waits, as one that will be put away. A silent one (`sure` false) doesn't count (§0A A8): the
    sign-in here may be the only working copy, and goes to the Main Mac. None, else."""
    entry = _entry(deck, protocol.account_ref(row["provider"], row["identity"])) or {}
    link = entry.get("link") or {}
    if link.get("status") in ("moving", "unknown"):
        return "retired", "mac"
    if _healthy(entry, service.store.meta("mac")) and link.get("sure") is not False:
        return "retired", None if link.get("sure") is True else "mac"
    return ("coming" if _works(row) else "signin"), None


def _healthy(entry, me):
    """Rule 1's "healthy": another Mac holds the account, and its sign-in works: health `ok`, a credential that isn't
    `reauth_required`, not dead, and not refused (§0A A29 point 1: a refused look is no working copy)."""
    link = entry.get("link") or {}
    return link.get("holder") not in (None, me) and link.get("status") in HOLDS and not link.get("dead") and not (
        link.get("refused")) and entry.get("health", "ok") == "ok" and (
        (entry.get("credential") or {}).get("state") != "reauth_required")


def _works(row):
    """This Mac's own sign-in works, as far as it knows (Moves._works). A refused look isn't the provider's word."""
    return not is_frozen(row) and row["credential_state"] != "reauth_required" and (
        row["flags"].get("health", "ok") != "needs_signin")


def _entry(deck, ref):
    return next((one for one in deck.get("accounts") or () if (one.get("link") or {}).get("ref") == ref), None)


def _under_way(service, row):
    """A move of the account is open here, or its row is frozen meanwhile: the move goes on as it was confirmed."""
    return is_frozen(row) or service.store.open_move(row["provider"], row["identity"]) is not None


def _in_session(ticks, who):
    """A session uses the sign-in here, or did less than OWN_SETTLE ago, as far as this start has seen."""
    with ticks.lock:
        return who in ticks.used and ticks.idle.get(who, 0.0) < protocol.OWN_SETTLE


def _label(entry, row):
    """The account's name as this Mac shows it: the deck's label when the deck lists it (deck.merge_deck)."""
    return (entry or {}).get("label") or row["label"] or words.APPS[row["provider"]]


# ---- later: the sign-ins that aren't the plan's ----

def by_hand(service, deck: dict) -> list[dict]:
    """The notices `by_hand` (§8.1): one for each sign-in that isn't the plan's while it waits to be put away or to go
    to the Main Mac, {"provider", "account", "label", "main", "outcome"} as words.notice takes them. `main`: the Mac
    that has the account, for one that is put away. None once this Mac leaves the link (`_links`): what U4 has just
    brought back stays here (two-Macs re-check R5). Changes nothing, and never raises: the state asks for it all the
    time."""
    try:
        store = service.store
        if not _links(store) or not isinstance(deck, dict):
            return []
        found = []
        for row, _link in _later(service, store.meta("merge")):
            outcome, waits, mac = _judge_later(service, deck, row)
            if waits is None and outcome != "signin" and _works(row) and not _under_way(service, row):
                found.append({"provider": row["provider"], "account": row["id"], "outcome": outcome, "main": mac,
                              "label": _label(_entry(deck, protocol.account_ref(row["provider"], row["identity"])),
                                              row)})
        return found
    except Exception as exc:        # noqa: BLE001 - one that can't be worked out shows no notice, and the state goes on
        diagnostics.log_exception("link.merge_by_hand_failed", exc)
        return []


def _later(service, merge):
    """[(row, link)], in the order of this Mac's account rows: each usable one this Mac holds as its own (`adopted`)
    that isn't the plan's. Empty while the plan was never confirmed: such a sign-in joins it."""
    store = service.store
    plan = merge if isinstance(merge, dict) and merge.get("state") in STATES else None
    if plan is not None and not _asked(plan):
        return []
    me, outcomes = store.meta("mac"), (plan or {}).get("outcomes") or {}
    done = plan is None or plan["state"] == "done"
    links = {(one["provider"], one["identity"]): one for one in store.accounts()}
    found = []
    for row in service.engine.store.accounts():
        who = row["provider"], row["identity"]
        link = links.get(who)
        if link is None or row["provider"] not in protocol.LINK_PROVIDERS or is_frozen(row) or came_along(row):
            continue
        if link["holder"] == me and link["status"] == "adopted" and (
                done or protocol.account_ref(*who) not in outcomes):
            found.append((row, link))
    return found


def _judge_later(service, deck, row):
    """(outcome, waits, mac) of a sign-in that isn't the plan's, by the two rules against `deck`, with no owner to ask
    (§7.4, "Later"). Rule 1 when the Main Mac has a healthy one, or another Mac whose `macs[].there` is true. While
    that is null, or a move of the account is open, it waits ("mac"). Otherwise rule 2, which loses nothing, for one
    that works here; one that doesn't waits for Sign In Again (`signin`). One the deck doesn't list isn't known to be
    there. `mac`: the name of the Mac that has it for rule 1, else the Main Mac's.

    Rule 1 holds also for a row without a working login here (a plan's `signin`, or what §0A A31 point 2 leaves) once
    another Mac has the account: then nothing here is kept, and the row is ended at once and said nowhere, as nobody
    signed in here (`_later_turn`)."""
    store, main = service.store, service.main_name() or MAIN
    entry = _entry(deck, protocol.account_ref(row["provider"], row["identity"])) or {}
    link = entry.get("link") or {}
    if link.get("status") in ("moving", "unknown"):
        return "retired", "mac", main
    if _healthy(entry, store.meta("mac")):
        if link["holder"] == store.meta("main"):
            return "retired", None, main
        mac = next((one for one in deck.get("macs") or ()
                    if isinstance(one, dict) and one.get("mac") == link["holder"]), None)
        if mac is not None and mac.get("there") is not False:
            return "retired", None if mac.get("there") is True else "mac", mac.get("name") or main
    return ("coming" if _works(row) else "signin"), None, main


def _decides(service, row, link):
    """The later rules decide this one now: no move of it is open, and nobody asked for its give back, the owner, a swap
    or the Main Mac (`back`, `recall`): then it is the moves' own."""
    return not _under_way(service, row) and link["back"] in (None, "own", "retire") and link["recall"] is None


def _ends(service, row, link):
    """Rule 1 ends this later one at once: it has no working login here, and a Mac known to be there has a healthy
    one. Only then has the job anything to do for one that doesn't work here."""
    if _works(row) or not isinstance(service.deck, dict) or not _decides(service, row, link):
        return False
    outcome, waits, _mac = _judge_later(service, service.deck, row)
    return outcome == "retired" and waits is None


# ---- K3: the owner confirms ----

def confirm(service, rows: list[dict]) -> None:
    """The owner confirmed `rows`, the plan as `rows` gave it (K3). One transaction: `merge` runs with an outcome for
    each account, each one that goes to the Main Mac becomes `adopted`, held here, at LinkStore.next_epoch(), which is
    written beside its sign-in first (§6.1), and `ledger` goes up by one. Then the ledger item and the barrier. One made
    by hand that has no link row yet gets one: `adopted` as above, else `unmerged` as at P7. `stale_plan` when no plan
    waits for the owner, or `rows` isn't the plan any more; a move of the plan that is on its way keeps its outcome."""
    store, moves = service.store, service.moves
    merge = store.meta("merge")
    if store.role() != "linked" or not isinstance(merge, dict) or merge.get("state") not in ("waiting", "ready") or (
            not isinstance(service.deck, dict)):
        raise DeckError(STALE_PLAN_MESSAGE, "stale_plan")
    me, before, left = store.meta("mac"), merge.get("outcomes") or {}, list(rows or ())
    outcomes, chosen = {}, []
    for row, link in _plan(service, merge):
        ref = protocol.account_ref(row["provider"], row["identity"])
        shown = (_entry(service.deck, ref) or {}).get("id") if is_frozen(row) else row["id"]
        match = [one for one in left if isinstance(one, dict) and one.get("provider") == row["provider"]
                 and one.get("account") == shown]
        if ref in before and _under_way(service, row):
            outcomes[ref] = before[ref]
            left = [one for one in left if one not in match[:1]]
            continue
        if len(match) != 1 or match[0].get("outcome") not in OUTCOMES:
            raise DeckError(STALE_PLAN_MESSAGE, "stale_plan")
        left.remove(match[0])
        outcomes[ref] = match[0]["outcome"]
        chosen.append((row, link, outcomes[ref]))
    if left:
        raise DeckError(STALE_PLAN_MESSAGE, "stale_plan")
    epochs = {}
    for row, link, outcome in chosen:
        if outcome == "coming" and (link is None or link["status"] != "adopted"):
            epochs[row["id"]] = store.next_epoch()
            moves.set_epoch(row, epochs[row["id"]])
    with store.transaction():
        for row, link, _outcome in chosen:
            if row["id"] in epochs:
                store.set_account(row["provider"], row["identity"], holder=me, status="adopted",
                                  epoch=epochs[row["id"]])
            elif link is None:
                store.set_account(row["provider"], row["identity"], holder=me, status="unmerged", epoch=0)
        store.set_meta(merge={"state": "running", "outcomes": outcomes})
        store.bump_ledger()
    _raise(service)
    diagnostics.log("link.merge_confirmed", **{outcome: sum(one == outcome for one in outcomes.values())
                                               for outcome in OUTCOMES})
    _changed(service)


# ---- K4, K5: one account at a time ----

def step(service, now: float, machine=None) -> None:
    """The merge's next step, once per engine tick (K1, K4, K5, and the sign-ins that aren't the plan's). `waiting`
    becomes `ready` with the first fresh deck. While the plan runs, the first account that may go now goes, and only
    that one: its outcome is worked out again from the current deck. The same as confirmed: it goes as soon as no
    session uses the sign-in here, and none has for OWN_SETTLE. Another one: nothing more goes, and the plan waits for
    the owner again (`ready`), or until each outcome is the confirmed one again. With no account left: `done`,
    "Linked.", and the key goes DONE_KEEP later. When no account of the plan went, one that isn't the plan's may
    (`_later_turn`). `now` is the tick's time, `machine` its observation of the processes (§6.10): without one no time
    without a session is counted, so nothing goes. Nothing goes either once this Mac leaves its link (`_links`)."""
    try:
        store = service.store
        if not _links(store):
            return
        merge = store.meta("merge")
        if not isinstance(merge, dict) or merge.get("state") not in STATES:
            merge = _open(service)
        elif merge["state"] == "done":
            merge = _close(service, merge, now)
        # One without a working login has no clock, and a turn only when rule 1 ends it (`_ends`): once Sign In Again
        # gives it one, it has OWN_SETTLE as any other.
        ticks, later = _ticks(service), _later(service, merge)
        working = [(row, link) for row, link in later if _works(row)]
        _count(service, machine, [*_plan(service, merge), *working], ticks)
        _forget(service, ticks)
        if merge is not None and merge["state"] == "waiting" and service.deck is not None and service.fresh(
                store.meta("main")):
            _write(service, {**merge, "state": "ready"})
        elif merge is not None and merge["state"] == "ready" and _asked(merge) and isinstance(service.deck, dict) and (
                not any(row["changed"] for row in rows(service, service.deck))):
            _write(service, {**merge, "state": "running"})      # nothing is different any more: it goes on as confirmed
        elif working or merge is not None and merge["state"] == "running" or any(
                _ends(service, row, link) for row, link in later):
            with ticks.lock:
                if ticks.queued:
                    return
                ticks.queued = True             # before: inline, the job runs inside `add` and clears it
            try:
                service.moves.queue.add(lambda _tell: _turn(service, ticks))
            except BaseException:               # not queued (no thread could start, say): the next tick tries again
                with ticks.lock:
                    ticks.queued = False
                raise
    except (DeckError, OSError, sqlite3.Error) as exc:
        diagnostics.log("link.merge_waits", lvl="warning", code=getattr(exc, "code", None),
                        error_type=type(exc).__name__)


def _links(store):
    """This Mac is a Linked one and stays it. Once it leaves (U1), its own sign-ins stay here, also one that U4 has just
    brought back (§6.8, §0A A54 point 1)."""
    return store.role() == "linked" and store.meta("status") not in ("unlinking", "leaving")


def _open(service):
    """A Linked Mac with `unmerged` sign-ins and no plan: K1 begins. (P7 is to write it, beside those rows.) The plan
    as it is then, or None."""
    store = service.store
    me = store.meta("mac")
    if any(link["holder"] == me and link["status"] == "unmerged" for link in store.accounts()):
        _write(service, {"state": "waiting", "outcomes": {}})
        return store.meta("merge")
    return None


def _close(service, merge, now):
    """K5: the key goes DONE_KEEP after `done`; one whose clock jumped by that much goes too. The plan as it is then,
    or None."""
    at = merge.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        merge = {**merge, "at": now}
        _write(service, merge)
    elif abs(now - at) >= DONE_KEEP:
        _write(service, None)
        return None
    return merge


def _forget(service, ticks):
    """`told` keeps only the accounts this Mac still holds as its own: one that went is told again when a new sign-in
    of it is made here; one that was declined and is back is not."""
    store = service.store
    me = store.meta("mac")
    held = {(one["provider"], one["identity"]) for one in store.accounts()
            if one["holder"] == me and one["status"] == "adopted"}
    with ticks.lock:
        ticks.told &= held


def _count(service, machine, accounts, ticks):
    """OWN_SETTLE's clock for `accounts`, [(row, link)]: each tick adds the awake time since the last one, at most
    IDLE_STEP_MAX, and nothing for a sleep (real_monotonic stands still); a session sets it to 0. An account that isn't
    the one its app uses here counts as unused. Nothing is added when nobody could look at the processes, and a start
    begins at 0: nobody knows what ran before. One that leaves `accounts` starts at 0 again when it comes back."""
    engine = service.engine
    looked, used = machine is not None and bool(getattr(machine, "taken", None)), {}
    if looked:
        for row, _link in accounts:
            provider, identity = row["provider"], row["identity"]
            if provider not in used and engine.active_identity.get(provider) == identity:
                used[provider] = identity if service.moves.in_use(provider, machine) else None
    now = engine.real_monotonic()
    with ticks.lock:
        step = 0.0 if ticks.ticked is None else min(max(now - ticks.ticked, 0.0), protocol.IDLE_STEP_MAX)
        ticks.ticked = now
        mine = {(row["provider"], row["identity"]) for row, _link in accounts}
        for who in set(ticks.idle) - mine:
            ticks.idle.pop(who, None)
            ticks.used.discard(who)
            ticks.paused.pop(who, None)
        if not looked:
            return
        for who in mine:
            if used.get(who[0]) == who[1]:
                ticks.idle[who] = 0.0
                ticks.used.add(who)
            else:
                ticks.idle[who] = ticks.idle.get(who, 0.0) + step


def _turn(service, ticks):
    """One turn on the moves' thread: K4 and K5, and when they took no step, the sign-ins that aren't the plan's."""
    with ticks.lock:
        ticks.queued = False
    store = service.store
    if not _links(store):
        return
    merge = store.meta("merge")
    merge = merge if isinstance(merge, dict) and merge.get("state") in STATES else None
    if merge is not None and merge["state"] == "running" and _plan_turn(service, merge, ticks):
        return
    _later_turn(service, merge, ticks)


def _plan_turn(service, merge, ticks):
    """K4 and K5. True when the turn took its step, or ends here."""
    plan, outcomes = _plan(service, merge), merge.get("outcomes") or {}
    if not plan:
        _write(service, {**merge, "state": "done", "at": service.engine.clock()})
        service.engine.store.event("link", words.LINKED)
        diagnostics.log("link.merged")
        return True
    current = None
    for row, _link in plan:
        ref = protocol.account_ref(row["provider"], row["identity"])
        confirmed = outcomes.get(ref)
        if confirmed is None:                   # an account the owner wasn't asked about: they are asked again
            _again(service, merge, None)
            return True
        if _under_way(service, row) or not _due(service, row, confirmed, ticks):
            continue
        if current is None:
            current = service.deck_is_current()
        if not current:
            return True                         # asking made this Mac watch: the Main Mac answers its next ctl at once
        outcome, waits = _judge(service, service.deck, row)
        if outcome != confirmed:
            _again(service, merge, outcome)
            return True
        if waits is None:
            _go(service, row, outcome, ticks)
            return True
    return False


def _later_turn(service, merge, ticks):
    """The two rules for the sign-ins that aren't the plan's, with nobody asked (§7.4, "Later"). Each one is told once
    (`by_hand`) as soon as its outcome is known; the first that may go now goes, judged again against the current deck.
    One whose give back was asked for, by the owner, a swap or the Main Mac (`back`, `recall`), is the moves' own. One
    without a working login here waits for Sign In Again, unless rule 1 ends it: then it goes at once, and nothing is
    told, as nobody signed in here."""
    if not isinstance(service.deck, dict):
        return
    current = None
    for row, link in _later(service, merge):
        if not _decides(service, row, link):
            continue
        outcome, waits, mac = _judge_later(service, service.deck, row)
        if waits is not None or outcome == "signin":
            continue
        works = _works(row)
        if works:
            _tell(service, row, outcome, mac, ticks)
        if not _due(service, row, outcome, ticks, settle=works):
            continue
        if current is None:
            current = service.deck_is_current()
        if not current:
            return
        row = service.engine.store.account(row["id"])     # as it is now: Sign In Again may have saved one meanwhile
        if row is None or is_frozen(row) or _works(row) != works:
            continue
        outcome, waits, _mac = _judge_later(service, service.deck, row)
        if waits is None and outcome != "signin" and _due(service, row, outcome, ticks, settle=works):
            _go(service, row, outcome, ticks)
            return


def _tell(service, row, outcome, mac, ticks):
    """The alert `by_hand`, once for each sign-in (§8.3): what becomes of it, through the service (§11). What fails is
    only logged: the step goes on."""
    who = row["provider"], row["identity"]
    with ticks.lock:
        if who in ticks.told:
            return
        ticks.told.add(who)
    label = _label(_entry(service.deck, protocol.account_ref(*who)), row)
    try:
        service.alert("by_hand", account=row["id"], provider=row["provider"], label=label, main=mac, me=service.name(),
                      outcome=outcome)
    except Exception as exc:                # noqa: BLE001 - whatever the alert engine does, the merge goes on
        diagnostics.log("link.alert_failed", window="by_hand", error=type(exc).__name__)


def _due(service, row, outcome, ticks, *, settle=True):
    """Whether this account may go now, as far as this Mac can tell without the deck. Not before its pause after a step
    that had to wait. Both rules wait for OWN_SETTLE without a session, and a sign-in that Claude put on hold stays
    until it is healthy again. One that goes to the Main Mac waits as §6.2 says after a "declined" (`Moves.rest`:
    `capacity`, `unusable`, `busy`...), and never goes by itself while a look at it was refused (§0A A29 point 1).
    `settle` False: a later one without a working login here, which rule 1 ends, waits for its pause alone. No session
    can start with a login here that doesn't work, and the retire's own T1 holds back one that the app is on."""
    provider, identity = who = row["provider"], row["identity"]
    with ticks.lock:
        if ticks.paused.get(who, float("-inf")) > service.engine.real_monotonic():
            return False
        settled = not settle or ticks.idle.get(who, 0.0) >= protocol.OWN_SETTLE
    if outcome == "signin":
        return True                             # nothing leaves this Mac
    if not settled or row["flags"].get("health") == "on_hold":
        return False
    if outcome == "coming":
        moves = service.moves
        if provider == "codex" and row["flags"].get("refused") is not None:
            return False
        return not moves.rest(row)
    return True


def _go(service, row, outcome, ticks):
    """The step of one account: put away (§6.14), given back with reason `own` (§6.4), or kept here (`signin`). One that
    has to wait is tried again RETRY later, so that it holds up no other account."""
    provider, identity = row["provider"], row["identity"]
    store, moves = service.store, service.moves
    if outcome == "signin":
        _keep(service, row)
        answer = {"kept": row["id"]}
    elif outcome == "retired":
        answer = moves.retire(provider, identity)
    else:
        answer = moves.give_back(provider, identity, reason="own")
        if "move" not in answer and (store.account(provider, identity) or {}).get("back") == "own":
            store.set_account(provider, identity, back=None)        # the plan tries again, not Moves._returns
    if "waiting" in answer or "refused" in answer:
        with ticks.lock:
            ticks.paused[(provider, identity)] = service.engine.real_monotonic() + RETRY
    step = outcome, next(iter(answer), None)
    with ticks.lock:
        again, ticks.logged[provider, identity] = ticks.logged.get((provider, identity)) == step, step
    if not again:       # one that waits for an app says the same each RETRY, for days
        diagnostics.log("link.merge_step", provider=provider, acct=diagnostics.account_ref(row["id"]), outcome=step[0],
                        answer=step[1])


def _keep(service, row):
    """`signin`: neither put away nor sent. This Mac keeps the account as its own, `adopted` at next_epoch(), which is
    written beside its sign-in first (§6.1); it asks for a sign-in, and Sign In Again saves the new one here (§6.5). Its
    outcome goes in the same transaction: it is merged."""
    store, provider, identity = service.store, row["provider"], row["identity"]
    ref, epoch = protocol.account_ref(provider, identity), store.next_epoch()
    service.moves.set_epoch(row, epoch)
    with store.transaction():
        merge = store.meta("merge")
        store.set_account(provider, identity, holder=store.meta("mac"), status="adopted", epoch=epoch)
        store.set_meta(merge={**merge, "outcomes": {
            one: outcome for one, outcome in (merge.get("outcomes") or {}).items() if one != ref}})
        store.bump_ledger()
    _raise(service)
    _changed(service)


def _again(service, merge, outcome):
    """K4: an outcome is not the one the owner confirmed any more. Nothing more goes until they confirm again (K2); the
    row shows its new outcome, with `changed`."""
    _write(service, {**merge, "state": "ready"})
    diagnostics.log("link.merge_changed", outcome=outcome)


# ---- small things ----

def _write(service, merge):
    """`merge` as it is now, or None to delete it. The ctl says whether a plan waits for the owner (`review`)."""
    service.store.set_meta(merge=merge)
    _changed(service)


def _changed(service):
    service.send_soon()
    service.engine.bump()


def _raise(service):
    """The ledger item after the step's commit, then the barrier: through the service, never Keyring.record alone (§0A
    A27 point 2). A keychain that can't be written holds back every note until it can (Moves._pass); the step stands."""
    try:
        service.raise_ledger()
    except (DeckError, OSError) as exc:
        diagnostics.log("link.ledger_waits", lvl="warning", code=getattr(exc, "code", None))
