"""The link's shared vocabulary (SPEC §4.3-4.8, §5.4, §6.1-6.2): versions, slots, the payloads notes carry and their
checks, move kinds, states and reasons, and the timing constants. Pure data and checks: no I/O and no clock, so every
part of the link (crypto, carriers, moves, the service) and the contract can import it.

Payloads stay plain dicts: they are JSON on the wire, and a note is processed whole or not at all (§4.3), so `check`
is the one gate between an opened note and the code that acts on it. Unknown keys are ignored (a newer build may add
some); a missing required key, a wrong type or an unknown value drops the note.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import math
import re

from ..core import OWNERS

# ---- versions and the note's layout (§4.3, §4.8) ----
MAGIC = b"AD2N"
WIRE_VERSION = 1                 # byte 4 of every note; changes only with the layout
PV_MIN, PV_MAX = 1, 1            # the protocol versions this build speaks
SLOTS = ("ctl", "deck", "join", "welcome")
SLOT_NUMBERS = {"ctl": 1, "deck": 2, "join": 3, "welcome": 4}
SLOT_NAMES = {number: name for name, number in SLOT_NUMBERS.items()}
FLAG_ZLIB = 0x01                 # byte 6, bit 0: the payload is zlib-compressed (level 6, only when that is smaller)
AAD_SIZE = 64                    # bytes 0-63 (magic to seq) are the AEAD's associated data
HEADER_SIZE = 80                 # ... then the nonce (12) and the ciphertext length (4)
NONCE_SIZE = 12
SIGNATURE_SIZE = 64
NOTE_MAX = 262_144               # a whole note; the relay refuses larger bodies with 413
PAYLOAD_MAX = 2 * 1024 * 1024    # a payload after decompression; more is refused (a zlib bomb)

# ---- ids ----
HEX32 = re.compile(r"[0-9a-f]{32}")             # group, Mac and move ids (16 random bytes)
HEX16 = re.compile(r"[0-9a-f]{16}")             # one-time key, request and invite ids (8 random bytes)
INVITE_MEMBER = re.compile(r"invite-[0-9a-f]{16}")      # a joining Mac's relay member, until it is a peer
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
INVITE_PREFIX = "AD2LINK1-"      # an invite's text starts so; it is a secret, never in the state or a log (§4.6)
INVITE_TEXT = re.compile(r"AD2LINK1-[0-9A-Z]{20,}")     # what diagnostics redacts as <invite>
CODE = re.compile(r"[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}")    # the pairing code as shown: Crockford base32

# ---- roles, statuses and apps ----
ROLES = ("standalone", "main", "linked")        # LinkService.role, state.link.role
PEER_ROLES = ("main", "linked")                 # link_meta.role, link_peers.role
STATUSES = ("active", "reconcile", "unlinking", "removed")      # link_meta.status
# The apps whose sign-ins move; Claude Desktop and Antigravity stay on each Mac.
LINK_PROVIDERS = ("claude_cli", "codex")
# link_accounts.status: held here or by the holder named; lent out; in a move; a move without an answer; held by
# nobody (Sign In Again); kept by a Linked Mac after it was unlinked; a Linked Mac's own sign-in it keeps after a merge.
ACCOUNT_STATUSES = ("held", "lent", "moving", "unknown", "signin", "kept", "adopted")
CARRIER_KINDS = ("relay", "folder", "memory")
META_KEYS = ("group", "role", "mac", "name", "main", "carrier", "status", "ledger", "seq_block", "created")

# ---- moves (§6.1, §6.2) ----
MOVE_KINDS = ("lend", "return", "deliver")
SIDES = ("giver", "receiver")
OUTCOMES = ("took", "declined")
MOVE_REASONS = ("stale_epoch", "capacity", "held_elsewhere", "busy", "not_linked", "unreadable", "version", "aborted",
                "removed", "forgotten")
# The states a move is written in first, and where each open state may go. A receiver writes a move it refuses
# straight as "declined"; it goes from "taking" to "declined" only when no record with the move's fingerprint exists.
FIRST_STATES = {"giver": ("freezing",), "receiver": ("taking", "declined")}
NEXT_STATES = {("giver", "freezing"): ("sent", "aborted"),
               ("giver", "sent"): ("took", "returned", "forgotten"),
               ("receiver", "taking"): ("took", "declined")}
OPEN_STATES = frozenset({"freezing", "sent", "taking"})
CLOSED_STATES = frozenset({"took", "returned", "aborted", "forgotten", "declined"})
MOVE_STATES = ("freezing", "sent", "taking", "took", "returned", "aborted", "forgotten", "declined")

# ---- timing (§5.4 as amended by §0 D3 and D4; seconds unless named otherwise) ----
WATCH_HOLD = 45.0                # a Linked Mac watches this long after its page polled visible or its menu opened...
WATCH_INPUT = 600.0              # ... if its keyboard or mouse was used this recently (§4.13: the free plan)
PRESENCE_EVERY = 20.0            # a watching Linked Mac re-sends its ctl
ACTIVE_EVERY = 60.0              # D3: a Linked Mac whose user is active re-sends its ctl, so the Mac in use is known
ACTIVE_HOLD = 300.0              # how long after the last input a Mac's user counts as active
WAIT = 25.0                      # the long-poll wait (the relay clamps it to 0..25)
LINKED_IDLE_POLL = 60.0          # a Linked Mac's fetch(wait=0) cadence when nobody looks and nothing is open
HEARTBEAT = 300.0                # a ctl (and from the Main Mac a deck) at least this often
DECK_GAP_HOT = 2.0               # at most one deck per 2 s while a Linked Mac watches...
DECK_GAP = 30.0                  # ... and per 30 s otherwise (D4), also how often a cold Main Mac checks its deck
ACTION_WAIT = 5.0                # how long a Linked Mac's POST waits for a remote action's result...
QUERY_WAIT = 8.0                 # ... and for a query's
QUERIES = ("switch-plan", "reset-plan", "history", "link-merge-plan")
REQUEST_TTL = 60.0               # a request leaves the Linked Mac's ctl and state
REQUEST_MEMORY = 600.0           # the Main Mac remembers a request id this long and never runs it twice (§5.3)
UNKNOWN_AFTER = 120.0            # a move without an answer shows as unknown
FORGET_AFTER = 86400.0           # Forget This Move is offered on a move unknown this long (§6.9)
BACKOFF_FIRST, BACKOFF_MAX = 2.0, 300.0          # after carrier errors, doubling; Retry-After wins
BUDGET = 20_000                  # carrier requests per Mac per UTC day before slow polling (§4.13)
SLOW_POLL = 60.0                 # over budget: one fetch(wait=0) a minute, no waits
FOLDER_POLL_BUSY, FOLDER_POLL_IDLE = 2.0, 15.0   # the folder carrier has no long-poll (§4.12)
HEARD_FOR = 150.0                # D3, §7.3: a Mac counts toward "the Mac in use" this long after its last note
REACHABLE_WITHIN = 60.0          # an automatic return starts only if the Main Mac was heard this recently (§6.4)
SWAP_SETTLE = 120.0              # a swap's old account goes back this long after the switch committed (§6.6)
UNLINK_WAIT = 120.0              # Unlink waits this long for every return to close (§6.8)
PLAN_TTL = 300.0                 # merge, remove and forget plans (§6.9, §7.4)
IDLE_STEP_MAX = 10.0             # a tick adds at most this to a borrowed account's idle time (§6.10)
IDLE_SAVE_EVERY = 60.0           # ... which is saved at most this often
LEND_LOGIN_MARGIN = 12 * 3600.0  # the Main Mac lends no account whose sign-in ends sooner (§7.2)
RESTORED_PEERS_WAIT = 7 * 86400.0    # a restored Main Mac waits for every peer heard this recently (§6.11)
ALERT_MAIN_UNHEARD = 86400.0     # a Linked Mac raises a `link` alert when the Main Mac is unheard this long...
ALERT_HOLDER_UNHEARD = 3 * 86400.0   # ... the Main Mac when a Linked Mac holding an account is (§8.3)
POLL_MS_LINKED, POLL_MS, POLL_MS_HIDDEN = 2_000, 10_000, 60_000    # the page's /api/state cadence (state.link.poll_ms)

# ---- limits ----
INVITE_TTL = 900.0               # an invite is good for 15 minutes and one join
CODE_TRIES = 5                   # wrong codes before the invite is burned
MAX_LINKED = 8                   # Linked Macs per Main Mac
MAX_OTKS = 4                     # one-time receive keys a Mac keeps
SEQ_BLOCK = 1_000_000            # note sequence numbers reserved at a time (§4.3)
DECIDED_DAYS = 400               # closed moves are kept this long: the "decided" set (§3.1)
RETURN_MINUTES = (10, 240)       # the setting link_return_minutes
DECK_ALERTS, DECK_EVENTS = 50, 12


class ProtocolError(ValueError):
    """A payload that does not follow §4.5: the note is dropped whole. `code` is what link.note_dropped logs
    ("payload", or "version" for a protocol version this build does not speak); `path` says where, for tests."""

    def __init__(self, message, path="payload", code="payload"):
        super().__init__(f"{path}: {message}")
        self.path, self.code = path, code


def common_version(mine, theirs):
    """The highest protocol version both [min, max] ranges hold, or None (§4.8: then no move starts, no deck is used
    and remote actions stop)."""
    low, high = max(mine[0], theirs[0]), min(mine[1], theirs[1])
    return high if low <= high else None


def base(*, mac, name, app):
    """The keys every payload starts with."""
    return {"pv": PV_MAX, "app": app, "mac": mac, "name": name}


def short_ref(kind, value):
    """How the state and the log name a Mac (kind "mac"), a move ("mv") or a request ("rq") without its id: the
    kind, "_" and 6 hex of a SHA-256 of the id (§4.9, §8.1)."""
    return f"{kind}_{hashlib.sha256(value.encode()).hexdigest()[:6]}"


# ---- payload shapes (§4.5, §4.7, §5.1) ----
# A rule is a kind name (below), a tuple of allowed values, a dict (an object: a key ending in "?" may be missing,
# which means its empty value) or a one-item list (a list of that rule). A kind ending in "?" also allows null.

def _b64(value, size=None):
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError, TypeError):
        return False
    return size is None or len(raw) == size


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


_KINDS = {
    "str": lambda v: isinstance(v, str) and v != "",
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 0,
    "num": _number,
    "bool": lambda v: isinstance(v, bool),
    "dict": lambda v: isinstance(v, dict),
    "hex32": lambda v: isinstance(v, str) and HEX32.fullmatch(v) is not None,
    "hex16": lambda v: isinstance(v, str) and HEX16.fullmatch(v) is not None,
    "sha256": lambda v: isinstance(v, str) and SHA256_HEX.fullmatch(v) is not None,
    "b64": lambda v: isinstance(v, str) and _b64(v),
    "bytes32": lambda v: isinstance(v, str) and _b64(v, 32),        # a public key or a nonce, base64
    "range": lambda v: (isinstance(v, list) and len(v) == 2 and all(isinstance(n, int) and not isinstance(n, bool)
                                                                   for n in v) and 1 <= v[0] <= v[1]),
    "minutes": lambda v: isinstance(v, int) and not isinstance(v, bool) and RETURN_MINUTES[0] <= v <= RETURN_MINUTES[1],
}

BASE = {"pv": "int", "app": "str", "mac": "hex32", "name": "str"}
OTK = {"id": "hex16", "pub": "bytes32"}
ECHO = {"ctl": "int", "deck": "int"}
PRESENCE = {"watching": "bool", "idle_s": "num?"}
MOVE = {"id": "hex32", "kind": MOVE_KINDS, "provider": LINK_PROVIDERS, "identity": "str", "main_id": "str?",
        "epoch": "int", "swap_for": "str?", "fingerprint": "str?", "otk": "hex16", "sealed": "b64"}
ANSWER = {"id": "hex32", "outcome": OUTCOMES, "reason": MOVE_REASONS + (None,), "epoch": "int"}
HOLDING = {"provider": LINK_PROVIDERS, "identity": "str", "main_id": "str?", "epoch": "int", "status": ACCOUNT_STATUSES,
           "keep": "bool", "idle_s": "num", "login_ends_at": "num?", "health": "str?"}
READING = {"main_id": "str", "at": "num", "usage": "dict?", "credential": "dict?", "error": "dict?"}
REQUEST = {"id": "hex16", "action": "str", "body": "dict"}
RESULT = {"id": "hex16", "ok": "bool", "body": "dict?", "error": "str?", "code": "str?"}
RECALL = {"main_id": "str", "provider": LINK_PROVIDERS, "identity": "str", "at": "num"}
INVENTORY = {"provider": LINK_PROVIDERS, "identity": "str", "label": "str", "owner": OWNERS, "has_record": "bool",
             "fingerprint": "str?", "login_ends_at": "num?", "health": "str?", "live": "bool", "session": "bool"}
VERDICT = {"accounts": [{"provider": LINK_PROVIDERS, "identity": "str", "holder": "hex32?", "epoch": "int"}]}
# Every ctl carries what is still open (latest-wins snapshots, §1): the lists that only one direction or one moment
# uses may be missing, which means empty.
CTL = {**BASE, "pv_range": "range", "echo": ECHO, "otk": OTK, "presence": PRESENCE, "moves": [MOVE],
       "answers": [ANSWER], "holdings": [HOLDING], "readings?": [READING], "requests?": [REQUEST],
       "results?": [RESULT], "recall?": [RECALL], "inventory?": [INVENTORY], "verdict?": VERDICT,
       "removed?": "bool", "unlinked?": "bool"}

# The deck (§5.1): what a Linked Mac's merge relies on is checked here; each raw account's own fields are the
# engine's (`_raw_account`) and the merged state is checked by contract.validate_state.
ACCOUNT_LINK = {"holder": "hex32?", "status": ACCOUNT_STATUSES, "epoch": "int", "keep": "bool", "recall": "num?",
                "returns_at": "num?", "lend_block": "str?", "ref": "hex16?"}
DECK_ACCOUNT = {"id": "str", "provider": LINK_PROVIDERS, "label": "str", "link": ACCOUNT_LINK}
DECK_MAC = {"mac": "hex32", "name": "str", "role": PEER_ROLES, "app": "str?", "heard_s": "num?", "idle_s": "num?",
            "holds": ["str"]}
LEND = {"pick": "str?", "why": "str?"}
DECK = {**BASE, "rev": "int", "at": "num", "main": {"mac": "hex32", "name": "str"}, "settings": "dict",
        "accounts": [DECK_ACCOUNT], "providers": {"claude_cli": "dict", "codex": "dict"}, "alerts": ["dict"],
        "events": ["dict"], "pending": "dict?", "report": "dict?", "macs": [DECK_MAC],
        "lend": {"claude_cli": LEND, "codex": LEND}, "in_use": "hex32", "recommender": "dict"}

# Pairing (§4.7). `main` in welcome step 2 is the Main Mac's peer row as the joining Mac stores it.
PEER_INFO = {"mac": "hex32", "name": "str", "x25519": "bytes32", "ed25519": "bytes32", "pv_range": "range",
             "app": "str"}
JOIN = {1: {**BASE, "step": (1,), "x25519": "bytes32", "ed25519": "bytes32", "token_sha256": "sha256",
            "commit": "sha256", "pv_range": "range"},
        2: {**BASE, "step": (2,), "nonce": "bytes32"}}
WELCOME = {1: {**BASE, "step": (1,), "nonce": "bytes32"},
           2: {**BASE, "step": (2,), "main": PEER_INFO, "settings": "dict", "otk": OTK, "return_minutes": "minutes"}}


def check(slot, payload):
    """`payload` (an opened note of `slot`) when it follows its shape; ProtocolError otherwise. A protocol version
    this build does not speak raises with code "version", before anything else is read."""
    if slot not in SLOTS:
        raise ProtocolError(f"unknown slot {slot!r}", "slot")
    if not isinstance(payload, dict):
        raise ProtocolError("must be an object")
    pv = payload.get("pv")
    if not (isinstance(pv, int) and not isinstance(pv, bool)):
        raise ProtocolError("missing or not an integer", "payload.pv")
    if not PV_MIN <= pv <= PV_MAX:
        raise ProtocolError(f"protocol version {pv} is not one this build speaks", "payload.pv", code="version")
    if slot in ("join", "welcome"):
        shapes = JOIN if slot == "join" else WELCOME
        step = payload.get("step")
        if not isinstance(step, int) or isinstance(step, bool) or step not in shapes:
            raise ProtocolError("must be 1 or 2", "payload.step")
        shape = shapes[step]
    else:
        shape = CTL if slot == "ctl" else DECK
    _check(payload, shape, "payload")
    return payload


def _check(value, rule, path):
    if isinstance(rule, dict):
        if not isinstance(value, dict):
            raise ProtocolError("must be an object", path)
        for key, inner in rule.items():
            name = key[:-1] if key.endswith("?") else key
            if name not in value:
                if name != key:
                    continue
                raise ProtocolError(f"missing {name!r}", path)
            _check(value[name], inner, f"{path}.{name}")
    elif isinstance(rule, list):
        if not isinstance(value, list):
            raise ProtocolError("must be a list", path)
        for index, item in enumerate(value):
            _check(item, rule[0], f"{path}[{index}]")
    elif isinstance(rule, tuple):
        # type() as well as ==: True == 1, and a step of True is not step 1
        if not any(value == allowed and type(value) is type(allowed) for allowed in rule):
            raise ProtocolError(f"{value!r} is not one of {rule}", path)
    else:
        kind, nullable = (rule[:-1], True) if rule.endswith("?") else (rule, False)
        if value is None:
            if not nullable:
                raise ProtocolError("must not be null", path)
        elif not _KINDS[kind](value):
            raise ProtocolError(f"must be {kind}", path)
