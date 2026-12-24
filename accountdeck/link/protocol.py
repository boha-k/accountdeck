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
import re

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
FINGERPRINT = re.compile(r"[0-9a-f]{8}|[0-9a-f]{64}")      # of a sign-in: Codex's 8 hex, Claude Code's a whole SHA-256
INVITE_PREFIX = "AD2LINK1-"      # an invite's text starts so; it is a secret, never in the state or a log (§4.6)
INVITE_TEXT = re.compile(r"AD2LINK1-[0-9A-Z]{20,}")     # what diagnostics redacts as <invite>
CODE = re.compile(r"[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}")    # the pairing code as shown: Crockford base32

# ---- roles, statuses and apps ----
ROLES = ("standalone", "main", "linked")        # LinkService.role, state.link.role
PEER_ROLES = ("main", "linked")                 # link_meta.role, link_peers.role
# link_meta.status. "unlinking": Unlink runs (§6.8). "leaving": the link is over, and a start finishes the clean-up.
STATUSES = ("active", "unlinking", "leaving")
# The apps whose sign-ins move; Claude Desktop and Antigravity stay on each Mac.
LINK_PROVIDERS = ("claude_cli", "codex")
# link_accounts.status, as stored (§3.1): held by the holder named; lent out by the Main Mac; held by nobody (Sign In
# Again); kept by a Mac that was unlinked; named by two Macs at once, so that every copy was put away (§6.11); a Linked
# Mac's own sign-in which the Main Mac has none of; one of its own that its owner has not been asked about yet; one that
# was put away (§6.14).
ACCOUNT_STATUSES = ("held", "lent", "signin", "kept", "conflict", "adopted", "unmerged", "retired")
# The same as a note tells it. "moving" (a move of it is open) and "unknown" (one without an answer for UNKNOWN_AFTER)
# are worked out from the open move and never stored, so nothing has to be put back when a move comes to nothing.
DECK_STATUSES = ("held", "lent", "moving", "unknown", "signin", "kept", "conflict", "adopted")   # ctl.accounts, deck
HOLDING_STATUSES = ("held", "adopted", "kept")                                          # ctl.holdings
MAC_KINDS = ("laptop", "desktop")               # the picture of a Mac in the picker; None: not known
CARRIER_KINDS = ("relay", "folder", "memory")
META_KEYS = ("group", "role", "mac", "name", "main", "carrier", "status", "ledger", "seq_block", "epoch_floor",
             "created", "deck", "merge", "left", "copied", "resume", "codex_seen")

# ---- moves (§6.1, §6.2) ----
MOVE_KINDS = ("lend", "return", "deliver")      # what a note may carry
LOCAL_KINDS = ("retire",)                       # a move of this Mac alone (§6.14): in link_moves, never in a note
SIDES = ("giver", "receiver")
OUTCOMES = ("took", "declined")
MOVE_REASONS = ("stale_epoch", "capacity", "held_elsewhere", "busy", "not_linked", "unreadable", "version", "aborted",
                "removed", "forgotten", "unusable", "unverified", "taken")
# The states a move is written in first, and where each open state may go. A receiver writes a move it refuses
# straight as "declined". It goes from "taking" to "declined" when nothing was stored, or when its `link-in` says that
# the provider refused the sign-in or never got it (§6.3 R4b). Only a "retire" ends "retired", and it is never sent.
FIRST_STATES = {"giver": ("freezing",), "receiver": ("taking", "declined")}
NEXT_STATES = {("giver", "freezing"): ("sent", "aborted", "retired"),
               ("giver", "sent"): ("took", "returned", "forgotten"),
               ("receiver", "taking"): ("took", "declined")}
OPEN_STATES = frozenset({"freezing", "sent", "taking"})
CLOSED_STATES = frozenset({"took", "returned", "aborted", "forgotten", "declined", "retired"})
MOVE_STATES = ("freezing", "sent", "taking", "took", "returned", "aborted", "forgotten", "declined", "retired")

# ---- timing (§5.4 as amended by §0 D3 and D4; seconds unless named otherwise) ----
WATCH_HOLD = 45.0                # a Linked Mac watches this long after its page polled visible or its menu opened...
WATCH_INPUT = 600.0              # ... if its keyboard or mouse was used this recently (§4.13: the free plan)
PRESENCE_EVERY = 20.0            # a watching Linked Mac re-sends its ctl
ACTIVE_EVERY = 60.0              # D3: a Linked Mac whose user is active re-sends its ctl, so the Mac in use is known
ACTIVE_HOLD = 300.0              # how long after the last input a Mac's user counts as active
WAIT = 25.0                      # the long-poll wait (the relay clamps it to 0..25)
EMPTY_PAUSE = 1.0                # after a wait that came back empty in under a second (§4.10)
LINKED_IDLE_POLL = 60.0          # a Linked Mac's fetch(wait=0) cadence when nobody looks and nothing is open
HEARTBEAT = 300.0                # a ctl (and from the Main Mac a deck) at least this often
DECK_GAP_HOT = 2.0               # at most one deck per 2 s while a Linked Mac watches...
DECK_GAP = 30.0                  # ... and per 30 s otherwise (D4), also how often a cold Main Mac checks its deck
AWAKE_FOR = 600.0                # a Linked Mac not heard for this long gets decks only with the heartbeat (§5.4)
OFFLINE_HOT, OFFLINE_AFTER = 60.0, 660.0         # nothing fresh for this long, while watched and otherwise: offline
ACTION_WAIT = 5.0                # how long a Linked Mac's POST waits for a remote action's result...
QUERY_WAIT = 8.0                 # ... and for a query's
REQUEST_TTL = 60.0               # a request leaves the Linked Mac's ctl and state...
RECENT = 60.0                    # ... and a ctl is recent when it echoes one sent to its sender this lately (§6.11)
REQUEST_TTL_FOLDER, RECENT_FOLDER = 600.0, 600.0     # both over a shared folder, which takes longer (§5.4)
REQUEST_MEMORY = 600.0           # the Main Mac remembers a request id this long and never runs it twice (§5.3)
UNKNOWN_AFTER = 120.0            # a move without an answer shows as unknown
FORGET_AFTER = 86400.0           # Forget This Move is offered on a move unknown this long (§6.9)
RETURN_RETRY, RETURN_RETRY_MAX = 600.0, 3600.0   # an automatic return that was declined: 10, 20, 40, 60 min (§6.2)
PROVEN_FOR = 60.0                # a switch doesn't renew a sign-in that was renewed this recently (§6.3 R7)
MOVE_TIMEOUT = 30.0              # a renewal inside a move waits this long for the provider's answer (§6.1)...
MOVE_RETRIES = (5.0, 15.0, 40.0)     # ... and asks again this long after a 5xx answer, never after silence
NO_ANSWER_PAUSE = 600.0          # after a move without an answer this Mac starts none of Claude Code by itself (§6.1)
DECIDE_WITHIN = 120.0            # a receiver that can't decide an offer says "busy" after this long (§6.3 R1)
UNREADABLE_TRIES = 3             # moves in a row that the receiver couldn't open; then as after "busy" (§6.2)
BACKOFF_FIRST, BACKOFF_MAX = 2.0, 300.0          # after carrier errors, doubling; Retry-After wins
RETRY_AFTER_MAX = 3600.0         # the longest Retry-After that is followed (§4.10)
BUDGET = 20_000                  # carrier requests per Mac per UTC day before slow polling (§4.13)
SLOW_POLL = 60.0                 # over budget: one fetch(wait=0) a minute, no waits
FOLDER_POLL_BUSY, FOLDER_POLL_IDLE = 2.0, 15.0   # the folder carrier has no long-poll (§4.12)
HEARD_FOR = 150.0                # D3, §7.3: a Mac counts toward "the Mac in use" this long after its last note
REACHABLE_WITHIN = 60.0          # an automatic return starts only if the Main Mac was heard this recently (§6.4)
OWN_SETTLE = 120.0               # a Linked Mac's own sign-in leaves after this long without a session (§7.4)
UNLINK_WAIT = 120.0              # Unlink waits this long for every return to close (§6.8)
REMOVED_KEEP = 30 * 86400.0      # a removed Mac's relay member, until it has heard of its removal (§6.9 M4)
REMOVED_SOON, REMOVED_ANSWERS = 600.0, 4         # for this long its moves are answered at once, so often at most (A51)
LATELY_DAYS = 30                 # the plan of Remove This Mac lists what that Mac had in this time (§6.9)
PLAN_TTL = 300.0                 # merge, remove and forget plans (§6.9, §7.4)
IDLE_STEP_MAX = 10.0             # a tick adds at most this to a borrowed account's idle time (§6.10)
IDLE_SAVE_EVERY = 60.0           # ... which is saved at most this often
LEND_LOGIN_MARGIN = 12 * 3600.0  # the Main Mac lends no account whose sign-in ends sooner (§7.2)
ALERT_MAIN_UNHEARD = 86400.0     # a Linked Mac raises a `link` alert when the Main Mac is unheard this long...
ALERT_DESKTOP_UNHEARD = 3600.0   # ... or this long when it is a desktop, which nobody closes and carries off, ...
ALERT_HOLDER_UNHEARD = 3 * 86400.0   # ... the Main Mac when a Linked Mac holding an account is (§8.3)
POLL_MS_LINKED, POLL_MS, POLL_MS_HIDDEN = 2_000, 10_000, 60_000    # the page's /api/state cadence (state.link.poll_ms)

# ---- what a Linked Mac may ask the Main Mac to do (§5.3) ----
REMOTE_ACTIONS = ("switch-plan", "switch", "cancel", "refresh", "rename", "reorder", "remove-plan", "remove",
                  "cli-exclude", "cli-undo", "hide-stopped", "reset-plan", "use-reset", "dismiss-alert", "snooze-alert",
                  "dismiss", "dismiss-report", "recover", "verify", "stop-consumer", "quit-claude", "settings",
                  "history", "link-borrow")
QUERIES = ("switch-plan", "reset-plan", "remove-plan", "cli-undo", "history")       # no use without their answer

# ---- limits ----
INVITE_TTL = 900.0               # an invite is good for 15 minutes and one join
CODE_TRIES = 5                   # wrong codes before the invite is burned
MAX_LINKED = 8                   # Linked Macs per Main Mac
MAX_OTKS = 4                     # one-time receive keys a Mac keeps
MOVES_MAX = 16                   # moves of one Mac on their way to another; each id is a row kept for DECIDED_DAYS
BROUGHT_MAX = 16                 # accounts one Linked Mac brought that may wait for the owner (§0A A18 point 1 i)...
BROUGHT_WINDOW = 86400.0         # ... or, with link_accept_new off, that may come from it in this time
ADOPTED_ROWS_MAX = 32            # accounts a Linked Mac's own sign-ins may add on the Main Mac (§7.4)
SEQ_BLOCK = 1_000_000            # note sequence numbers reserved at a time (§4.3)
# No honest Mac says more, so a note that does is dropped (§4.3), and one hostile note can't use up this Mac's numbers:
# no number above SEQ_MAX (the database can't keep much higher ones), and no echo further than ECHO_STEP_MAX above this
# Mac's own note counter. EPOCH_STEP_MAX is the Main Mac's alone, for what its Linked Macs send: no floor and no epoch
# further than this above its own epoch_floor. A Linked Mac believes its Main Mac: if that one's floor was ever pushed
# up, a limit here would cut this Mac off for good. For the same reason the first ctl of a new Linked Mac, which may
# come from a link with a high floor, is believed up to FLOOR_FIRST_MAX.
SEQ_MAX = 1 << 62
ECHO_STEP_MAX = 1 << 32
EPOCH_STEP_MAX = 1 << 20
FLOOR_FIRST_MAX = 1 << 61
DECIDED_DAYS = 400               # closed moves are kept this long: the "decided" set (§3.1)
RETIRED_DAYS = 7                 # a sign-in that was put away is kept this long (§6.14)
RETURN_MINUTES = (10, 240)       # the setting link_return_minutes
DECK_ALERTS, DECK_EVENTS = 50, 12

# What one note may carry (§0A A18 point 2): what an honest Mac sends, and some room. A note that says more is dropped
# whole, as one of a wrong type is. Texts have no control character and encode as UTF-8 (half of a surrogate pair
# doesn't, and would break every page that shows it).
TEXT_MAX = 256                   # a label, an e-mail, a plan, an organisation, a reason, an action, a version
NAME_MAX = 60                    # a Mac's name (pairing.clean_name cuts one to this)
ID_MAX = 128                     # an account's identity, or its row id
MESSAGE_MAX = 1024               # a sentence for the owner: an error, why a lend can't be
LIST_MAX = 32                    # any list that has no number of its own
ANSWERS_MAX = HOLDINGS_MAX = READINGS_MAX = 64
ACCOUNTS_MAX = 512               # the deck's accounts, the epochs that a ctl lists, the items of Needs you
MACS_MAX = 2 * MAX_LINKED
ALERTS_MAX, EVENTS_MAX = DECK_ALERTS + 14, DECK_EVENTS + 20
# Inside an object whose shape isn't checked here (a reading's usage, a request's body, the deck's settings), and in
# keys that a newer build may add: texts of FREE_TEXT_MAX (a tab and a new line allowed), FREE_ITEMS_MAX in any list or
# object, FREE_DEPTH_MAX deep, numbers as "num" has them.
FREE_TEXT_MAX, FREE_ITEMS_MAX, FREE_DEPTH_MAX = 4096, 512, 12
CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")
FREE_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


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


def base(*, mac, name, app, pv=None):
    """The keys every payload starts with. `pv`: the version the note is written in, the highest both Macs speak
    (`common_version`). When there is none (None) it is the sender's highest (§4.8)."""
    return {"pv": PV_MAX if pv is None else pv, "app": app, "mac": mac, "name": name}


def account_ref(provider: str, identity: str) -> str:
    """How an account is named where its identity must not appear: 16 hex of a SHA-256, the same on every Mac."""
    return hashlib.sha256(f"{provider}|{identity}".encode("utf-8")).hexdigest()[:16]


def short_ref(kind, value):
    """How the state and the log name a Mac (kind "mac"), a move ("mv") or a request ("rq") without its id: the
    kind, "_" and 6 hex of a SHA-256 of the id (§4.9, §8.1)."""
    return f"{kind}_{hashlib.sha256(value.encode()).hexdigest()[:6]}"


# ---- payload shapes (§4.5, §4.7, §5.1) ----
# A rule is a kind name (below), a tuple of allowed values, a dict (an object: a key ending in "?" may be missing,
# which means its empty value) or a list: [rule] of at most LIST_MAX items, [rule, n] of at most n. A kind ending in
# "?" also allows null.

def _b64(value, size=None):
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError, TypeError):
        return False
    return size is None or len(raw) == size


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and -SEQ_MAX <= value <= SEQ_MAX


def _text(value, most, control=CONTROL, least=1):
    """A text from another Mac that can be kept and shown: `least` to `most` characters, none of `control`, and it
    encodes as UTF-8."""
    if not isinstance(value, str) or not least <= len(value) <= most or control.search(value):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def printable(text, most, otherwise):
    """What a Mac says of itself (its name, its version) as one line of printable characters, at most `most` of them,
    or `otherwise` when nothing is left: cut to size, not refused (§0A A18 points 2 and 6; pairing.clean_name does the
    same)."""
    text = " ".join("".join(char if char.isprintable() else " " for char in str(text)).split())
    return text[:most].strip() or otherwise


# What a Mac says of itself is cleaned in the note, in its place, before anything reads it: an honest Mac's name may be
# longer than NAME_MAX, and its notes must not be dropped for that. What is longer than FREE_TEXT_MAX, or no text, is.
CLEANED = {"name": (NAME_MAX, "Another Mac"), "version": (TEXT_MAX, "?")}


def _free(value, depth=0):
    """Whether something whose shape isn't checked here stays within FREE_*."""
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return _number(value)
    if isinstance(value, str):
        return _text(value, FREE_TEXT_MAX, FREE_CONTROL, least=0)
    if depth >= FREE_DEPTH_MAX or not isinstance(value, (dict, list)) or len(value) > FREE_ITEMS_MAX:
        return False
    if isinstance(value, dict):
        return all(_text(key, TEXT_MAX, least=0) and _free(item, depth + 1) for key, item in value.items())
    return all(_free(item, depth + 1) for item in value)


_KINDS = {
    "str": lambda v: _text(v, TEXT_MAX),
    "name": lambda v: _text(v, NAME_MAX),
    "version": lambda v: _text(v, TEXT_MAX),
    "any": lambda v: True,
    "id": lambda v: _text(v, ID_MAX),
    "message": lambda v: _text(v, MESSAGE_MAX),
    "fingerprint": lambda v: isinstance(v, str) and FINGERPRINT.fullmatch(v) is not None,
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= SEQ_MAX,
    "num": _number,                             # this also refuses nan and the infinities
    "bool": lambda v: isinstance(v, bool),
    "dict": lambda v: isinstance(v, dict) and _free(v),
    "hex32": lambda v: isinstance(v, str) and HEX32.fullmatch(v) is not None,
    "hex16": lambda v: isinstance(v, str) and HEX16.fullmatch(v) is not None,
    "sha256": lambda v: isinstance(v, str) and SHA256_HEX.fullmatch(v) is not None,
    "b64": lambda v: isinstance(v, str) and _b64(v),
    "bytes32": lambda v: isinstance(v, str) and _b64(v, 32),        # a public key or a nonce, base64
    "range": lambda v: (isinstance(v, list) and len(v) == 2 and all(isinstance(n, int) and not isinstance(n, bool)
                                                                   for n in v) and 1 <= v[0] <= v[1] <= SEQ_MAX),
    "minutes": lambda v: isinstance(v, int) and not isinstance(v, bool) and RETURN_MINUTES[0] <= v <= RETURN_MINUTES[1],
}

BASE = {"pv": "int", "app": "version", "mac": "hex32", "name": "name"}
OTK = {"id": "hex16", "pub": "bytes32"}
ECHO = {"ctl": "int", "deck": "int"}
PRESENCE = {"watching": "bool", "idle_s": "num?"}
# `idle`: a return that nobody asked for, after link_return_minutes without a session; the Main Mac's alert says so.
MOVE = {"id": "hex32", "kind": MOVE_KINDS, "provider": LINK_PROVIDERS, "identity": "id", "main_id": "id?",
        "epoch": "int", "swap_for": "id?", "fingerprint": "fingerprint?", "otk": "hex16", "sealed": "b64",
        "idle?": "bool"}
ANSWER = {"id": "hex32", "outcome": OUTCOMES, "reason": MOVE_REASONS + (None,), "epoch": "int"}
ACCOUNT_STATE = {"ref": "hex16", "holder": "hex32?", "epoch": "int", "status": DECK_STATUSES}
# The last four only for a sign-in of the Linked Mac's own ("adopted"), which the Main Mac may not know. An empty one is
# sent as null: the kind "str" refuses an empty text, and then the whole note is dropped.
HOLDING = {"provider": LINK_PROVIDERS, "identity": "id", "main_id": "id?", "epoch": "int", "status": HOLDING_STATUSES,
           "keep": "bool", "idle_s": "num", "login_ends_at": "num?", "health": "str?",
           "label?": "str", "email?": "str?", "plan?": "str?", "org?": "str?"}
READING = {"main_id": "id", "at": "num", "usage": "dict?", "credential": "dict?", "error": "dict?"}
REQUEST = {"id": "hex16", "action": "str", "body": "dict"}
RESULT = {"id": "hex16", "ok": "bool", "body": "dict?", "error": "message?", "code": "str?"}
RECALL = {"main_id": "id", "provider": LINK_PROVIDERS, "identity": "id", "at": "num"}
# Every ctl carries what is still open (latest-wins snapshots, §1): what only one direction or one moment uses may be
# missing, which means empty. `deck_seq` (from the Main Mac): the number of the newest deck it sent this Mac, by which a
# Linked Mac knows whether the one it has is the current one (§6.11).
CTL = {**BASE, "pv_range": "range", "hello": "hex32", "hello_echo": "hex32?", "floor": "int", "echo": ECHO,
       "deck_seq?": "int", "otk": OTK, "presence": PRESENCE, "kind?": MAC_KINDS + (None,), "needs?": "int",
       "review?": "bool", "moves": [MOVE, MOVES_MAX], "answers": [ANSWER, ANSWERS_MAX],
       "accounts?": [ACCOUNT_STATE, ACCOUNTS_MAX], "holdings": [HOLDING, HOLDINGS_MAX], "readings?": [READING, READINGS_MAX],
       "requests?": [REQUEST], "results?": [RESULT], "recall?": [RECALL], "removed?": "bool", "unlinked?": "bool"}

# The deck (§5.1): what a Linked Mac's merge relies on is checked here; each raw account's own fields are the
# engine's (`_raw_account`) and the merged state is checked by contract.validate_state.
# `dead`: the Mac that has the account says its sign-in no longer works. `there` (a Mac): whether it can be reached,
# null while the Main Mac can't tell yet. Where either is missing nothing is known, and no sign-in is thrown away or
# sent because of it (§6.14).
# `to`: the Mac that a move under way brings the sign-in to, null while there is none.
ACCOUNT_LINK = {"ref": "hex16", "holder": "hex32?", "to?": "hex32?", "status": DECK_STATUSES, "epoch": "int",
                "sure": "bool?", "dead?": "bool", "keep": "bool", "recall": "num?", "returns_at": "num?",
                "lend_block": "str?"}
# `link` is there exactly for the apps whose sign-ins move (`check` sees to it). Antigravity's accounts are inside its
# provider block.
DECK_ACCOUNT = {"id": "id", "provider": ("claude", *LINK_PROVIDERS), "label": "str", "claude_ref?": "hex16",
                "link?": ACCOUNT_LINK}
DECK_HOLD = {"account": "id", "provider": LINK_PROVIDERS, "in_use": "bool", "kept": "bool"}
DECK_MAC = {"mac": "hex32", "name": "name", "role": PEER_ROLES, "kind": MAC_KINDS + (None,), "app": "version?",
            "heard": "num?", "there?": "bool?", "holds": [DECK_HOLD]}
LEND = {"pick": "id?", "why": "message?"}
DECK = {**BASE, "rev": "int", "at": "num", "main": {"mac": "hex32", "name": "name", "kind": MAC_KINDS + (None,)},
        "ready": "bool", "settings": "dict", "accounts": [DECK_ACCOUNT, ACCOUNTS_MAX],
        "providers": {"claude": "dict", "claude_cli": "dict", "codex": "dict", "antigravity": "dict"},
        "pending": "dict?", "report": "dict?", "recovery": "dict",
        "needs": {"count": "int", "items": ["dict", ACCOUNTS_MAX]}, "alerts": ["dict", ALERTS_MAX],
        "events": ["dict", EVENTS_MAX], "banners": ["dict"], "macs": [DECK_MAC, MACS_MAX],
        "lend": {"claude_cli": LEND, "codex": LEND}, "in_use": "hex32", "recommender": "dict"}

# Pairing (§4.7). `main` in welcome step 2 is the Main Mac's peer row as the joining Mac stores it.
PEER_INFO = {"mac": "hex32", "name": "name", "x25519": "bytes32", "ed25519": "bytes32", "pv_range": "range",
             "app": "version"}
JOIN = {1: {**BASE, "step": (1,), "x25519": "bytes32", "ed25519": "bytes32", "token_sha256": "sha256",
            "commit": "sha256", "pv_range": "range"},
        2: {**BASE, "step": (2,), "nonce": "bytes32"}}
WELCOME = {1: {**BASE, "step": (1,), "nonce": "bytes32"},
           # Step 2 also carries `proof` (§4.7), not checked here on purpose: a note that fails this check is only
           # dropped, but a welcome without the right proof has to end the join at once, so pairing.py looks at it itself.
           2: {**BASE, "step": (2,), "main": PEER_INFO, "settings": "dict", "otk": OTK, "return_minutes": "minutes",
               "proof?": "any?"}}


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
    if slot == "deck":
        for index, account in enumerate(payload["accounts"]):
            if ("link" in account) != (account["provider"] in LINK_PROVIDERS):
                raise ProtocolError("is there exactly for Claude Code and Codex accounts",
                                    f"payload.accounts[{index}].link")
    return payload


def _check(value, rule, path):
    if isinstance(rule, dict):
        if not isinstance(value, dict):
            raise ProtocolError("must be an object", path)
        known = set()
        for key, inner in rule.items():
            name = key[:-1] if key.endswith("?") else key
            known.add(name)
            if name not in value:
                if name != key:
                    continue
                raise ProtocolError(f"missing {name!r}", path)
            cleaned = CLEANED.get(inner.removesuffix("?")) if isinstance(inner, str) else None
            if cleaned and isinstance(value[name], str) and len(value[name]) <= FREE_TEXT_MAX:
                value[name] = printable(value[name], *cleaned)
            _check(value[name], inner, f"{path}.{name}")
        added = {name: item for name, item in value.items() if name not in known}     # a newer build's: not read
        if len(added) > LIST_MAX or not _free(added):
            raise ProtocolError("has more than this build reads", path)
    elif isinstance(rule, list):
        if not isinstance(value, list):
            raise ProtocolError("must be a list", path)
        most = rule[1] if len(rule) > 1 else LIST_MAX
        if len(value) > most:
            raise ProtocolError(f"more than {most} at once", path)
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
