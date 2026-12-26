"""The menu bar item's content and behaviour, free of AppKit (DESIGN.md §6, SPEC.md §8.4).

What it shows, from the engine's cached snapshots (pure functions: states and now in, words and pixels out). On a Linked
Mac there are two of them: its own state and the Main Mac's view (`engine.snapshot(rev, main=True)`).

- The icon: a ring showing this Mac's current Codex workspace when chosen or when it has only Codex accounts.
  Otherwise its arc is the room left across the Claude Code accounts auto-switch may use, the smaller of 5-hour and weekly
  (`providers.claude_cli.pool`; on a Linked Mac the Main Mac's, so it says the same on every Mac). A template image,
  so macOS draws it in the menu bar's own colour; at 45 % while the readings are over an hour old or the Main Mac can't
  be reached; with a dot at its top right while something needs the owner on any linked Mac (`needs.count`,
  `link.macs[].needs`); red, with "Out until 14:20" beside it, while every Claude Code account is out (`all_out`).
- The tooltip: how many things need the owner, the account in use and the room.
- The menu: one section per Mac in the order of `link.macs` (the Main Mac first, on every Mac; the one the owner sits
  at marked "This Mac"). A section's header says how that Mac is, and what can be done about it comes first: the
  buttons of `needs.items` that P9's contract (section 7) gives the menu. Then a line per app with that account's ring,
  whose submenu switches the app on that Mac, and the room. At the end: Open AccountDeck ⌘O (⌥: in the browser),
  Refresh Now ⌘R, Settings… ⌘,, Check for Updates… or Update to X…, Quit AccountDeck 2 ⌘Q.

How it behaves (`MenuBar`, on its own thread `ad2-menubar`): it reads the snapshots every 5 s, redraws only what
changed, shows the alerts this Mac shows (`engine.link.notifier_alerts`) through the notification sink with
`notify.Notifier`'s policy, and runs menu commands. Every command carries its Mac (`mac`, as the page sends it). A
switch asks the engine for a plan and shows its facts in an alert that names the Mac, as the dashboard's sheet does,
before it calls `engine.action("switch", …)`: the menu bar never switches without that confirmation. A button that
opens a sheet opens the window on that Mac with the item and the button in its address, and the page presses it
(`web/js/macs.js`). Opening the menu asks for an update check in the background (`engine.looked`) and tells the link
that the owner looks (`engine.link.watched`). Every AppKit call goes through the `bar` it is given
(statusbar_mac.AppKitStatusBar, or a fake in tests), so nothing here needs the main thread.

The words are the copy deck's (`web/js/copy.js`, sections `bar`, `sheet`, `plan` and `toolbar`), kept here in `WORDS`
under the same names, because the menu is native.
"""
from __future__ import annotations

import datetime as dt
import inspect
import json
import math
import queue
import re
import struct
import threading
import time
import zlib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode

from .. import diagnostics, notify, updates
from ..agy_accounts import tightest as agy_tightest
from ..core import DeckError
from ..rules import countdown_text, js_round

APP_NAME = "AccountDeck 2"
POLL = 5.0                  # seconds between snapshot reads
WAKE_GAP = 60.0             # a wall-clock jump this much past a poll means the Mac slept
OPEN_DEBOUNCE = 1.0         # a double click opens the dashboard once
ROUNDS = 3                  # consent rounds when the sessions keep changing under the user
STALE_AFTER = 3600          # readings older than this dim the ring (DESIGN §6.1)
STEPS = 24                  # the ring's resolution; redrawn only when this bucket changes
ICON_POINTS = 16            # the ring's size in the menu bar; drawn at 1× and 2× for every display
LINE_POINTS = 14            # the ring before an app's line in the menu
ICON_SCALES = (1, 2)
TRACK_ALPHA = 0.30
MUTED_ALPHA = 0.45          # a ring with nothing reliable to show is drawn dimmed
DASHES = 16                 # the dashed ring of an app with no account it can use
OUT = 0.5                   # this much left, or less, is out (model.js OUT)
DAY = 86400
# The ring's colour by a limit's severity: ink (a template), amber or red.
TONES = {"plenty": "plenty", "watch": "watch", "low": "alarm", "critical": "alarm", "out": "alarm", "unknown": "muted"}
# Colours of the attention states (the dashboard's tokens), for light and dark menu bars.
PALETTES = {
    "light": {"watch": (0xA8, 0x73, 0x0A), "alarm": (0xD2, 0x41, 0x5C)},
    "dark": {"watch": (0xF0, 0xB4, 0x29), "alarm": (0xFF, 0x6B, 0x81)},
}
APPS = ("claude_cli", "codex", "claude", "antigravity")
SHARED = ("claude_cli", "codex")        # the apps whose sign-ins the Main Mac lends

# The copy deck's words (web/js/copy.js), under their names there.
WORDS = {
    "app.claude_cli": "Claude Code", "app.codex": "Codex", "app.claude": "Claude Desktop", "app.antigravity": "Antigravity",
    "bar.out": "Out until {clock}",
    "bar.tip": "Claude Code: {label} in use · room across {n} accounts: 5-hour {five}%, weekly {week}%",
    "bar.tipOn": "{mac}’s terminals: {label} · room across {n} accounts: 5-hour {five}%, weekly {week}%",
    "bar.tipNeeds": "{n} things need you",
    "bar.tipNeedsOne": "1 thing needs you",
    "bar.tipOut": "Every Claude Code account is out. {label} is back at {clock}.",
    "bar.thisMac": "{mac} · This Mac",
    "bar.needs": "{name} · {n} things need you",
    "bar.needsOne": "{name} · 1 thing needs you",
    "bar.allOut": "{name} · Every Claude Code account is out",
    "bar.offline": "{mac} · Can’t be reached",
    "bar.heard": "Last heard from {age} ago, at {clock}",
    "bar.tryAgain": "Try Again",
    "bar.signIn": "Sign In Again to {label}…",
    "bar.signInMany": "Sign In Again to {n} Accounts…",
    "bar.renew": "Renew {n} Sign-Ins…",
    "bar.renewOne": "Renew {label}’s Sign-In…",
    "bar.recover": "Recover…",
    "bar.cancel": "Cancel Switch to {label} ({app})",
    "bar.useReset": "Use a Limit Reset…",
    "bar.line": "{app}: {label} · {value}% {unit} ({limit})",
    "bar.none": "{app}: no account in use",
    "bar.noneThere": "{app}: no saved account in use",
    "bar.noneOn": "{mac}’s terminals: no account in use",
    "bar.lineSignedOut": "{app}: {label} · signed out",
    "bar.waits": "{app}: out until {label} is back at {clock}",
    "bar.switching": "{app}: switching to {label} when idle",
    "bar.room": "Across {n} accounts: 5-hour {five}%, weekly {week}% {unit}",
    "bar.open": "Open AccountDeck",
    "bar.openBrowser": "Open AccountDeck in Browser",
    "bar.refresh": "Refresh Now",
    "bar.settings": "Settings…",
    "bar.check": "Check for Updates…",
    "bar.update": "Update to {version}…",
    "bar.quit": "Quit AccountDeck 2",
    "bar.switchTo": "Switch {what} To",
    "bar.switchToOn": "Switch {mac}’s {what} To",
    "bar.terminals": "Terminals",
    "bar.account": "{label} · {value}% {unit}",
    "bar.next": "next up",
    "bar.leftOut": "not in auto-switch",
    "bar.signedOut": "{label} · signed out",
    "bar.accountOut": "{label} · out, back {when}",
    "bar.inUseOn": "{label} · in use on {mac}",
    "bar.giveBack": "Give Back {label}",
    "bar.keep": "Keep {label} Here",
    "bar.askBack": "Ask {mac} for {label} Back",
    "bar.noSwitching": "{main} can’t be reached",
    "bar.waitsSwitch": "Switching waits for the {app} switch to finish",
    "bar.waitsAction": "Switching waits for the current action to finish",
    "bar.updateFirst": "Update AccountDeck on {mac} first",
    "bar.updateFirstLong": "Update AccountDeck on {mac} first. Until then nothing can move here.",
    "bar.copiedOff": "The sign-ins copied from {mac} are off here",
    "bar.copiedOffSome": "The copied sign-ins are off here",
    "bar.addedOn": "added on {mac}",
    "bar.addedOnSome": "added on another Mac",
    "bar.onHold": "on hold",
    "bar.notSaved": "not saved",
    "bar.useHere": "Use {mac}’s Sign-Ins Here…",
    "bar.useHereCopied": "Use the Copied Sign-Ins Here…",
    "bar.join": "Link to a Main Mac…",
    "bar.updateNeeded": "{mac} · Update needed",
    "bar.updateMac": "Update AccountDeck on {mac}…",
    "bar.endInWindow": "To end it now, use AccountDeck’s window.",
    "bar.accept": "Use {email} Here",
    "bar.acceptApp": "Use {email} Here ({app})",
    "bar.removeAdded": "Remove {email}…",
    "bar.removeAddedApp": "Remove {email} ({app})…",
    "toolbar.updated": "Updated {age}",
    "sheet.cancel": "Cancel",
    "sheet.ok": "OK",
    "sheet.now": "Now", "sheet.after": "After",
    "sheet.switchTerminals": "Switch terminals to {label}?",
    "sheet.switchTerminalsOn": "Switch {mac}’s terminals to {label}?",
    "sheet.switchOn": "Switch on {mac}",
    "sheet.termHow": "Every open terminal moves to {label} with its next message. Nothing is closed or restarted.",
    "sheet.termHowOn": "Every open terminal on {mac} moves to {label} with its next message. Nothing is closed or restarted.",
    "sheet.moveHere": "The sign-in moves here from {main} and goes back 30 minutes after the last session. Until then {main} "
                      "doesn’t use it.",
    "sheet.moveSwap": "{old} goes back to {main} at the same time.",
    "sheet.switchDesktop": "Switch Claude Desktop to {label}?",
    "sheet.switchDesktopOn": "Switch Claude Desktop on {mac} to {label}?",
    "sheet.desktopHow": "Claude closes and reopens as {label}.",
    "sheet.desktopHowOn": "Claude closes on {mac} and reopens there as {label}.",
    "sheet.savesOld": "{old} isn’t saved yet. AccountDeck saves it first, so you can switch back.",
    "sheet.blocked": "This can’t start yet.",
    "sheet.desktopWarn": "{doing} now ends the working session. Chat and Cowork can’t be checked, so finish them first.",
    "sheet.desktopWarnMany": "{doing} now ends the {n} working sessions. Chat and Cowork can’t be checked, so finish them "
                             "first.",
    "sheet.whenIdle": "{verb} When Claude Is Idle",
    "sheet.whenIdleOn": "{verb} on {mac} When Idle",
    "sheet.rightNow": "{verb} Now…",
    "sheet.interruptTitle": "End 1 working session?",
    "sheet.interruptTitleOn": "End 1 working session on {mac}?",
    "sheet.interruptMany": "End {n} working sessions?",
    "sheet.interruptManyOn": "End {n} working sessions on {mac}?",
    "sheet.interruptBody": "“{session}” is working. {doing} now stops it; its chat stays in Claude Desktop.",
    "sheet.interruptBodyMany": "{sessions} are working. {doing} now stops them; their chats stay in Claude Desktop.",
    "sheet.interruptOk": "{verb} Now Anyway",
    "sheet.interruptOkOn": "{verb} on {mac} Anyway",
    "sheet.reconfirm": "Something changed since you opened this: {what}. Check it and confirm again.",
    "sheet.switchCodex": "Switch Codex to {label}?",
    "sheet.switchCodexOn": "Switch Codex on {mac} to {label}?",
    "sheet.codexHow": "Codex reads its sign-in when it starts. A running session keeps the old account until it ends.",
    "sheet.codexWhen": "Switch When Closed",
    "sheet.codexWhenOn": "Switch on {mac} When Closed",
    "sheet.switchAgy": "Switch Antigravity to {label}?",
    "sheet.switchAgyOn": "Switch Antigravity on {mac} to {label}?",
    "sheet.agyHow": "agy is running. The switch waits until it ends; AccountDeck never stops agy.",
    "sheet.agyWhen": "Switch When Antigravity Closes",
    "sheet.agyWhenOn": "Switch on {mac} When Antigravity Closes",
    "sheet.sessionsRunning": "Running now",
    "sheet.working": "working", "sheet.idle": "idle",
    "sheet.giveBackTitle": "Give {label} back to {main}?",
    "sheet.giveBackBusy": "A Claude Code session on {me} is using {label}. It goes back when that session ends; nothing is "
                          "interrupted.",
    "sheet.giveBackWhen": "Give Back When It Ends",
    "sheet.giveBackOffline": "{main} can’t be reached. {label} waits on {me}, unused, until it is. Neither Mac can use it "
                             "until then.",
    "sheet.giveBackAnyway": "Give Back Anyway",
    "sheet.updateTitle": "Update to AccountDeck {version}?",
    "sheet.updateBody": "AccountDeck closes, updates in a Terminal window and opens again. Your accounts and sign-ins stay "
                        "as they are.",
    "sheet.whatsNew": "What’s New",
    "sheet.skipVersion": "Skip This Version",
    "sheet.updateOk": "Update",
    "plan.verbs.switch": "Switch",
    "plan.changed": "What is running changed since you opened this. Check it and confirm again.",
    "plan.expired": "This was open for a while, so AccountDeck checked again. Nothing changed. Confirm again.",
    "plan.out": "{label} is out of its {window} limit until {when}.",
    "plan.outOpen": "{label} is out of its {window} limit.",
    "plan.held": "{label} has less left than auto-switch’s {at}%. Auto-switch leaves your choice for 2 hours, or until "
                 "{last}% is left.",
    "plan.heldUsed": "{label} has used more than auto-switch’s {at}%. Auto-switch leaves your choice for 2 hours, or "
                     "until {last}% is used.",
    "plan.doing.switch": "Switching",
    "plan.unknown": "status unknown",
    "plan.desktopOpens": "Claude opens as {label}.",
    "plan.desktopOpensOn": "Claude opens on {mac} as {label}.",
    "plan.codexNext": "Codex uses {label} the next time it starts.",
    "plan.agyNext": "agy uses {label} the next time it starts.",
    "plan.kinds.tui": "Codex in a terminal", "plan.kinds.app_server_child": "Codex in an editor",
    "plan.kinds.desktop": "The Codex app", "plan.kinds.agy": "agy", "plan.kinds.other": "A session",
    "windows.five": "5-hour", "windows.week": "Weekly", "windows.gemini": "Gemini", "windows.other": "Claude and GPT",
    "notify.test": "Notifications are on. Alerts look like this.",
}
# A plan asked about again, in the window's words (plans.js `again`): one voice, never "please" (DESIGN §0 point 24, P6).
RECONFIRM, EXPIRED = WORDS["plan.changed"], WORDS["plan.expired"]
# The menu's own sentences, which no page says.
UNSETTLED = "The sessions kept changing, so nothing was switched. Try again from the dashboard."
FINISH_FIRST = "Finish or cancel the current action first."
NOT_READY = "AccountDeck 2 is still starting. Try again in a moment."
TEST_TITLE, TEST_MESSAGE = APP_NAME, WORDS["notify.test"]

# Menu commands; the others are numbered from TARGET_FIRST and looked up in the menu's targets.
OPEN, REFRESH, SETTINGS, QUIT, OPEN_IN_BROWSER, UPDATE, CHECK_UPDATES = 1, 2, 3, 4, 6, 7, 8
TARGET_FIRST = 100
SWITCH_FIRST = TARGET_FIRST         # the name 2.3.0 gave it
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_hours24 = True             # the owner's clock: statusbar_mac reads it from macOS (set_clock)


def t(key: str, **values) -> str:
    """The copy deck's words `key` with {name} filled in (a name without a value stays as it is)."""
    return re.sub(r"\{(\w+)\}", lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), WORDS[key])


def set_clock(hours24: bool) -> None:
    """Whether the owner reads a 24-hour clock (macOS's own choice; the page asks Intl the same)."""
    global _hours24
    _hours24 = bool(hours24)


def clock(at, now) -> str:
    """A point in time as the page says it (format.js AD.clock): "14:20" or "2:20 PM", with the day when it is more than
    24 hours away ("Thu 9:00"), the date alone when more than a week ("Dec 24")."""
    moment = dt.datetime.fromtimestamp(at).astimezone()
    hour, minute = moment.hour, f"{moment.minute:02d}"
    time_ = f"{hour:02d}:{minute}" if _hours24 else f"{hour % 12 or 12}:{minute} {'AM' if hour < 12 else 'PM'}"
    away = abs(at - now)
    if away <= DAY:
        return time_
    if away <= 7 * DAY:
        return f"{_DAYS[moment.weekday()]} {time_}"
    year = "" if moment.year == time.localtime(now).tm_year else f", {moment.year}"
    return f"{_MONTHS[moment.month - 1]} {moment.day}{year}"


def age(seconds) -> str:
    """How old something is, for "{age} ago" (copy.js AD.age): "1 min", "42 min", "3 h", "2 days"."""
    minutes = max(1, int(seconds // 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h" if minutes < 48 * 60 else f"{minutes // 1440} days"


def _num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# ---- what the menu bar shows ----

@dataclass(frozen=True)
class Ring:
    """What a ring shows; it is redrawn only when this changes."""
    tone: str       # plenty | watch | alarm | muted
    steps: int      # filled part of the ring, in STEPS
    dot: bool       # something needs the owner (the status item's ring only)
    dashed: bool = False        # no account it can use: a dashed track and no arc

    @property
    def template(self) -> bool:
        """Drawn by macOS in the menu bar's (or the menu's) colour: everything except amber and red."""
        return self.tone in ("plenty", "muted")


@dataclass(frozen=True)
class MenuItem:
    text: str = ""
    command: int = 0
    enabled: bool = True
    checked: bool = False
    separator: bool = False
    key: str = ""               # key equivalent with ⌘ (shown and active while the menu is open)
    alternate: bool = False     # shown in place of the item above while ⌥ is held (its key gets ⌥⌘)
    submenu: tuple = ()
    header: bool = False        # a section's header (NSMenuItem.sectionHeader on macOS 14 and later)
    ring: Ring | None = None    # the ring before an app's line, at LINE_POINTS


SEPARATOR = MenuItem(separator=True)


@dataclass(frozen=True)
class Prompt:
    """One alert. `buttons` are (answer, title) in AppKit's order (the first is the rightmost); the answer of
    the pressed button is the result, None meaning "do nothing". Return presses `default`; Escape presses the
    button whose answer is None."""
    title: str
    text: str
    buttons: tuple = ((None, "OK"),)
    default: int = 0
    style: str = "informational"     # informational | warning


# ---- reading a state ----

def _link(state) -> dict:
    return (state or {}).get("link") or {}


def _role(state) -> str:
    return _link(state).get("role") or "standalone"


def _this_name(state) -> str:
    return (_link(state).get("this_mac") or {}).get("name") or ""


def _main_of(state) -> dict:
    """The Main Mac's entry of `link.macs` ({"ref", "name", …}), or {}."""
    link = _link(state)
    entry = next((m for m in link.get("macs") or () if isinstance(m, dict) and m.get("role") == "main"), None)
    return entry or link.get("main") or {}


def _list(state) -> dict:
    needs = (state or {}).get("needs")
    return needs if isinstance(needs, dict) else {"count": 0, "items": []}


def _items(state) -> list:
    return [item for item in _list(state).get("items") or () if isinstance(item, dict)]


def _item(state, kind, provider=None):
    return next((item for item in _items(state) if item.get("kind") == kind
                 and (provider is None or item.get("provider") == provider)), None)


def _rows(state, provider) -> list:
    return [a for a in (state or {}).get("accounts") or () if isinstance(a, dict) and a.get("provider") == provider]


def _agy_rows(state) -> list:
    """Antigravity's accounts, each with the `provider` the other apps' rows have: the server's have none
    (contract.py `_AGY_ACCOUNT_KEYS`), and the menu reads it for their number and for whether they are signed out."""
    block = ((state or {}).get("providers") or {}).get("antigravity") or {}
    accounts = [{**a, "provider": "antigravity"} for a in block.get("accounts") or () if isinstance(a, dict)]
    return accounts if block.get("installed") or any(a.get("saved") for a in accounts) else []


def active_account(state, provider="claude_cli"):
    """The account `provider`'s app is on, on the Mac the state describes (None when there is none)."""
    return next((a for a in _rows(state, provider) if a.get("active")), None)


def _display(state) -> str:
    return "used" if ((state or {}).get("settings") or {}).get("usage_display") == "used" else "left"


def _pool(state):
    pool = (((state or {}).get("providers") or {}).get("claude_cli") or {}).get("pool")
    return pool if isinstance(pool, dict) and pool.get("counted") else None


def _room(pool):
    """The smaller of the pool's two numbers, or None when neither is known."""
    numbers = [pool.get(key) for key in ("five_left", "week_left") if pool and _num(pool.get(key))]
    return min(numbers) if numbers else None


def _ring_view(state, main):
    """The state whose pool the ring shows: the Main Mac's view on a Linked Mac, else this Mac's own (SPEC §8.4)."""
    return main if _role(state) == "linked" and main is not None else state


def _codex_ring(state, main):
    """Codex follows this Mac's workspace. The Claude Code pool belongs to the Main Mac."""
    source = ((state or {}).get("settings") or {}).get("menu_bar_source", "auto")
    return source == "codex" or (source == "auto" and not _rows(_ring_view(state, main), "claude_cli")
                                 and bool(_rows(state, "codex")))


def _needing(state) -> int:
    """How many things need the owner on any linked Mac: the server's counts, never counted here (P9 §7), as the window
    counts them in every view, its picker (`asks` in macs.js) and the line under the name: this Mac's, and each other
    Mac's that it can talk to. A Mac that can't be reached has no number there: neither what it last said nor that it
    can't be reached is counted (its view's line says when it was last heard; on a Linked Mac `link_down` stands in that
    view, not in this Mac's own list). Nor is the count of a Mac this one can't talk to because of its version: what
    needs doing about the gap stands in the list of the Mac that must update (DESIGN §0 points 24 to 26)."""
    macs = [m for m in _link(state).get("macs") or () if isinstance(m, dict)]
    if _role(state) in ("main", "linked") and macs:
        return sum(m["needs"] for m in macs if _num(m.get("needs")) and m["needs"] > 0
                   and (m.get("this") is True or m.get("state") == "ok"))
    count = _list(state).get("count")
    return count if _num(count) and count > 0 else 0


def _old(state, view, now, *, codex=False):
    """How long ago what the ring shows was read, once that is over an hour (also while the Main Mac can't be
    reached); else None."""
    link = _link(state)
    if _role(state) == "linked" and not codex:
        connection = link.get("connection") or {}
        if connection.get("state") == "offline":
            heard = connection.get("heard_at")
            return now - heard if _num(heard) else STALE_AFTER + 1
        deck = (link.get("deck") or {}).get("at")
        if _num(deck) and now - deck > STALE_AFTER:
            return now - deck
    account = active_account(state, "codex") if codex else active_account(view)
    read = (account or {}).get("last_good_at")
    return now - read if _num(read) and now - read > STALE_AFTER else None


# ---- an account's limits, as its card counts them (model.js) ----

def _left(window, account, now):
    """What is left of `window` at `now`, in per cent, or None when it isn't known (model.js fromWindow)."""
    if window.get("blocked") == "locked" or (account.get("provider") == "codex" and window.get("blocked")):
        return 0.0
    if not window.get("started", True):
        return 100.0
    reset, read = window.get("reset"), account.get("last_good_at") or 0
    if _num(reset) and reset <= now and read < reset:
        return None                     # resetting, or a refill nobody has seen yet
    if window.get("severity") == "out":
        return 0.0
    if _num(window.get("left")):
        return min(100.0, max(0.0, float(window["left"])))
    if _num(window.get("used")):
        return min(100.0, max(0.0, 100.0 - float(window["used"])))
    return None


def _name(window) -> str:
    """The limit's name inside a sentence: "5-hour", "weekly", "Fable 5.1 weekly"."""
    if window.get("kind") == "session" and not window.get("model"):
        return WORDS["windows.five"]
    if window.get("kind") == "weekly" and not window.get("model"):
        return _inside(WORDS["windows.week"])
    return _inside(window.get("label") or window.get("short") or "")


def _inside(name) -> str:
    """A limit's name inside a sentence (switch.js limitName): "weekly", "Fable 5.1 weekly"."""
    return re.sub(r"^Weekly", "weekly", name)


@dataclass(frozen=True)
class Limit:
    name: str
    left: float | None
    reset: float | None
    severity: str
    locked: bool = False


def limits(account, now) -> list:
    """The account's limits that bind it: its windows, and those of its other windows that gate it."""
    found = []
    for window in [*(account.get("windows") or ()), *(w for w in account.get("other_windows") or () if w.get("gates"))]:
        if isinstance(window, dict):
            codex = account.get("provider") == "codex"
            if codex and window.get("kind") not in ("session", "weekly"):
                continue
            name = _inside(window["label"]) if codex and window.get("label") else _name(window)
            found.append(Limit(name, _left(window, account, now), window.get("reset") if _num(window.get("reset"))
                               else None, window.get("severity") or "unknown", window.get("blocked") == "locked"))
    return found


def tightest(account, now):
    """The limit that binds (model.js tightest): of those that are out, the one that resets last; else the one with the
    least left. None when nothing is known, or for an account not signed in."""
    if account.get("state") == "needs_signin":
        return None
    if account.get("provider") == "antigravity":
        found = agy_tightest(account.get("usage"), now)
        if found is None:
            return None
        group, bucket = found
        name = WORDS["windows.gemini"] if re.search("gemini", group, re.IGNORECASE) else group
        left = max(0.0, min(100.0, float(bucket["remaining"]) * 100))
        return Limit(name, left, bucket.get("resets_at"), "out" if left <= OUT else "plenty")
    known = [one for one in limits(account, now) if one.left is not None]
    out = [one for one in known if one.left <= OUT]
    if out:
        return max(out, key=lambda one: math.inf if one.locked or one.reset is None else one.reset)
    return min(known, key=lambda one: one.left) if known else None


def _number(left, display) -> int:
    return js_round(left) if display == "left" else js_round(100 - left)


def _unit(display) -> str:
    return "used" if display == "used" else "left"


def line_ring(limit) -> Ring:
    """The ring of an account's card at its tightest limit: ink, amber or red."""
    if limit is None or limit.left is None:
        return Ring("muted", 0, False)             # nothing read yet: the faint track alone
    left = limit.left
    steps = STEPS if left >= 100 else 0 if left <= OUT else min(STEPS - 1, max(1, round(left / 100 * STEPS)))
    tone = "alarm" if left <= OUT else TONES.get(limit.severity, "plenty")
    return Ring("plenty" if tone == "muted" else tone, steps, False)


# ---- the status item ----

def ring_for(state, now, main=None) -> Ring:
    """The Claude Code pool or the active Codex workspace. Dim when over an hour old,
    with a dot while something needs the owner, whatever the ring shows."""
    view = _ring_view(state, main)
    dot = _needing(state) > 0
    if _codex_ring(state, main):
        account = active_account(state, "codex")
        limit = tightest(account, now) if account else None
        if limit is None or limit.left is None:
            return Ring("muted", 0, dot, dashed=True)
        ring = line_ring(limit)
        old = _old(state, view, now, codex=True)
        return Ring("muted" if old is not None else ring.tone, STEPS if limit.left <= OUT else ring.steps, dot)
    if _item(view, "all_out") is not None:
        return Ring("alarm", STEPS, dot)
    room = _room(_pool(view))
    if room is None or (_role(state) == "linked" and main is None):
        return Ring("muted", STEPS, dot)
    steps = STEPS if room >= 100 else 0 if room <= 0 else min(STEPS - 1, max(1, round(room / 100 * STEPS)))
    return Ring("muted" if _old(state, view, now) is not None else "plenty", steps, dot)


def title_runs(state, now, main=None) -> tuple[tuple[str, str], ...]:
    """The text beside the ring: "Out until 14:20" while every Claude Code account is out, else nothing."""
    out = None if _codex_ring(state, main) else _item(_ring_view(state, main), "all_out")
    at = ((out or {}).get("args") or {}).get("at")
    return ((t("bar.out", clock=clock(at, now)), "value"),) if out is not None and _num(at) else ()


def title_text(state, now, main=None) -> str:
    return "".join(text for text, _role in title_runs(state, now, main))


def tooltip(state, now, main=None) -> str:
    """How many things need the owner, the account in use and the room (DESIGN §6.1)."""
    view = _ring_view(state, main)
    codex = _codex_ring(state, main)
    out = _item(view, "all_out")
    if codex:
        active = active_account(state, "codex")
        if active:
            words = f"Codex · {_entry_words(active, now, _display(state))}"
            limit = tightest(active, now)
            if limit and limit.left is not None and limit.left > OUT and not active.get("restriction"):
                words += f" ({limit.name})"
                if limit.reset and limit.reset > now:
                    words += f" · resets in {countdown_text(limit.reset - now)}"
        else:
            words = t("bar.none", app=WORDS["app.codex"])
    elif out is not None:
        args = out.get("args") or {}
        words = t("bar.tipOut", label=args.get("label") or "", clock=clock(args["at"], now)) if _num(args.get("at")) \
            else t("bar.tipOut", label="", clock="").split(".")[0] + "."
    else:
        words = _tip(view, _main_of(state).get("name") if _role(state) == "linked" and main is not None else None)
    needing = _needing(state)
    if needing:
        words = f"{t('bar.tipNeedsOne') if needing == 1 else t('bar.tipNeeds', n=needing)}. {words}" if words else \
            (t("bar.tipNeedsOne") if needing == 1 else t("bar.tipNeeds", n=needing))
    old = _old(state, view, now, codex=codex)
    if old is not None and words:
        words += "\n" + t("toolbar.updated", age=f"{age(old)} ago")
    return words or APP_NAME


def _tip(view, mac=None) -> str:
    """"Claude Code: Alpha in use · room across 9 accounts: 5-hour 77%, weekly 58%", without what isn't known. On a
    Linked Mac `mac` names the Main Mac, whose terminals these are: "Mac Studio’s terminals: Alpha · room across …"."""
    if not _rows(view, "claude_cli"):
        return ""
    active = active_account(view)
    using, room = WORDS["bar.tipOn" if mac else "bar.tip"].split(" · ", 1)
    if active:
        first = using.replace("{mac}", mac or "").replace("{label}", active.get("label") or "")
    else:
        first = t("bar.noneOn", mac=mac) if mac else t("bar.none", app=WORDS["app.claude_cli"])
    pool = _pool(view)
    if pool is None:
        return first
    five, week = pool.get("five_left"), pool.get("week_left")
    if not _num(five):
        room = room.replace("5-hour {five}%, ", "")
    if not _num(week):
        room = room.replace(", weekly {week}%", "")
    room = room.replace("{n}", str(pool.get("counted"))).replace("{five}", str(js_round(five) if _num(five) else "")) \
        .replace("{week}", str(js_round(week) if _num(week) else ""))
    return _one(f"{first} · {room}")


# ---- the menu ----

@dataclass
class Section:
    """One Mac's part of the menu."""
    name: str               # the Mac's name
    view: dict | None       # the state its lines come from
    ref: str | None = None  # the Mac's ref (None for a Mac that isn't linked)
    this: bool = True       # the Mac the owner sits at
    linked: bool = False    # Macs are linked
    remote: bool = False    # the Main Mac, seen from a Linked Mac: its commands carry its `mac`
    entry: dict | None = None   # its entry of `link.macs`
    holder: bool = False    # a Linked Mac seen from the Main Mac: its lines are what it holds


def sections(state, main=None) -> list:
    """The menu's sections in the order of `link.macs`: on a Linked Mac the Main Mac and itself, on the Main Mac
    itself and every Linked Mac (SPEC §8.4); one for a Mac that isn't linked."""
    link = _link(state)
    macs = [m for m in link.get("macs") or () if isinstance(m, dict)]
    role = _role(state)
    if role not in ("main", "linked") or not macs:
        return [Section(_this_name(state) or APP_NAME, state)]
    found = []
    for mac in macs:
        name = mac.get("name") or ""
        if mac.get("this"):
            found.append(Section(name, state, mac.get("ref"), True, True, entry=mac))
        elif role == "linked" and mac.get("role") == "main":
            found.append(Section(name, main, mac.get("ref"), False, True, remote=True, entry=mac))
        elif role == "main":
            found.append(Section(name, state, mac.get("ref"), False, True, entry=mac, holder=True))
    return found


class Targets(dict):
    """What each numbered menu command does: command -> (kind, arguments)."""

    def add(self, kind: str, **args) -> int:
        command = TARGET_FIRST + len(self)
        self[command] = (kind, args)
        return command


def menu_model(state, now, *, main=None, start_on_login=None, notifications=None):
    """(items, targets): the menu, built from the cached snapshots only (opening it never starts a refresh). Switches
    are off while any action is in progress on that Mac. `start_on_login` and `notifications` are 2.3.0's: they live
    in Settings now (DESIGN §6.2)."""
    del start_on_login, notifications
    targets = Targets()
    items = []
    lists = [state] + ([main] if main is not None else [])
    for section in sections(state, main):
        items += _section(section, state, now, targets, lists)
    items += [SEPARATOR, MenuItem(WORDS["bar.open"], OPEN, key="o"),
              MenuItem(WORDS["bar.openBrowser"], OPEN_IN_BROWSER, key="o", alternate=True), SEPARATOR,
              MenuItem(WORDS["bar.refresh"], REFRESH, key="r"), MenuItem(WORDS["bar.settings"], SETTINGS, key=",")]
    # The update is offered once: where a section says this Mac must update, its line does it (as the window's toolbar
    # leaves its button out while the page has one, DESIGN §0 point 25).
    if not any(kind == "update" for kind, _ in targets.values()):
        items += _update_items((state or {}).get("update"))
    items += [SEPARATOR, MenuItem(WORDS["bar.quit"], QUIT, key="q")]
    return tuple(items), targets


def _update_items(update) -> list:
    """"Update to X…" while a newer release is offered, else Check for Updates… where this copy checks at all (off
    while checking is off or under way)."""
    if not isinstance(update, dict) or update.get("status") in (None, "unavailable"):
        return []
    if update.get("available") and update.get("latest"):
        return [MenuItem(t("bar.update", version=update["latest"]), UPDATE)]
    return [MenuItem(WORDS["bar.check"], CHECK_UPDATES, enabled=bool(update.get("enabled")) and not update.get("checking"))]


def _down(section, state):
    """The item `link_down` when the section is the Main Mac and it can't be reached, else None."""
    if not section.remote:
        return None
    down = _item(state, "link_down") or _item(section.view, "link_down")
    if down is None and (_link(state).get("connection") or {}).get("state") == "offline":
        down = {"kind": "link_down", "args": {"heard_at": (_link(state).get("connection") or {}).get("heard_at")},
                "actions": []}
    return down


def _version_gap(section, lists):
    """The `link_version` item that says the section's Mac needs an update, from any list the menu reads. (`macs[].state`
    can't say which of two Macs it is.)"""
    for view in lists:
        for item in _items(view):
            if item.get("kind") == "link_version" and (item.get("args") or {}).get("mac") == section.name:
                return item
    return None


def _older(one, other) -> bool:
    """Whether version `one` ("2.4.0") comes before `other`; False when either can't be read."""
    try:
        return tuple(int(part) for part in str(one).split(".")) < tuple(int(part) for part in str(other).split("."))
    except ValueError:
        return False


def _behind(state):
    """While two linked Macs run versions that can't talk, the name of the one that must update: the older one, which
    `macs[].state` alone can't say (it marks the Mac this one can't talk to). None when no versions are apart."""
    macs = [m for m in _link(state).get("macs") or () if isinstance(m, dict)]
    other = next((m for m in macs if m.get("state") == "update_needed"), None)
    if other is None:
        return None
    me = next((m for m in macs if m.get("this")), None)
    return (me if me is not None and _older(me.get("version"), other.get("version")) else other).get("name")


def _header(section, state, lists) -> str:
    name = t("bar.thisMac", mac=section.name) if section.linked and section.this else section.name
    entry = section.entry or {}
    if _down(section, state) is not None or (section.holder and entry.get("state") == "offline"):
        return t("bar.offline", mac=section.name)
    if _version_gap(section, lists) or (section.linked and section.name == _behind(state)):
        return t("bar.updateNeeded", mac=section.name)
    if section.holder:
        count = entry.get("needs") if _num(entry.get("needs")) else 0
    else:
        if _item(section.view, "all_out") is not None:
            return t("bar.allOut", name=name)
        count = _list(section.view).get("count") if _num(_list(section.view).get("count")) else 0
    if count:
        return t("bar.needsOne", name=name) if count == 1 else t("bar.needs", name=name, n=count)
    return name


def _section(section, state, now, targets, lists) -> list:
    items = [MenuItem(_header(section, state, lists), header=True, enabled=False)]
    down = _down(section, state)
    if down is not None:
        heard = (down.get("args") or {}).get("heard_at")
        if _num(heard):
            items.append(MenuItem(t("bar.heard", clock=clock(heard, now), age=age(now - heard)), enabled=False))
        retry = next((b for b in down.get("actions") or () if b.get("id") == "try_again"), None)
        command = targets.add("act", name=(retry or {}).get("name") or "link-retry", args=(retry or {}).get("args") or {},
                              mac=None)
        items.append(MenuItem(WORDS["bar.tryAgain"], command))
        return items
    if section.view is None:            # the Main Mac's view hasn't come yet
        return items
    if section.remote and (_link(state).get("connection") or {}).get("state") == "update_needed" and _behind(state):
        # As the window shows that Mac: one sentence, naming the Mac that must update (DESIGN §0 point 24, M4).
        return items + [MenuItem(t("bar.updateFirstLong", mac=_behind(state)), enabled=False)]
    if section.holder:
        return items + _held(section, state, now, targets)
    items += _commands(section, state, targets)
    gap = _version_gap(section, lists) if section.this else None
    if gap and any(button.get("id") == "update" for button in gap.get("actions") or ()):
        items.append(MenuItem(t("bar.updateMac", mac=section.name), targets.add("update")))     # only on the Mac itself
    lines = [line for line in (_app_line(section, state, provider, now, targets) for provider in APPS) if line]
    items += lines
    pool = _pool(section.view)
    if pool is not None and not (section.linked and _role(state) == "linked" and section.this):
        items.append(MenuItem(_room_line(pool, _display(section.view)), enabled=False))
    return items


def _room_line(pool, display) -> str:
    """"Across 9 accounts: 5-hour 77%, weekly 58% left", without a number nobody knows."""
    five, week = pool.get("five_left"), pool.get("week_left")
    text = WORDS["bar.room"]
    if not _num(five):
        text = text.replace("5-hour {five}%, ", "")
    if not _num(week):
        text = text.replace(", weekly {week}%", "").replace("weekly {week}% ", "")
    shown = (lambda value: js_round(value) if display == "left" else js_round(100 - value))
    return _one(text.replace("{n}", str(pool.get("counted"))).replace("{five}", str(shown(five)) if _num(five) else "")
                .replace("{week}", str(shown(week)) if _num(week) else "").replace("{unit}", _unit(display)))


def _one(text) -> str:
    """The deck's "{n} accounts" said of one account."""
    return re.sub(r"\b1 accounts\b", "1 account", text)


# What the menu offers of the list, by button id (P9 §7): the kind it must come from, if only one.
TAKEN = {"use_here": None, "join": None, "recover": None, "sign_in": None, "renew": None, "use_reset": None,
         "accept": "added", "remove": "added", "cancel": "switching", "try_again": "link_down", "update": "link_version"}
PAIRS = (("use_here", "join"), ("accept", "remove"))


def _commands(section, state, targets) -> list:
    """The things to do about what needs the owner on this Mac, in the list's order. A button that would be off is left
    out: on a Linked Mac in the Main Mac's section every `there` one, and every `any` one while requests can't go."""
    remote_ok = bool(_link(state).get("remote_actions"))
    found, said = [], set()
    # An account another Mac added is named by its e-mail; two with the same one (a Claude and a ChatGPT login) by app too.
    emails = [(item.get("args") or {}).get("email") for item in _items(section.view) if item.get("kind") == "added"]
    twice = {email for email in emails if email and emails.count(email) > 1}
    for item in _items(section.view):
        for button in item.get("actions") or ():
            ident = button.get("id")
            if ident not in TAKEN or TAKEN[ident] not in (None, item.get("kind")) or ident == "update":
                continue
            where = button.get("where")
            if section.remote and (where == "there" or (where == "any" and not remote_ok)):
                continue
            text = _command_words(ident, item, twice)
            if not text or text in said:
                continue
            said.add(text)
            mac = section.ref if section.remote and where != "here" else None
            if button.get("type") == "action":
                command = targets.add("act", name=button.get("name"), args=button.get("args") or {}, mac=mac)
            else:
                # The window opens on the Mac of the list, which on a Linked Mac isn't always the one it shows first.
                command = targets.add("press", key=item.get("key"), id=ident, mac=section.ref if section.linked else None)
            found.append((ident, item.get("key"), MenuItem(text, command)))
    # A pair goes together or not at all (P9 §7): the two ways out of a copied Mac, never Use Them Here alone; and for
    # each account another Mac added, Use It Here and Remove, never the one without the other.
    for pair in PAIRS:
        for key in {key for ident, key, _ in found if ident in pair}:
            if len({ident for ident, other, _ in found if other == key and ident in pair}) < len(pair):
                found = [one for one in found if one[1] != key or one[0] not in pair]
    return [one for *_, one in found]


def _command_words(ident, item, twice=frozenset()) -> str | None:
    args = item.get("args") or {}
    accounts = [a for a in args.get("accounts") or () if isinstance(a, dict)]
    n = args.get("n") if _num(args.get("n")) else len(accounts)
    label = (accounts[0].get("label") if accounts else args.get("label")) or ""
    if ident == "sign_in":
        return t("bar.signIn", label=label) if n <= 1 else t("bar.signInMany", n=n)
    if ident == "renew":
        return t("bar.renewOne", label=label) if n <= 1 else t("bar.renew", n=n)
    if ident == "recover":
        return WORDS["bar.recover"]
    if ident == "use_reset":
        return WORDS["bar.useReset"]
    if ident == "cancel":
        return t("bar.cancel", label=args.get("label") or "", app=WORDS.get(f"app.{item.get('provider')}", ""))
    if ident == "try_again":
        return WORDS["bar.tryAgain"]
    if ident == "update":
        return t("bar.updateMac", mac=args.get("mac") or "")
    if ident == "use_here":
        return t("bar.useHere", mac=args["mac"]) if args.get("mac") else WORDS["bar.useHereCopied"]
    if ident == "join":
        return WORDS["bar.join"]
    if ident in ("accept", "remove"):
        # By the e-mail the provider showed, never by the label the other Mac chose; without it, neither (P9 §7).
        app, email = WORDS.get(f"app.{item.get('provider')}"), args.get("email")
        if not email or not app:
            return None
        key = "bar.accept" if ident == "accept" else "bar.removeAdded"
        return t(f"{key}App" if email in twice else key, email=email, app=app)
    return None


def _what(provider) -> str:
    return WORDS["bar.terminals"] if provider == "claude_cli" else WORDS[f"app.{provider}"]


def _app_line(section, state, provider, now, targets):
    """An app's line: the account it is on with that account's ring, and its submenu; None for an app with no
    accounts."""
    view, app = section.view, WORDS[f"app.{provider}"]
    rows = _agy_rows(view) if provider == "antigravity" else _rows(view, provider)
    if not rows:
        return None
    display = _display(view)
    switching = _item(view, "switching", provider)
    if switching is not None:
        args = switching.get("args") or {}
        return MenuItem(t("bar.switching", app=app, label=args.get("label") or ""), enabled=False,
                        ring=Ring("muted", 0, False, dashed=True))
    active = next((a for a in rows if a.get("active")), None)
    out = _item(view, "all_out") if provider == "claude_cli" else None
    out_args = (out or {}).get("args") or {}
    if out is not None and _num(out_args.get("at")):
        text, ring = t("bar.waits", app=app, label=out_args.get("label") or "", clock=clock(out_args["at"], now)), \
            Ring("alarm", STEPS, False)
    elif active is None:
        text, ring = t("bar.noneThere" if section.remote else "bar.none", app=app), Ring("muted", 0, False, dashed=True)
    elif _signed_out(active):
        text, ring = t("bar.lineSignedOut", app=app, label=_label(active)), Ring("muted", 0, False, dashed=True)
    else:
        limit = tightest(active, now)
        ring = line_ring(limit)
        text = f"{app}: {_label(active)}" if limit is None or limit.left is None else t(
            "bar.line", app=app, label=_label(active), value=_number(limit.left, display), unit=_unit(display),
            limit=limit.name)
    entries = _entries(section, state, provider, rows, active, now, targets)
    return MenuItem(text, submenu=tuple(entries) if len(entries) > 1 else (), ring=ring)


def _label(account) -> str:
    return account.get("label") or account.get("email") or ""


def _signed_out(account) -> bool:
    if account.get("provider") == "antigravity":
        return (account.get("error") or {}).get("code") == "reauth_required" or (
            account.get("saved") and not account.get("switchable"))
    return account.get("state") == "needs_signin"


def _next_up(view, provider="claude_cli"):
    """The account auto-switch would go to next: the first of `next_up` that nothing skips."""
    autoswitch = ((((view or {}).get("providers") or {}).get(provider) or {}).get("autoswitch") or {})
    if provider == "codex":
        return autoswitch.get("next_up") if autoswitch.get("enabled") else None
    return next((one.get("id") for one in autoswitch.get("next_up") or () if isinstance(one, dict) and not one.get("skip")),
                None)


def _entry_words(account, now, display, *, next_up=None, why=None) -> str:
    """"Beta · 90% left · next up"; with `why`, why its line is off in place of its number: "Kappa · held by MacBook
    Air"."""
    label = _label(account)
    if account.get("provider") == "codex" and account.get("workspace"):
        label += f" · {account['workspace']}"
    if why:
        return f"{label} · {why}"
    if _signed_out(account):
        return t("bar.signedOut", label=label)
    if account.get("in_use_on") and not account.get("active"):
        return t("bar.inUseOn", label=label, mac=account["in_use_on"])
    limit = tightest(account, now)
    if limit is None or limit.left is None:
        return label
    if account.get("restriction"):
        return f"{label} · {account['restriction']}"
    if limit.left <= OUT:
        if limit.reset is not None and limit.reset > now:
            return t("bar.accountOut", label=label, when=f"in {countdown_text(limit.reset - now)}")
        return WORDS["bar.accountOut"].split(", back")[0].replace("{label}", label)
    text = t("bar.account", label=label, value=_number(limit.left, display), unit=_unit(display))
    if account.get("provider") in ("claude_cli", "codex") and account.get("id") == next_up:
        text += f" · {WORDS['bar.next']}"
    if account.get("excluded"):
        text += f" · {WORDS['bar.leftOut']}"
    return text


# A job no longer holds its Mac's one place for a job in these phases (operations.py TERMINAL_PHASES, model.js OVER).
_OVER = frozenset({"done", "unconfirmed", "failed", "cancelled", "needs_reconfirm"})


def _busy(view):
    """Why nothing switches on the Mac `view` describes while an action runs there, in the window's words: that Mac's
    server takes one action at a time (operations.py) and every app's plan is blocked meanwhile. None when none runs."""
    pending = (view or {}).get("pending")
    if not isinstance(pending, dict) or pending.get("phase") in _OVER:
        return None
    app = WORDS.get(f"app.{pending.get('provider')}")
    return t("bar.waitsSwitch", app=app) if pending.get("kind") == "switch" and app else WORDS["bar.waitsAction"]


def _waits(account) -> bool:
    """An account another Mac added, which nothing switches to until the owner accepts it (model.js `waits`)."""
    brought = account.get("brought")
    return isinstance(brought, dict) and brought.get("accepted") is not True


def _plain(sentence) -> str:
    """A sentence as a menu line or header: without its full stop."""
    return re.sub(r"\.$", "", (sentence or "").strip())


_LOWER = re.compile(r"^(In use|Held|Moving|Coming|Waiting|Copied|Kept|Goes|Added)\b")


def _why_off(account, state, borrowing):
    """Why an account's line is off, in the window's words (its row's note: `place_text`, `lend_block`, "Added on …"),
    or None when the line's own words say it (signed out, in use on, out) or nothing does."""
    if _signed_out(account) or account.get("in_use_on"):
        return None
    if borrowing and account.get("lend_block"):
        return _plain(account["lend_block"])
    if not borrowing and _waits(account):
        mac = next((m.get("name") for m in _link(state).get("macs") or ()
                    if isinstance(m, dict) and m.get("ref") == account["brought"].get("mac") and m.get("name")), None)
        return t("bar.addedOn", mac=mac) if mac else WORDS["bar.addedOnSome"]
    if account.get("place_text"):
        text = _plain(account["place_text"])
        return text[0].lower() + text[1:] if _LOWER.match(text) else text
    if account.get("health") == "on_hold":
        return WORDS["bar.onHold"]
    if account.get("saved") is False:
        return WORDS["bar.notSaved"]
    return None


def _covering(state, provider, rows, borrowing):
    """A reason that covers the list: said once, in the header, and on no line (DESIGN §0 point 28), found as the
    window's `covering` (accounts.js) finds it. On a Linked Mac's own list of an app the Main Mac lends, the Main Mac's
    stop for the app (`link.lend[app].why`, with no pick) when every account it blocks has it; on any other, the copy
    that accounts came with. Only where it covers a line besides the one in use: (header, covers(account)), or None."""
    if borrowing:
        lend = (_link(state).get("lend") or {}).get(provider) or {}
        why, blocked = lend.get("why"), [a for a in rows if a.get("lend_block")]
        if lend.get("pick") or not why or not blocked or any(a["lend_block"] != why for a in blocked):
            return None
        found = _plain(why), lambda account: account.get("lend_block") == why
    else:
        notice = _link(state).get("notice") or ()
        copied = next((n for n in (notice if isinstance(notice, list) else [notice])
                       if isinstance(n, dict) and n.get("kind") == "copied"), None)
        mac = ((copied or {}).get("args") or {}).get("mac")
        found = (t("bar.copiedOff", mac=mac) if mac else WORDS["bar.copiedOffSome"],
                 lambda account: bool(account.get("place_text")) and not account.get("place"))
    return found if any(not a.get("active") and found[1](a) for a in rows) else None


def _entries(section, state, provider, rows, active, now, targets) -> list:
    """The app's submenu: its header, every account with the one in use checked, and on a Linked Mac's own section
    Give Back and Keep It Here for the one in use there. The menu follows the window (DESIGN §0 point 24): a line is
    off only where the window's button is, and it says why in the window's words; when every line is off for one
    reason (an action runs on that Mac, a version gap, the Main Mac takes no requests), the header says it once."""
    view, display = section.view, _display(section.view)
    borrowing = _role(state) == "linked" and section.this and provider in SHARED
    connection = _link(state).get("connection") or {}
    down = borrowing and (_item(state, "link_down") is not None or connection.get("state") == "offline")
    main_name = _main_of(state).get("name") or ""
    if down:
        entries = [MenuItem(t("bar.noSwitching", main=main_name), header=True, enabled=False)]
    else:
        busy = _busy(view)
        remote_ok = not section.remote or bool(_link(state).get("remote_actions"))
        behind = _behind(state) if connection.get("state") == "update_needed" else None
        whole = (None if borrowing else busy) or (
            t("bar.updateFirst", mac=behind) if behind and (borrowing or not remote_ok) else None) or (
            None if remote_ok else _plain(connection.get("text")) or None)
        covers = None if whole else _covering(state, provider, rows, borrowing)
        next_up = _next_up(view, provider)
        lines = []
        for account in rows:
            if account.get("active"):
                lines.append((account, None, None))
                continue
            if borrowing and "use_here" in (account.get("link_actions") or ()) and not behind:
                command = targets.add("borrow", provider=provider, id=account.get("id"), label=_label(account),
                                      swap_for=(active or {}).get("id") if active and active.get("remote") else None)
            elif ((not borrowing or account.get("place") == "here") and account.get("switchable")
                  and account.get("saved", True) and not busy and remote_ok and not _signed_out(account)
                  and not account.get("in_use_on") and not _waits(account)):
                # As the window's Switch (model.js `way`): on a Linked Mac also a sign-in that is here already.
                command = targets.add("switch", provider=provider, id=account.get("id"), mac=section.ref if section.remote
                                      else None, name=section.name if section.linked else None)
            else:
                command = 0
            lines.append((account, command, None if command or whole or (covers and covers[1](account))
                          else _why_off(account, state, borrowing)))
        off = [why for account, command, why in lines if not account.get("active") and not command]
        others = [one for one in lines if not one[0].get("active")]
        # A Linked Mac's own lines that are all off for the same reason of the Main Mac's: said once.
        if not whole and not covers and borrowing and others and len(off) == len(others) and off[0] and len(set(off)) == 1:
            whole, lines = off[0], [(account, command, None) for account, command, _ in lines]
        header = whole or (covers and covers[0]) or (t("bar.switchToOn", mac=section.name, what=_what(provider)) if section.linked else
                           t("bar.switchTo", what=_what(provider)))
        entries = [MenuItem(header, header=True, enabled=False)]
        for account, command, why in lines:
            if provider == "codex" and not section.remote and not borrowing and account["id"] in (
                    (view.get("settings") or {}).get("codex_excluded") or ()):
                account = {**account, "excluded": True}
            text = _entry_words(account, now, display, next_up=next_up, why=why)
            entries.append(MenuItem(text, checked=True) if account.get("active") else
                           MenuItem(text, command, enabled=bool(command)))
    if borrowing and active is not None:
        actions = active.get("link_actions") or ()
        label = _label(active)
        if "give_back" in actions:
            entries.append(MenuItem(t("bar.giveBack", label=label), targets.add(
                "give_back", provider=provider, account=active.get("id"), label=label)))
        if "keep_here" in actions or "stop_keeping" in actions:
            kept = "stop_keeping" in actions
            entries.append(MenuItem(t("bar.keep", label=label), targets.add("keep", account=active.get("id"), keep=not kept),
                                    checked=kept))
    return entries


def _held(section, state, now, targets) -> list:
    """A Linked Mac seen from the Main Mac: a line for each account it holds, with Ask for It Back. While the two run
    versions that can't talk, the ask can't reach that Mac: it is off, under the window's reason, the name of the Mac
    that must update (DESIGN §0 points 24 and 27)."""
    lines, display = [], _display(state)
    behind = _behind(state) if (section.entry or {}).get("state") == "update_needed" else None
    accounts = {a.get("id"): a for a in (state or {}).get("accounts") or () if isinstance(a, dict)}
    for hold in (section.entry or {}).get("holds") or ():
        if isinstance(hold, dict):
            account = accounts.get(hold.get("account"))
        else:                           # older states named the account by its label
            account = next((a for a in accounts.values() if a.get("label") == hold and a.get("provider") in SHARED), None)
        if account is None:
            continue
        app = WORDS[f"app.{account.get('provider')}"]
        limit = tightest(account, now)
        text = f"{app}: {_label(account)}" if limit is None or limit.left is None else t(
            "bar.line", app=app, label=_label(account), value=_number(limit.left, display), unit=_unit(display),
            limit=limit.name)
        actions = account.get("link_actions") or ()
        submenu = ()
        if "ask_back" in actions or "never_mind" in actions:
            asked = "never_mind" in actions
            ask = t("bar.askBack", mac=section.name, label=_label(account))
            submenu = (MenuItem(t("bar.updateFirst", mac=behind), header=True, enabled=False),
                       MenuItem(ask, enabled=False, checked=asked)) if behind else (
                MenuItem(ask, targets.add("recall", account=account.get("id"), on=not asked), checked=asked),)
        lines.append(MenuItem(text, submenu=submenu, ring=line_ring(limit)))
    return lines


# ---- consent prompts (the dashboard's sheets, DESIGN §6.4) ----

def _sections(*parts) -> str:
    return "\n\n".join(" ".join(part) for part in parts if part)


TITLES = {"claude_cli": ("sheet.switchTerminals", "sheet.switchTerminalsOn"), "codex": ("sheet.switchCodex",
          "sheet.switchCodexOn"), "claude": ("sheet.switchDesktop", "sheet.switchDesktopOn"),
          "antigravity": ("sheet.switchAgy", "sheet.switchAgyOn")}


def _title(provider, label, mac) -> str:
    plain, on = TITLES.get(provider, TITLES["codex"])
    return t(on, mac=mac, label=label) if mac else t(plain, label=label)


def _working(plan) -> tuple[list, int]:
    """(the Code sessions that are working or of unknown status, how many there are)."""
    running = plan.get("running") or {}
    sessions = [s for s in running.get("sessions") or () if s.get("status") != "idle"]
    return sessions, max(len(sessions), (running.get("busy") or 0) + (running.get("unknown") or 0))


def _now_after(plan, view, now) -> list:
    """"Now: Alpha, 5-hour 62% left, weekly 70% left. After: Gamma, …", from the rows the plan names."""
    display = _display(view)
    rows = {a.get("id"): a for a in (view or {}).get("accounts") or () if isinstance(a, dict)}

    def said(word, one):
        if not one:
            return None
        row = rows.get(one.get("id")) or one
        parts = [f"{limit.name} {_number(limit.left, display)}% {_unit(display)}" for limit in limits(row, now)
                 if limit.left is not None and limit.name in (WORDS["windows.five"], _inside(WORDS["windows.week"]))]
        return f"{WORDS[word]}: {', '.join([one.get('label') or _label(row), *parts])}."
    return [line for line in (said("sheet.now", plan.get("current")), said("sheet.after", plan.get("target"))) if line]


def _sessions_line(sessions) -> str:
    """"Running now: “Refactor billing” (working), “Docs pass” (idle).\""""
    status = {"busy": WORDS["sheet.working"], "idle": WORDS["sheet.idle"]}
    names = ", ".join(f"“{s.get('name')}” ({status.get(s.get('status'), WORDS['plan.unknown'])})" for s in sessions[:4])
    more = f" and {len(sessions) - 4} more" if len(sessions) > 4 else ""
    return f"{WORDS['sheet.sessionsRunning']}: {names}{more}."


def _consumers_line(consumers) -> str:
    """"Running now: Codex in a terminal (working).", as the page names them (plans.js)."""
    names = ", ".join(f"{WORDS.get('plan.kinds.' + str(c.get('kind')), WORDS['plan.kinds.other'])} ({WORDS['sheet.working']})"
                      for c in consumers[:4])
    return f"{WORDS['sheet.sessionsRunning']}: {names}."


def _outs(plan, view, now) -> list:
    """switch.js outs: the limit that keeps the account you picked from working longest, as [(name, reset or None)], or
    []; from its row in the view (model.js tightest), else from the plan's target."""
    provider, target = plan.get("provider"), plan.get("target") or {}
    rows = _agy_rows(view) if provider == "antigravity" else _rows(view, provider)
    row = next((a for a in rows if a.get("id") == target.get("id")), None)
    if row is None:
        found = [(_inside(w.get("label") or ""), w.get("reset") if _num(w.get("reset")) else None)
                 for w in target.get("windows") or () if isinstance(w, dict) and w.get("primary") and w.get("state") == "out"]
    elif provider == "antigravity":
        found = _agy_outs(row, now)
    else:
        found = [(one.name, None if row.get("restriction") else one.reset) for one in limits(row, now)
                 if one.left is not None and one.left <= OUT and not one.locked]
    return [max(found, key=lambda one: math.inf if one[1] is None else one[1])] if found else []


def _agy_outs(row, now) -> list:
    """_outs for Antigravity, each limit that is out named as model.js groupsOf names it ("Gemini weekly")."""
    groups = [g for g in (row.get("usage") or {}).get("groups") or () if isinstance(g, dict)]
    gemini = next((g for g in groups if re.search("gemini", g.get("name") or "", re.IGNORECASE)), None)
    rest = [g for g in groups if g is not gemini]
    named = ([(gemini, WORDS["windows.gemini"])] if gemini else []) + [
        (g, WORDS["windows.other"] if i == 0 else g.get("name") or "") for i, g in enumerate(rest)]
    spans = {"5h": WORDS["windows.five"], "weekly": WORDS["windows.week"]}
    found = []
    for group, label in named:
        for bucket in group.get("buckets") or ():
            reset = bucket.get("resets_at") if _num(bucket.get("resets_at")) else None
            if bucket.get("disabled") or not _num(bucket.get("remaining")) or (reset is not None and reset <= now):
                continue
            if bucket["remaining"] * 100 <= OUT:
                found.append((f"{label} {spans.get(bucket.get('window'), bucket.get('name') or '').lower()}", reset))
    return found


def _over_point(plan, view, label) -> list:
    """switch.js held: the server's "over your auto-switch threshold", in the unit the page shows its numbers in."""
    found = next((w for w in plan.get("warnings") or () if w.get("code") == "rate_limited"), None)
    if not found:
        return []
    point = ((view or {}).get("settings") or {}).get("cli_threshold")
    if not _num(point):
        return [found.get("message") or ""]
    last = re.search(r"(\d+)%", found.get("message") or "")
    last = int(last.group(1)) if last else 99
    used = _display(view) == "used"
    return [t("plan.heldUsed" if used else "plan.held", label=label, at=js_round(point if used else 100 - point),
              last=last if used else 100 - last)]


def switch_prompt(plan, note: str | None = None, *, mac: str | None = None, view=None, now=None) -> Prompt:
    """The consent alert for a switch plan, in the dashboard's words: what changes, what runs, one button per choice. With
    linked Macs `mac` names the Mac it switches, in the message and on the button (DESIGN §6.4). Claude Code: Switch.
    Claude Desktop: Switch When Claude Is Idle, Switch Now…. Codex and agy: wait for their sessions, or Switch when none
    runs; a Codex session is ended only in the window, which asks about each one."""
    provider, running = plan["provider"], plan.get("running") or {}
    target = (plan.get("target") or {}).get("label") or ""
    current = (plan.get("current") or {}).get("label")
    words = {"mac": mac, "label": target, "old": current or ""}
    verb = WORDS["plan.verbs.switch"]
    now = time.time() if now is None else now
    compare = _now_after(plan, view, now) if provider == "claude_cli" else []
    how, runs, extra = [], [], []
    if provider == "claude_cli":
        how.append(t("sheet.termHowOn" if mac else "sheet.termHow", **words))
    elif provider == "claude":
        open_now = bool(running.get("desktop"))
        how.append(t(("sheet.desktopHowOn" if mac else "sheet.desktopHow") if open_now else
                     ("plan.desktopOpensOn" if mac else "plan.desktopOpens"), **words))
        if running.get("sessions"):
            runs.append(_sessions_line(running["sessions"]))
        working = _working(plan)[1]
        if working:
            runs.append(t("sheet.desktopWarn" if working == 1 else "sheet.desktopWarnMany",
                          doing=WORDS["plan.doing.switch"], n=working))
    elif provider == "codex":
        consumers = running.get("codex_consumers") or []
        how.append(WORDS["sheet.codexHow"] if consumers else t("plan.codexNext", **words))
        if consumers:
            runs.append(_consumers_line(consumers))
            if plan.get("tip"):
                runs.append(plan["tip"])
            if any(row.get("kind") in ("tui", "app_server_child") for row in consumers):
                runs.append(WORDS["bar.endInWindow"])
    else:
        consumers = running.get("agy_consumers") or []
        how.append(WORDS["sheet.agyHow"] if consumers else t("plan.agyNext", **words))
    if plan.get("saves_outgoing") and current:
        how.append(t("sheet.savesOld", **words))
    if plan.get("invisible"):
        extra.append(plan["invisible"])
    # As the window says them (switch.js): that the account is out and until when, for every app; the threshold in the
    # page's unit. Then the server's other warnings; the busy one repeats the sessions above.
    outs = _outs(plan, view, now)
    extra += [t("plan.out", label=target, window=name, when=clock(reset, now)) if reset is not None
              else t("plan.outOpen", label=target, window=name) for name, reset in outs]
    extra += _over_point(plan, view, target)
    extra += [w["message"] for w in plan.get("warnings") or ()
              if w.get("code") not in ("busy", "limited", "rate_limited") and w.get("message")]
    text = _sections([note] if note else [], compare, how, runs, extra)
    title = _title(provider, target, mac)
    plain = t("sheet.switchOn", mac=mac) if mac else verb
    cancel = (None, WORDS["sheet.cancel"])
    if provider == "claude":
        idle = t("sheet.whenIdleOn", verb=verb, mac=mac) if mac else t("sheet.whenIdle", verb=verb)
        buttons = (("idle", idle), ("now", t("sheet.rightNow", verb=verb)), cancel)
        return Prompt(title, text, buttons, 2 if outs else 1 if plan.get("default_button") == "now" else 0)
    # To an account that is out, Return is Cancel (plans.js review).
    if provider == "codex" and running.get("codex_consumers"):
        waiting = t("sheet.codexWhenOn", mac=mac) if mac else WORDS["sheet.codexWhen"]
        return Prompt(title, text, (("idle", waiting), cancel), 1 if outs else 0)
    if provider == "antigravity" and running.get("agy_consumers"):
        waiting = t("sheet.agyWhenOn", mac=mac) if mac else WORDS["sheet.agyWhen"]
        return Prompt(title, text, (("idle", waiting), cancel), 1 if outs else 0)
    return Prompt(title, text, (("now", plain), cancel), 1 if outs else 0)


def interrupt_prompt(plan, mac: str | None = None) -> Prompt:
    """The second question before Switch Now ends working sessions of Claude Desktop; Cancel is the default."""
    sessions, count = _working(plan)
    names = [f"“{s.get('name')}”" for s in sessions[:3]]
    verb, doing = WORDS["plan.verbs.switch"], WORDS["plan.doing.switch"]
    if count == 1:
        title = t("sheet.interruptTitleOn", mac=mac) if mac else WORDS["sheet.interruptTitle"]
        text = t("sheet.interruptBody", session=(sessions[0].get("name") if sessions else ""), doing=doing)
    else:
        title = t("sheet.interruptManyOn", n=count, mac=mac) if mac else t("sheet.interruptMany", n=count)
        listed = ", ".join(names) + (f" and {count - len(names)} more" if count > len(names) else "")
        text = t("sheet.interruptBodyMany", sessions=listed, doing=doing)
    anyway = t("sheet.interruptOkOn", verb=verb, mac=mac) if mac else t("sheet.interruptOk", verb=verb)
    return Prompt(title, text, ((None, WORDS["sheet.cancel"]), ("now", anyway)), default=0, style="warning")


def blocked_prompt(plan, mac: str | None = None) -> Prompt:
    """Blockers take the place of the choice: their text and one button."""
    blockers = [b["message"] for b in plan.get("blockers") or () if b.get("message")]
    title = _title(plan.get("provider"), (plan.get("target") or {}).get("label") or "", mac)
    return Prompt(title, _sections([WORDS["sheet.blocked"]], blockers), ((None, WORDS["sheet.ok"]),))


def borrow_prompt(provider, label, *, me, main, old=None, return_minutes=30, compare=()) -> Prompt:
    """Switch on a Linked Mac's own section: the sign-in moves here from the Main Mac (DESIGN §6.4, page 35)."""
    words = {"mac": me, "label": label, "main": main, "old": old or ""}
    how = [t("sheet.termHowOn", **words)] if provider == "claude_cli" else [WORDS["sheet.codexHow"]]
    moves = [_minutes(t("sheet.moveHere", **words), return_minutes)] + ([t("sheet.moveSwap", **words)] if old else [])
    return Prompt(_title(provider, label, me), _sections(list(compare), how, moves),
                  (("now", t("sheet.switchOn", mac=me)), (None, WORDS["sheet.cancel"])))


def _minutes(text, minutes) -> str:
    """The deck's "30 minutes" in the owner's own setting (macs.js after)."""
    if not _num(minutes) or minutes == 30:
        return text
    hours = minutes / 60
    long = f"{int(hours)} {'hour' if hours == 1 else 'hours'}" if hours == int(hours) else f"{int(minutes)} minutes"
    return re.sub(r"\b30 minutes\b", long, text)


def give_back_prompt(provider, label, *, me, main, away=False) -> Prompt:
    """Give Back, when a session uses the account here (Give Back When It Ends) or the Main Mac can't be reached
    (Cancel first, then Give Back Anyway): pages 58 and 59."""
    words = {"label": label, "main": main, "me": me}
    title = t("sheet.giveBackTitle", **words)
    if away:
        return Prompt(title, t("sheet.giveBackOffline", **words),
                      ((None, WORDS["sheet.cancel"]), ("anyway", WORDS["sheet.giveBackAnyway"])), default=0, style="warning")
    busy = t("sheet.giveBackBusy", **words).replace("Claude Code", WORDS[f"app.{provider}"])
    return Prompt(title, busy, (("send", WORDS["sheet.giveBackWhen"]), (None, WORDS["sheet.cancel"])))


def message_prompt(text: str) -> Prompt:
    return Prompt(APP_NAME, text)


def update_prompt(update) -> Prompt:
    """The question before an update, in the dashboard's words: Update, What's New (the release page in the browser),
    Skip This Version or Cancel."""
    version = update["latest"]
    return Prompt(t("sheet.updateTitle", version=version), WORDS["sheet.updateBody"],
                  (("update", WORDS["sheet.updateOk"]), (None, WORDS["sheet.cancel"]), ("notes", WORDS["sheet.whatsNew"]),
                   ("skip", WORDS["sheet.skipVersion"])))


# ---- the rings ----

def ring_pixels(size: int, ring: Ring, colour: tuple, *, alpha: float = 1.0) -> bytes:
    """The ring as `size`×`size` RGBA pixels (straight alpha, top row first), anti-aliased with 4×4 samples:
    a faint track (dashed for `dashed`), the arc clockwise from 12 o'clock and, for the dot, a dot at the top right
    with a clear margin around it. One colour throughout (a template image is drawn black)."""
    samples = 4
    centre = size / 2
    outer = size / 2 - 0.5
    inner = outer - max(1.75, size * 0.16)
    sweep = 2 * math.pi * ring.steps / STEPS
    dot_x, dot_y, dot_r = size * 0.80, size * 0.20, size * 0.17
    margin = dot_r + max(1.0, size * 0.08)
    red, green, blue = colour
    pixels = bytearray(size * size * 4)
    for y in range(size):
        for x in range(size):
            cover = 0.0
            for sy in range(samples):
                for sx in range(samples):
                    px, py = x + (sx + 0.5) / samples, y + (sy + 0.5) / samples
                    if ring.dot and math.hypot(px - dot_x, py - dot_y) <= margin:
                        cover += 1.0 if math.hypot(px - dot_x, py - dot_y) <= dot_r else 0.0
                    elif inner <= math.hypot(px - centre, py - centre) <= outer:
                        angle = math.atan2(px - centre, centre - py) % (2 * math.pi)
                        if ring.dashed:
                            cover += 0.75 if int(angle / (2 * math.pi / DASHES)) % 2 == 0 else 0.0
                        else:
                            cover += 1.0 if angle <= sweep else TRACK_ALPHA
            if cover:
                offset = (y * size + x) * 4
                pixels[offset:offset + 4] = bytes((red, green, blue, round(255 * alpha * cover / samples ** 2)))
    return bytes(pixels)


def png(width: int, height: int, rgba: bytes) -> bytes:
    """A PNG (8-bit RGBA, no filter) from straight-alpha RGBA rows, top row first."""
    stride = width * 4
    raw = b"".join(b"\x00" + rgba[row * stride:(row + 1) * stride] for row in range(height))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


@lru_cache(maxsize=256)
def ring_images(ring: Ring, dark: bool, points: int = ICON_POINTS) -> tuple[tuple[bytes, int], ...]:
    """((PNG, scale), …) of the ring for every display scale, `points` wide."""
    if ring.template:
        colour, alpha = (0, 0, 0), (MUTED_ALPHA if ring.tone == "muted" else 1.0)
    else:
        colour, alpha = PALETTES["dark" if dark else "light"][ring.tone], 1.0
    images = []
    for scale in ICON_SCALES:
        size = points * scale
        images.append((png(size, size, ring_pixels(size, ring, colour, alpha=alpha)), scale))
    return tuple(images)


def dashboard_url(data_dir, look=None) -> str | None:
    """The dashboard address from the runtime.json run.py writes before it starts the menu bar. `look`: what the page
    opens on ({"mac", "need", "press", "settings"}), after the token in the address; the page reads it and takes it
    away (web/js/macs.js)."""
    try:
        runtime = json.loads((Path(data_dir) / "runtime.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(runtime, dict) or runtime.get("app") != "accountdeck2" or runtime.get("host") != "127.0.0.1":
        return None
    port, token = runtime.get("port"), runtime.get("token")
    if type(port) is not int or not 0 < port < 65536 or not isinstance(token, str) \
            or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        return None
    extra = urlencode({key: value for key, value in (look or {}).items() if isinstance(value, str) and value})
    return f"http://127.0.0.1:{port}/#token={token}" + (f"&{extra}" if extra else "")


# ---- the behaviour (thread ad2-menubar) ----

class MenuBar:
    """The menu bar's state and behaviour. Everything runs on the `ad2-menubar` thread except `request`,
    `choose`, `request_stop` and `remove_icon`, which any thread may call.

    `bar` is the StatusBar seam: set_title(runs), set_tooltip(text), set_image(images, points, template),
    set_menu(items, choose), alert(prompt) -> index of the pressed button, dark() -> bool, remove(), and `hours24`, the
    owner's clock; its `on_open`, called as the menu opens, is set to request("look") (statusbar_mac.start). `sink` (or
    None) delivers notifications: state() -> str, accepting() -> bool, show(title, message, key, level).
    `open_url(url)` opens the dashboard (in the app's window) or a settings page, `open_browser(url)` the dashboard in
    the browser; `quit()` ends the app; `on_name(name)`, if set, is told the name of this Mac (the window's title).
    `autostart_api` is 2.3.0's: Start at Login is in Settings now."""

    def __init__(self, engine, bar, *, sink, autostart_api=None, open_url, quit, open_browser=None):
        self.engine, self.bar, self.sink = engine, bar, sink
        self.autostart, self.open_url, self.quit = autostart_api, open_url, quit
        self.open_browser = open_browser or open_url
        self.on_name = None
        self.clock = getattr(engine, "clock", time.time)
        self.notifier = notify.Notifier("desktop", started=self.clock())
        self.inbox: queue.Queue = queue.Queue()
        self.state = self.rev = self.main = self.main_rev = None
        self.drawn = self.title = self.tip = self.menu = self.named = None
        self.stopping = self.quitting = False
        self.done_at = 0.0          # when the last menu command finished (clicks made before it are dropped)
        self.polled_at = None
        self.last_open = None
        self.logged = set()
        try:
            self.two = "main" in inspect.signature(engine.snapshot).parameters
        except (TypeError, ValueError, AttributeError):
            self.two = False        # an engine without the Main Mac's view (before 2.4's service)
        set_clock(getattr(bar, "hours24", True))

    # -- lifecycle --

    def run(self, ready: threading.Event) -> None:
        self.refresh()
        ready.set()
        diagnostics.log("menubar.started", notifications=self._notification_state())
        try:
            self._loop()
        finally:
            self.remove_icon()
            diagnostics.log("menubar.stopped")

    def _loop(self) -> None:
        due = time.monotonic() + POLL
        while not self.stopping:
            try:
                item = self.inbox.get(timeout=max(0.0, due - time.monotonic()))
            except queue.Empty:
                item = None
            if item is not None and not self.stopping:
                try:
                    self._serve(item)
                except Exception as exc:    # one failing command never ends the menu bar
                    self._log_once("menubar.command_failed", exc)
            if not self.stopping and time.monotonic() >= due:
                self.refresh()
                due = time.monotonic() + POLL

    def request(self, what: str, *args) -> None:
        """"test" (a test notification), "open" (the app was opened again; with the key of a notification that was
        clicked), "refresh" or "look" (the menu opened)."""
        self.inbox.put((what, *args))

    def choose(self, command: int, targets: dict) -> None:
        """A menu click (main thread): handled on the worker with the targets of the menu clicked."""
        self.inbox.put(("choose", command, targets, time.monotonic()))

    def request_stop(self) -> None:
        self.stopping = True
        self.inbox.put(("stop",))

    def remove_icon(self) -> None:
        self.bar.remove()

    def _serve(self, item) -> None:
        kind = item[0]
        if kind == "test":
            self._notify(TEST_TITLE, TEST_MESSAGE, "test", "info")
        elif kind == "open":
            self.open_dashboard(look=self._about(item[1]) if len(item) > 1 else None)
        elif kind == "refresh":
            self.refresh()
        elif kind == "look":            # the user looks: an update check when the last is old, and the link hears it
            looked = getattr(self.engine, "looked", None)
            if callable(looked):
                looked()
            watched = getattr(getattr(self.engine, "link", None), "watched", None)
            if callable(watched):
                watched(True)
        elif kind == "choose":
            _, command, targets, at = item
            if at < self.done_at:       # clicked while the last command (or its dialog) was running
                return
            try:
                self._command(command, targets)
            finally:
                self.done_at = time.monotonic()

    def _about(self, key):
        """The Mac a clicked notification is about: one of the Main Mac's shown here ends in "|lk" (SPEC §7.3)."""
        state = self.state or {}
        if _role(state) != "linked" or not isinstance(key, str):
            return None
        ref = _main_of(state).get("ref") if key.endswith("|lk") else (_link(state).get("this_mac") or {}).get("ref")
        return {"mac": ref} if ref else None

    def _command(self, command: int, targets: dict) -> None:
        if command == OPEN:
            self.open_dashboard()
        elif command == OPEN_IN_BROWSER:
            self.open_dashboard(browser=True)
        elif command == SETTINGS:
            self.open_dashboard(look={"settings": "1"})
        elif command == REFRESH:
            self._act("refresh", {})
        elif command == QUIT:
            self.request_quit()
        elif command == UPDATE:
            self.update_now()
        elif command == CHECK_UPDATES:
            self.check_for_updates()
        elif command in targets:
            kind, args = targets[command]
            getattr(self, f"_do_{kind}")(**args)

    def _log_once(self, event: str, exc: Exception) -> None:
        if (event, type(exc).__name__) not in self.logged:
            self.logged.add((event, type(exc).__name__))
            diagnostics.log(event, "warning", error_type=type(exc).__name__)

    # -- what is shown --

    def refresh(self) -> None:
        try:
            self._refresh()
        except Exception as exc:        # the next poll tries again
            self._log_once("menubar.refresh_failed", exc)

    def _refresh(self) -> None:
        now = self.clock()
        if self.polled_at is not None and now - self.polled_at > POLL + WAKE_GAP:
            self.notifier.resumed(now)          # the Mac slept: hold notifications as after a start
        self.polled_at = now
        self._read_state()
        state, main = self.state or {}, self.main
        ring = ring_for(state, now, main)
        dark = bool(self.bar.dark()) and not ring.template      # a template ring follows the menu bar by itself
        if (ring, dark) != self.drawn:
            self.bar.set_image(ring_images(ring, dark), ICON_POINTS, ring.template)
            self.drawn = (ring, dark)
        title = title_runs(state, now, main)
        if title != self.title:
            self.bar.set_title(title)
            self.title = title
        tip = tooltip(state, now, main)
        if tip != self.tip:
            self.bar.set_tooltip(tip)
            self.tip = tip
        items, targets = menu_model(state, now, main=main)
        if items != self.menu:
            self.bar.set_menu(items, lambda command, targets=targets: self.choose(command, targets))
            self.menu = items
        name = _this_name(state)
        if name and name != self.named and callable(self.on_name):
            self.on_name(name)
            self.named = name
        # With linked Macs each alert is shown on one Mac, and some of the Main Mac's on this one (SPEC §7.3).
        link = getattr(self.engine, "link", None)
        alerts = state.get("alerts") or []
        shown = (link.notifier_alerts(alerts) if link is not None else alerts) if self.sink is not None else None
        if shown:
            delivery = self.notifier.poll(shown, state.get("settings"), now, accepting=self.sink.accepting())
            if delivery:
                self._notify(delivery.title, delivery.message, delivery.key, delivery.level)
        checker = getattr(self.engine, "updates", None)
        if self.sink is not None and checker is not None and (state.get("update") or {}).get("available"):
            checker.announce(lambda title, text, key: self._notify(title, text, key, "info"),
                             accepting=self.sink.accepting)

    def _read_state(self) -> None:
        try:
            state = self.engine.snapshot(self.rev)
        except Exception as exc:        # a stopping engine or a bad snapshot: keep the last good state
            self._log_once("menubar.snapshot_failed", exc)
            return
        if state is not None:
            self.state, self.rev = state, state.get("rev")
        if _role(self.state) != "linked" or not self.two:
            self.main = self.main_rev = None
            return
        try:
            main = self.engine.snapshot(self.main_rev, main=True)
        except Exception as exc:
            self._log_once("menubar.main_snapshot_failed", exc)
            return
        if main is not None:
            self.main, self.main_rev = main, main.get("rev")

    def _notification_state(self) -> str:
        if self.sink is None:
            return "unavailable"
        try:
            return self.sink.state()
        except Exception:
            return "unavailable"

    def _notify(self, title: str, message: str, key: str, level: str) -> None:
        if self.sink is None:
            return
        try:
            self.sink.show(title, message, key, level)
        except Exception as exc:        # notifications fail quietly; the dashboard lists every alert
            self._log_once("menubar.notify_failed", exc)

    # -- commands --

    def open_dashboard(self, *, browser: bool = False, look=None) -> None:
        now = time.monotonic()
        if not look and self.last_open is not None and now - self.last_open < OPEN_DEBOUNCE:
            return
        self.last_open = now
        looked = getattr(self.engine, "looked", None)
        if callable(looked):            # a dashboard window already open only comes forward: no page load says so
            looked()
        url = dashboard_url(self.engine.paths.data_dir, look)
        if url is None:
            self.tell(NOT_READY)
            return
        (self.open_browser if browser else self.open_url)(url)

    def ask(self, prompt: Prompt):
        """Shows `prompt` and returns the pressed button's answer; None (cancel) once the app is stopping."""
        index = self.bar.alert(prompt)
        if self.stopping or not isinstance(index, int) or not 0 <= index < len(prompt.buttons):
            return None
        return prompt.buttons[index][0]

    def tell(self, text: str) -> None:
        self.ask(message_prompt(text))

    def _act(self, name: str, body: dict):
        try:
            return self.engine.action(name, body)
        except DeckError as exc:
            self.tell(str(exc))
            return None

    def _view(self, mac):
        """The state a command of Mac `mac` was drawn from: the Main Mac's view for its ref, else this Mac's own."""
        return self.main if mac and self.main is not None else self.state

    def _do_act(self, name, args, mac=None) -> None:
        self._act(name, {**args, **({"mac": mac} if mac else {})})

    def _do_press(self, key, id, mac=None) -> None:  
        self.open_dashboard(look={"mac": mac or "", "need": key or "", "press": id})

    def _do_update(self) -> None:
        """"Update AccountDeck on MacBook Pro…", which stands while two Macs can't talk, maybe before this Mac has heard
        of the new release: as the window's Update…, a check first when none is offered yet, then the question."""
        if ((self.state or {}).get("update") or {}).get("available"):
            self.update_now()
        else:
            self.check_for_updates()

    def _do_switch(self, id, provider=None, mac=None, name=None) -> None:
        self.quick_switch(id, mac=mac, name=name)

    def _plan(self, account_id: str, mac=None):
        try:
            return self.engine.action("switch-plan", {"id": account_id, **({"mac": mac} if mac else {})})["plan"]
        except DeckError as exc:
            self.tell(str(exc))
            return None

    def quick_switch(self, account_id: str, *, mac=None, name=None) -> None:
        """switch-plan → consent alert (→ a second question before interrupting working sessions) → switch, on the Mac
        `mac` (None: this one; `name` names it in the alert when Macs are linked). A changed or expired plan is asked
        about again with the fresh plan."""
        plan, note = self._plan(account_id, mac), None
        view = self._view(mac)
        for _ in range(ROUNDS):
            if plan is None or self.stopping:
                return
            if plan.get("blockers"):
                self.ask(blocked_prompt(plan, name))
                return
            consent = self.ask(switch_prompt(plan, note, mac=name, view=view, now=self.clock()))
            if consent is None:
                return
            if consent == "now" and plan["provider"] == "claude" and _working(plan)[1] \
                    and self.ask(interrupt_prompt(plan, name)) is None:
                return
            try:
                self.engine.action("switch", {"id": account_id, "plan_id": plan["plan_id"], "consent": consent,
                                              "remember_idle": False, **({"mac": mac} if mac else {})})
            except DeckError as exc:
                if exc.code in ("needs_reconfirm", "confirm_required") and getattr(exc, "plan", None):
                    plan = exc.plan
                    note = RECONFIRM
                elif exc.code == "stale_plan":
                    plan, note = self._plan(account_id, mac), EXPIRED
                else:
                    self.tell(str(exc))
                    return
            else:
                diagnostics.log("menubar.switch", provider=plan["provider"], consent=consent, remote=bool(mac))
                return
        self.tell(UNSETTLED)

    def _do_borrow(self, provider, id, label, swap_for=None) -> None:
        """Switch in a Linked Mac's own section: the sign-in moves here from the Main Mac, after the alert."""
        state = self.state or {}
        link = _link(state)
        old = next((_label(a) for a in _rows(state, provider) if a.get("id") == swap_for), None) if swap_for else None
        target = next((a for a in _rows(state, provider) if a.get("id") == id), None)
        compare = _now_after({"current": active_account(state, provider), "target": target}, state, self.clock()) \
            if provider == "claude_cli" else []
        prompt = borrow_prompt(provider, label, me=_this_name(state), main=_main_of(state).get("name") or "", old=old,
                               return_minutes=link.get("return_minutes", 30), compare=compare)
        if self.ask(prompt) != "now":
            return
        self._act("link-borrow", {"provider": provider, "account": id, **({"swap_for": swap_for} if swap_for else {})})

    def _do_give_back(self, provider, account, label) -> None:
        """At once, unless a session uses the account here or the Main Mac is away: then the alert asks first, as the
        window does (pages 58 and 59)."""
        state = self.state or {}
        me, main = _this_name(state), _main_of(state).get("name") or ""
        row = next((a for a in _rows(state, provider) if a.get("id") == account), {})
        away = (_link(state).get("connection") or {}).get("state") == "offline"
        if away:
            if self.ask(give_back_prompt(provider, label, me=me, main=main, away=True)) == "anyway":
                self._act("link-give-back", {"account": account, "anyway": True})
            return
        if row.get("active") and not row.get("returns_at") and not row.get("kept") and not row.get("recalled") \
                and self.ask(give_back_prompt(provider, label, me=me, main=main)) != "send":
            return
        try:
            self.engine.action("link-give-back", {"account": account})
        except DeckError as exc:
            if exc.code != "confirm_required":
                self.tell(str(exc))
            elif self.ask(give_back_prompt(provider, label, me=me, main=main, away=True)) == "anyway":
                self._act("link-give-back", {"account": account, "anyway": True})

    def _do_keep(self, account, keep) -> None:
        self._act("link-keep", {"account": account, "keep": bool(keep)})

    def _do_recall(self, account, on) -> None:
        self._act("link-recall", {"account": account, "on": bool(on)})

    def update_now(self, update=None) -> None:
        """"Update to X…": the question, then start-update (a Terminal window runs the installer), What's New or
        Skip This Version. A refusal (an action running, the demo) is told, as the dashboard tells it."""
        update = update or (self.state or {}).get("update") or {}
        version = update.get("latest")
        if not update.get("available") or not version:
            self.tell(updates.check_result(update))
            return
        if update.get("blocked"):
            self.tell(update["blocked"])
            return
        answer = self.ask(update_prompt(update))
        if answer == "update":
            self._act("start-update", {"version": version})
        elif answer == "skip":
            self._act("skip-update", {"version": version})
        elif answer == "notes" and update.get("url"):
            self.open_browser(update["url"])
        self.refresh()

    def check_for_updates(self) -> None:
        """Check for Updates…: a check now (up to a few seconds), then what it found; a newer release goes straight
        to its question."""
        try:
            answer = self.engine.action("check-update", {})
        except DeckError as exc:
            self.tell(str(exc))
            return
        update = answer.get("update") or {}
        self.refresh()
        if update.get("available"):
            self.update_now(update)
        else:
            self.tell(updates.check_result(update))

    def request_quit(self) -> None:
        """Quit AccountDeck 2 from the menu: refused while an action runs, like /api/stop."""
        if self.engine.pending:
            self.tell(FINISH_FIRST)
        elif not self.quitting:
            self.quitting = True
            self.quit()


class MenuBarHandle:
    """What run.py and the engine (`attach_tray`) hold on to."""

    def __init__(self, menubar: MenuBar, thread: threading.Thread):
        self._menubar, self._thread = menubar, thread

    @property
    def running(self) -> bool:
        return self._thread.is_alive() and not self._menubar.stopping

    def stop(self, timeout: float = 5.0) -> None:
        self._menubar.request_stop()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout)
        if self._thread.is_alive():
            self._menubar.remove_icon()

    def open_dashboard(self) -> None:
        self._menubar.request("open")

    def notification_state(self) -> str:
        """"authorized", "provisional", "not_determined", "pending", "denied", "rejected" (macOS refused this
        copy's identity: reinstall) or "unavailable" (not running inside the app)."""
        return self._menubar._notification_state()

    def test_notification(self) -> None:
        if not self.running:
            raise DeckError("The menu bar item is not running.", "unsupported")
        state = self.notification_state()
        if state == "denied":
            raise DeckError("Notifications for AccountDeck 2 are off in System Settings › Notifications. "
                            "Turn them on there, then try again.", "unsupported")
        if state in ("rejected", "unavailable"):
            raise DeckError("macOS does not accept notifications from this copy of AccountDeck 2. Run install.sh "
                            "again to repair the app.", "unsupported")
        self._menubar.request("test")
