"""Alert engine (PLAN §6.10): turns successive states into alerts, once per episode.

`AlertEngine.evaluate(prev_state, state, latches, now)` is pure apart from the start/resume hold it
keeps itself: the first observation after start only primes the latches (nothing is raised from
startup, errors or accounts whose reading is ambiguous), and nothing is raised for two minutes after
start or after a resume from sleep. A terminal login's end is the exception: it waits out that hold
instead of being primed by it, as an end that came closer while the Mac slept is still news. So do the
terminal pool's run-out, usage credits being spent and a changed usage report (`runway`, `spent`, `on_credits`,
`usage_report`). Latches
are plain JSON, persisted by the engine in the internal `alert_latches` setting so a restart does not
repeat an alert. Alert text names accounts, windows and Macs only, never a token, an identity or a raw error.

Titles and messages are the copy deck's (`notify` in web/js/copy.js), always in what is left; where it has none for an
alert, they are this module's. "critical" means one thing: the notification comes through quiet hours (notify.Notifier).
Only five have it: every Claude Code account is out, a switch that failed, a swap that can't be made, and the two about
real money, which nobody would notice asleep (`spent` from half the monthly limit on, `on_credits`).

Linked Macs (SPEC §7.1): the Main Mac also speaks for the accounts a Linked Mac has (`lent`), from the readings that
Mac reports. A Linked Mac says nothing about those (`elsewhere`) nor about the accounts of the deck, and has the kind
`link` for what the link does (`link_alert`). A Mac that was set up as a copy of another one says that once (`copied`).
What another Mac did or holds (notify.ABOUT_A_MAC) the Main Mac tells whatever `alerts_enabled` says, which another Mac
can turn off: an account it brought and what it claims from the state, the rest as the link service tells it (`tell`);
like `copied` it waits for the end of the quiet hours, kept in the latches, and is never dropped (`_Run.afar`).
"""
from __future__ import annotations

import datetime as dt
import json
import math

from . import rules
from .cli_policy import back_when, considered, same_window
from .core import is_frozen
from .link.protocol import LINK_PROVIDERS
from .notify import ABOUT_A_MAC, OF_ONE_MAC, in_quiet_hours
from .notify import about_another_mac as about_another_mac      # what the link service asks (SPEC §0A A18 point 4)
from .rules import _WEEKDAYS, STRIP_MIN_USED, _is_num, clock_text, countdown_text
from .usage import title

HOLD = 120.0                  # quiet period after start and after a resume
REARM = 5                     # the low latch re-arms this many points above the threshold
SOON_USED = 80.0              # reset_soon: windows at least this full
USE_IT_LEFT = 30.0            # use_it: weekly windows with at least this much left ...
USE_IT_WITHIN = 6 * 3600      # ... that reset within this time
KEEP = 8 * 86400              # latches of past resets and cycles are forgotten after this long
LOGIN_AHEAD = 3 * 86400       # a terminal login's end is announced this long before it, like Claude Code does
LOGIN_LAST = 86400            # ... and again this long before it, on its last day
LOGIN_SOON = 7 * 86400        # `signin_due` lists a login from this long before its end, and `together` speaks up
# Terminal logins ending within TOGETHER of each other: from TOGETHER_LOGINS of them, with at most TOGETHER_OTHERS
# others left to take over, one heads-up, not more than once per TOGETHER_AGAIN.
TOGETHER, TOGETHER_LOGINS, TOGETHER_OTHERS, TOGETHER_AGAIN = 72 * 3600, 3, 2, 14 * 86400
SAME_LOGIN = 86400            # ends this close belong to one login (each renewal may move it by seconds)
# A confident forecast of the terminal pool running dry this soon, with this long to wait for a refill,
# raises the runway alert. Each pair's second figure is how far the forecast must recover before it is
# raised again, so it does not flap around the first.
RUNWAY_SOON, RUNWAY_CLEAR = 24 * 3600, 36 * 3600
RUNWAY_CRITICAL, RUNWAY_REARM = 3 * 3600, 6 * 3600
RUNWAY_GAP, RUNWAY_GAP_CLEAR = 3600, 1800
CREDITS_EVERY = 3600          # at most one "spent" alert per account this often while the amount keeps rising
CREDITS_CRITICAL = 50.0       # ... critical from this share of its limit
# These are limit_reached alerts (the kind notifications carry), told apart by their `window`.
RUNWAY_WINDOW, SPENT_WINDOW, OUT_OF_PLAN_WINDOW = "runway", "credits", "credits_only"
CLAUDE_CODE_WINDOW, ALL_OUT_WINDOW = "claude_code", "all_out"
USAGE_REPORT_WINDOW, USAGE_KIND_WINDOW = "usage_report", "usage_kind"    # the shape watch's alerts (`usage_report`)
CURRENCIES = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "BRL": "R$", "CAD": "CA$", "AUD": "A$", "NZD": "NZ$",
              "SGD": "S$"}     # as Claude Code shows them; any other currency by its code
PROVIDER_NAMES = {"claude": "Claude", "codex": "Codex", "claude_cli": "Claude Code (terminal)", "antigravity": "Antigravity"}
# The apps as the copy deck names them, in every alert. (The menu still uses the names above: platform/menubar.py.)
APP_NAMES = {"claude": "Claude Desktop", "codex": "Codex", "claude_cli": "Claude Code", "antigravity": "Antigravity"}
LEVELS = {"low": "warning", "limit_reached": "warning", "reset_confirmed": "good", "reset_soon": "info",
          "suggest_switch": "info", "credential_expired": "warning", "switch_result": "good", "use_it": "info",
          "service": "warning", "link": "info"}
# Every latch maps a key to the time it was set, except login. low and limit are keyed "account|window"
# and last as long as the episode, cred by account; the others carry the reset or cycle they belong to.
# login is keyed "account|soon" / "account|last" / "account|ended" and maps to the login end it was raised for;
# together has one key, "told", the time of the last heads-up. runway is
# keyed "warning" / "critical" and maps to the refill the alert named (0 for none), credits by account to
# the amount last announced (a baseline: `spent`), credits_told to when; on_credits by account, the episode.
# report holds "down" for as long as Claude's answers do not tell the limits, and "kind|<kind>" for good. copied has one
# key, "told", for as long as the owner of a copied Mac has not decided. added is keyed by the account another Mac
# brought, claimed "mac|label" for as long as that Mac's claim stands. The group "told" is apart: what the link service
# told (`AlertEngine.tell`) that waits for the end of the quiet hours, as the event itself.
GROUPS = ("low", "limit", "refill", "soon", "suggest", "use_it", "cred", "login", "runway", "credits", "credits_told",
          "on_credits", "report", "together", "copied", "added", "claimed")
CYCLE_GROUPS = ("refill", "soon", "suggest", "use_it")
# What the link service hands the alert engine (`AlertEngine.tell`) instead of raising it: what another Mac did, which
# waits out the quiet hours in the latches ("told"). `added` and `claimed` the alert engine finds in the state itself.
TOLD = ABOUT_A_MAC - {"added", "claimed"}


def _alert(kind, account, window, title, message, now, level=None):
    return {"kind": kind, "level": level or LEVELS[kind], "account": account, "window": window, "title": title,
            "message": message, "at": now}


def _accounts(state):
    """The saved accounts of a state by id: the unsaved signed-in row is not an account to alert about."""
    return {a["id"]: a for a in (state or {}).get("accounts") or () if a.get("saved", True)}


def _latches(stored):
    stored = stored if isinstance(stored, dict) else {}
    latches = {group: {str(key): at for key, at in stored[group].items()
                       if isinstance(at, (int, float)) and not isinstance(at, bool)}
               if isinstance(stored.get(group), dict) else {} for group in GROUPS}
    told = stored.get("told") if isinstance(stored.get("told"), dict) else {}
    latches["told"] = {str(key): event for key, event in told.items() if _kept(event)}
    return latches


def _kept(event):
    """Whether `event`, kept in the latches, is one that `AlertEngine.tell` took."""
    return (isinstance(event, dict) and event.get("window") in TOLD and _is_num(event.get("at"))
            and event.get("provider") in APP_NAMES and isinstance(event.get("args"), dict))


def _mac_name(link, value):
    """The name of a Mac of the link by its ref or its name (`brought` may say either), or None."""
    return next((mac.get("name") for mac in link.get("macs") or ()
                 if isinstance(mac, dict) and value is not None and value in (mac.get("ref"), mac.get("name"))), None)


def _float(text):
    """The reset a cycle latch's key ends with (`_Run.cycle`), or None."""
    try:
        return float(text)
    except ValueError:
        return None


def money(minor, credit, fit=False):
    """An amount of a Usage credits row, which is in minor units of its currency (usage._claude_credits), as
    Claude Code shows it: "$3.20", and with `fit` "$100" when it is whole."""
    currency = str(credit.get("currency") or "USD").upper()
    exponent = credit.get("exponent")
    exponent = exponent if type(exponent) is int and 0 <= exponent <= 6 else 2
    value = minor / 10 ** exponent
    return f"{CURRENCIES.get(currency, currency + ' ')}{value:,.{0 if fit and value == int(value) else exponent}f}"


def _credit(account):
    """A Claude account's Usage credits row, or None."""
    if account["provider"] not in ("claude", "claude_cli"):
        return None
    return next((c for c in account.get("credits") or () if c.get("label") == "Usage credits"), None)


def _spends(credit):
    """True when a Usage credits row can still pay: turned on, not stopped by the answer (`spend_limit_reached`,
    a `disabled_reason`, should usage._claude_credits carry them) and under its monthly limit (its percentage
    under 100 without one). Once the limit is spent, nothing more is: the terminals are simply out."""
    if not credit or not credit.get("enabled") or credit.get("spend_limit_reached") or credit.get("disabled_reason"):
        return False
    used, limit, percent = credit.get("used"), credit.get("limit"), credit.get("percent")
    if _is_num(used) and _is_num(limit):
        return used < limit
    return not (_is_num(percent) and percent >= 100)


def _full(account, settings, now):
    """True when a limit that holds the terminals (cli_policy.considered) is used up."""
    return any(used is not None and used >= 100 for _, used, _ in considered(account, settings, now))


def pays(account, settings, now):
    """True when a Claude account is past a limit of the terminals and its usage credits can still pay (`_spends`): what
    they do on it from here on costs real money."""
    return _full(account, settings, now) and _spends(_credit(account))


def _payers(accounts):
    """(account, its Usage credits row) per person: a terminal and a Desktop row of one login report the same
    money, read at different times, so one alert speaks for both: the terminal row's name and id (they
    stay the same whichever row was read last) with the higher amount, the newer one within a month. A row
    read over CREDITS_EVERY before the other has no say: a login no longer read would hold last month's
    amount over this month's."""
    people = {}
    for account in accounts:
        credit = _credit(account)
        if credit is not None and _is_num(credit.get("used")):
            people.setdefault((account.get("email") or account["id"]).casefold(), []).append((account, credit))
    for rows in people.values():
        newest = max(account["last_good_at"] or 0 for account, _ in rows)
        yield (min(rows, key=lambda row: row[0]["provider"] != "claude_cli")[0],
               max((credit for account, credit in rows if newest - (account["last_good_at"] or 0) <= CREDITS_EVERY),
                   key=lambda credit: credit["used"]))


def _around(ts, minutes, tz, now):
    """"Tue 3 PM", "Wed 5:30 PM": a forecast's time to the nearest `minutes`, always with its day, as an alert
    may be read long after it was raised; with the date from 6 days after `now` on ("Sun Nov 8, 11 AM"), where
    the day alone could be read as this week's."""
    rounded = round(ts / (minutes * 60)) * minutes * 60
    moment = dt.datetime.fromtimestamp(rounded, tz) if tz is not None else dt.datetime.fromtimestamp(rounded).astimezone()
    clock = f"{moment.hour % 12 or 12}{f':{moment.minute:02d}' if moment.minute else ''} {'AM' if moment.hour < 12 else 'PM'}"
    day = _WEEKDAYS[moment.weekday()]
    return f"{day} {moment:%b} {moment.day}, {clock}" if rounded - now >= 6 * 86400 else f"{day} {clock}"


def _days(first, last, tz):
    """"Nov 25–28", "Nov 30–Dec 2": the days of a span of time."""
    start, end = (dt.datetime.fromtimestamp(ts, tz) if tz is not None else dt.datetime.fromtimestamp(ts).astimezone()
                  for ts in (first, last))
    text = f"{start:%b} {start.day}"
    if start.date() == end.date():
        return text
    return f"{text}–{end.day}" if start.month == end.month else f"{text}–{end:%b} {end.day}"


def _span(seconds):
    """"30 minutes", "1 hour", "3 days": a length of time in words, rounded down to whole units."""
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
        count = int(seconds // size)
        if count >= 1 or size == 1:
            return f"{count} {name}{'' if count == 1 else 's'}"


def _names(labels):
    """"Work", "Work and Personal", "Work, Personal and Old"."""
    labels = list(labels)
    return " and ".join(filter(None, (", ".join(labels[:-1]), labels[-1]))) if labels else ""


def _said(*parts):
    return " ".join(part for part in parts if part)


SIGNIN_ORDER = {"needs_signin": 0, "ended": 1, "soon": 2}


def signin_due(accounts, now, lent=()):
    """`providers.claude_cli.signin_due`: the terminal logins a sign-in would help, most urgent first: "needs_signin"
    (no working login, `ends_at` as far as known), "ended" and "soon" (within LOGIN_SOON). Not an account left out,
    on hold (signing in again does not help) or owned by another computer, except one a Linked Mac has (`lent`, ids):
    its login ends when that Mac reports. Terminals that lost a login while a newer one is saved for it show "ok"
    (Engine._raw_account): that one is on its way in, no sign-in is due."""
    due = []
    for account in accounts:
        if (account["provider"] != "claude_cli" or not account.get("saved", True) or account.get("excluded")
                or account.get("health") == "on_hold" or (is_frozen(account) and account["id"] not in lent)):
            continue
        ends = account.get("login_ends_at")
        ends = ends if _is_num(ends) else None
        if account.get("health") == "needs_signin" or account["credential"]["state"] == "reauth_required":
            state = "needs_signin"
        elif ends is None or ends - now > LOGIN_SOON:
            continue
        else:
            state = "ended" if ends <= now else "soon"
        due.append({"id": account["id"], "label": account["label"], "ends_at": ends, "state": state})
    due.sort(key=lambda row: (SIGNIN_ORDER[row["state"]], row["ends_at"] is None, row["ends_at"] or 0, row["label"]))
    return due


def link_parts(engine):
    """(`lent`, `elsewhere`), sets of account ids, for `signin_due` and `AlertEngine.evaluate`: on the Main Mac the
    accounts a Linked Mac has, on a Linked Mac those of its own rows the Main Mac speaks for. Empty when not linked."""
    lent, elsewhere, link = set(), set(), engine.link
    if link.role != "standalone":
        me = link.store.meta("mac")
        for row in link.store.accounts():
            account = engine.store.find(row["provider"], row["identity"])
            if account is None:
                continue
            if link.role == "main" and row["holder"] not in (None, me):
                lent.add(account["id"])
            elif link.role == "linked" and row["status"] in ("held", "adopted"):
                elsewhere.add(account["id"])
    return lent, elsewhere


class _Run:
    """One evaluation: the latches it updates, the alerts it raises and the thresholds it applies."""

    def __init__(self, latches, now, quiet, tz, low_left, reset_minutes, logins=None, stranded=False, settings=None,
                 lent=(), heir=None):
        self.latches, self.now, self.quiet, self.tz = latches, now, quiet, tz
        self.low_left, self.reset_minutes = low_left, reset_minutes
        self.logins = logins or {}
        self.stranded, self.settings = stranded, settings or {}
        self.lent, self.heir = lent, heir       # `heir`: the label of the account auto-switch goes to next, or None
        self.alerts = []

    def arm(self, group, key):
        """Latches `key` and says whether it was new. Latches are set while quiet too: that is what
        keeps a condition that already holds at start from being announced later."""
        if key in self.latches[group]:
            return False
        self.latches[group][key] = self.now
        return True

    def cycle(self, group, account, window, reset):
        """`arm` for one cycle of a window, keyed "account|window|reset" with the reset in whole minutes. Claude's
        reset times drift between readings (every answer, Claude Code's cached ones too, carries new fractions of a
        second), so a latch of the same window whose reset is within cli_policy's SAME_RESET of this one is this
        cycle, also one stored with its reset unrounded: else each reading would raise the alert again."""
        head = f"{account['id']}|{'' if window is None else window['id']}|"
        for key in self.latches[group]:
            if key.startswith(head) and same_window(_float(key[len(head):]), reset):
                return False
        return self.arm(group, head + ("" if reset is None else str(round(reset / 60) * 60)))

    def raise_alert(self, kind, account, window, title, message, level=None):
        if not self.quiet:
            self.alerts.append(_alert(kind, account["id"], None if window is None else window["id"], title, message,
                                      self.now, level))

    def quiet_hours(self):
        """True inside the quiet hours (the state's settings, local time), which drop all but critical notifications
        (notify.Notifier): an alert that asks for a sign-in, tells of a limit that is reached, of accounts running out or
        of limits that can't be read waits for their end instead, unlatched, so it is still delivered."""
        hours = self.settings.get("quiet_hours")
        return bool(hours) and in_quiet_hours(hours, dt.datetime.fromtimestamp(self.now, self.tz).hour)

    def waits(self, group, key):
        """True while an alert that is due has to wait for the end of the quiet hours. Its "<key>|wait" mark makes it
        wait out a quiet period too (the Mac asleep at the end of the quiet hours, or a restart), which would otherwise
        latch it unsaid."""
        latch, wait = self.latches[group], f"{key}|wait"
        if (self.quiet_hours() and not self.quiet) or (self.quiet and wait in latch):
            latch.setdefault(wait, self.now)
            return True
        latch.pop(wait, None)
        return False

    def account(self, account, old, best):
        self.credential(account)
        self.login(account)
        self.on_credits(account)           # before `limit`, which it speaks for
        reading_ok = account["last_good_at"] is not None and account["error"] is None
        # One that the terminals or Codex of a Linked Mac are on is in use like one this Mac is on.
        in_use = account["active"] or (account["id"] in self.lent and bool(account.get("in_use_on")))
        for window in account["windows"] + (account.get("other_windows") or []):
            self.refilled(account, window)
            if not (reading_ok and window["primary"]):
                continue
            if window["used"] is None:
                if in_use and rules.locked(window):
                    self.limit(account, window, best)      # a lock is news without a percentage too
                continue
            self.soon(account, window)
            self.use_it(account, window)
            if in_use:
                self.low(account, window, old)
                self.limit(account, window, best)
        if account["active"]:
            self.suggest(account, best)

    def where(self, account):
        """"In use on MacBook Pro." for an account a Linked Mac has: what is said about it is about that Mac."""
        place = account.get("place_text") if account["id"] in self.lent else None
        return f"{place.rstrip('…')}." if place else None

    def credential(self, account):
        """credential_expired once per failure episode; only a fresh successful reading re-arms it, so a
        network error, a rate limit, a block or an outage neither raises nor clears it. One found in the quiet hours
        `waits` for their end, like a login's end (`login`), which it often follows."""
        latch = self.latches["cred"]
        if account["credential"]["state"] == "reauth_required":
            # Not again for a login whose end was just announced: that alert asked for the sign-in.
            if (not self.waits("cred", account["id"]) and self.arm("cred", account["id"])
                    and not self.told(account["id"], "ended")):
                self.signed_out(account)
        else:
            latch.pop(f"{account['id']}|wait", None)
            if account["id"] in latch and (account["last_good_at"] or 0) > latch[account["id"]]:
                del latch[account["id"]]

    def signed_out(self, account):
        self.raise_alert("credential_expired", account, None, f"{account['label']} is signed out",
                         "Terminals skip it until you sign in again." if account["provider"] == "claude_cli" else
                         f"{APP_NAMES[account['provider']]} can’t use it until you sign in again.")

    def login(self, account):
        """A terminal login's end (`logins`, from Claude Code's refreshTokenExpiresAt), as a
        credential_expired alert: once LOGIN_AHEAD before it, once more on its last day and once when it has
        passed, per login. These wait out the quiet period and the quiet hours rather than being latched by them;
        a login that already needs sign-in has its own alert. Nothing is said for an account left out, nor for one
        on hold (signing in again does not help)."""
        ends = self.logins.get(account["id"])
        if (not _is_num(ends) or self.quiet or account["credential"]["state"] == "reauth_required"
                or account.get("excluded") or account.get("health") == "on_hold" or self.quiet_hours()):
            return
        left = ends - self.now
        stage = "ended" if left <= 0 else "last" if left <= LOGIN_LAST else "soon"
        if left > LOGIN_AHEAD or self.told(account["id"], stage) or (stage == "ended" and account["id"] in self.latches["cred"]):
            return
        self.latches["login"][f"{account['id']}|{stage}"] = ends
        if stage == "ended":
            self.signed_out(account)
        else:
            days = math.ceil(left / 86400)
            # Days in words, as the heads-up and the earlier stage say them; hours and minutes under a day, short of
            # its last minute (countdown_text rounds minutes up: it would say "1d").
            when = countdown_text(left) if left <= 86400 - 60 else "1 day" if days == 1 else f"{days} days"
            self.raise_alert("credential_expired", account, None, f"{account['label']}’s sign-in ends in {when}",
                             "Renew it in AccountDeck. It takes about a minute.")

    def together(self, accounts):
        """Terminal logins that end together (`logins`) with few others to take over: ending one by one, they would
        leave auto-switch nowhere to go. One heads-up from LOGIN_SOON before the first of them ends, naming them. It
        waits out the quiet period and the quiet hours; a login that needs sign-in, or left out or on hold, counts
        neither way."""
        usable = [account for account in accounts if account["provider"] == "claude_cli" and not account.get("excluded")
                  and account.get("health") == "ok" and account["credential"]["state"] != "reauth_required"
                  and (not is_frozen(account) or account["id"] in self.lent)]
        ends = sorted((end, account["label"]) for account in usable
                      if _is_num(end := self.logins.get(account["id"])) and end > self.now)
        soon = [end for end, _ in ends if end - self.now <= LOGIN_SOON]        # a prefix of `ends`
        group = max(([row for row in ends[index:] if row[0] - first <= TOGETHER] for index, first in enumerate(soon)),
                    key=len, default=())
        if (self.quiet or self.quiet_hours() or len(group) < TOGETHER_LOGINS
                or self.now - self.latches["together"].get("told", -math.inf) < TOGETHER_AGAIN):
            return
        start, last = group[0][0], group[-1][0]
        others = [account for account in usable if not _is_num(end := self.logins.get(account["id"])) or end > last]
        if len(others) <= TOGETHER_OTHERS:
            self.latches["together"]["told"] = self.now
            when = "this week" if last - self.now <= LOGIN_SOON else _days(start, last, self.tz)
            names = _names(sorted((label for _, label in group), key=str.casefold))
            self.alerts.append(_alert("credential_expired", None, None, f"{len(group)} sign-ins end {when}",
                                      f"{names}. Renew them in one go in AccountDeck.", self.now))

    def copied(self, link):
        """`link`, the state's, says that this data was copied from another Mac and that its owner has not decided yet
        what becomes of the sign-ins (the notice `copied`): told once. It waits out the quiet period, in which Claude
        Code and Codex are signed out here, and the quiet hours."""
        if self.quiet:
            return
        if (link.get("connection") or {}).get("state") != "copied":
            self.latches["copied"].clear()
        elif not self.quiet_hours() and self.arm("copied", "told"):
            args = next((notice["args"] for notice in link.get("notice") or () if notice["kind"] == "copied"),
                        {"mac": None})
            self.alerts.append(link_alert("copied", self.now, **args))

    def afar(self, link, accounts, told):
        """What another Mac did or holds, told on the Main Mac (notify.ABOUT_A_MAC, SPEC §0A A18 point 4): an account it
        brought (`added`, once for each, from the account's `brought`), what it claims (`claimed`, from the link's notice,
        once for each account it names) and what the link service `told` (AlertEngine.tell), which the latches keep till
        then. Like `copied` it waits out the quiet period, whose first states may not know the link yet, and the quiet
        hours: it is told when the owner can see it, and never dropped. That a Mac went quiet is not told once it was
        heard again, or removed. `accounts`: by id."""
        kept, claimed = self.latches["told"], self.latches["claimed"]
        for event in told:
            key = f"{event['window']}|{event['at']}"
            while key in kept:
                key += "+"
            kept[key] = event
        if self.quiet:
            return
        macs = {mac.get("name"): mac for mac in link.get("macs") or () if isinstance(mac, dict)}
        for key, event in list(kept.items()):
            mac = macs.get(event["args"].get("mac"))
            if event["window"] == "mac_quiet" and not (mac and (mac.get("heard_at") or 0) <= event["at"]):
                del kept[key]
        main = link.get("role") != "linked"                 # the deck's accounts are the Main Mac's business
        claims = [notice["args"] for notice in link.get("notice") or () if main and notice.get("kind") == "claimed"]
        for key in set(claimed) - {f"{claim['mac']}|{label}" for claim in claims for label in claim["labels"]}:
            del claimed[key]                                # a claim that ended is news again
        if self.quiet_hours():
            return
        me = (link.get("this_mac") or {}).get("name") or "This Mac"
        for event in sorted(kept.values(), key=lambda event: event["at"]):
            account = event["account"] if event["account"] in accounts else None
            self.alerts.append(link_alert(event["window"], self.now, account=account, provider=event["provider"],
                                          **event["args"]))
        kept.clear()
        for claim in claims:
            if any([self.arm("claimed", f"{claim['mac']}|{label}") for label in claim["labels"]]):
                self.alerts.append(link_alert("claimed", self.now, main=me, **claim))
        for account in accounts.values() if main else ():
            brought = account.get("brought")
            if isinstance(brought, dict) and self.arm("added", account["id"]):
                self.alerts.append(link_alert("added", self.now, account=account["id"], provider=account["provider"],
                                              mac=_mac_name(link, brought.get("mac")), main=me,
                                              email=account.get("email"), accepted=brought.get("accepted") is True))

    def told(self, key, stage):
        """True when the `stage` alert of the account's current login was raised already."""
        ends, at = self.logins.get(key), self.latches["login"].get(f"{key}|{stage}")
        return _is_num(ends) and at is not None and abs(at - ends) < SAME_LOGIN

    def refilled(self, account, window):
        refill = window["refilled"]
        if window["state"] != "refilled" or not refill or rules.held(account):      # no refill brings it back
            return
        if self.cycle("refill", account, window, refill["at"]):
            before = refill["from"]
            if before is None or before >= STRIP_MIN_USED:       # a window that was all but empty is no news
                left = window.get("left")
                self.raise_alert("reset_confirmed", account, window,
                                 f"{account['label']}’s {rules.phrase(window)} limit refilled",
                                 f"{account['label']} has room again." if left is None
                                 else f"{rules.pct_left(left)}% left now.")

    def soon(self, account, window):
        if window["reset_state"] != "scheduled" or window["used"] < SOON_USED or rules.held(account):
            return
        secs = window["reset"] - self.now
        if secs <= self.reset_minutes * 60 and self.cycle("soon", account, window, window["reset"]):
            self.raise_alert("reset_soon", account, window, f"{account['label']}’s {rules.phrase(window)} limit resets soon",
                             f"It resets in {countdown_text(secs)}.")

    def use_it(self, account, window):
        """A weekly quota about to expire unused on an account you are not on (a stale reading only
        bounds `left` from above, so it never counts)."""
        if (window["kind"] != "weekly" or account["active"] or not account["switchable"]
                or account["age_tier"] == "stale" or rules.account_out(account) or window["left"] < USE_IT_LEFT
                or window["reset_state"] != "scheduled"):
            return
        secs = window["reset"] - self.now
        if secs <= USE_IT_WITHIN and self.cycle("use_it", account, window, window["reset"]):
            self.raise_alert("use_it", account, window, f"Use {account['label']}’s weekly quota",
                             f"{account['label']}’s weekly limit resets in {countdown_text(secs)} with "
                             f"{rules.pct_left(window['left'])}% unused.")

    def low(self, account, window, old):
        """The active account's window crossed the threshold downward; it re-arms 5 points above it."""
        key = f"{account['id']}|{window['id']}"
        left = window["left"]
        if left >= self.low_left + REARM:
            self.latches["low"].pop(key, None)
            return
        if left >= self.low_left or window["severity"] == "out":
            return
        if not self.arm("low", key):
            return
        previous = next((w for w in (old or {}).get("windows") or () if w["id"] == window["id"]), None)
        if previous is None or previous["left"] is None or previous["left"] < self.low_left:
            return      # no crossing was observed: a first reading, or the window was low already
        tail = None
        if account["active"] and account["provider"] == "claude_cli" and self.heir:
            tail = f"Next up: {self.heir}."
        elif window["reset"] is not None and window["reset"] > self.now:
            tail = f"It resets in {countdown_text(window['reset'] - self.now)}."
        self.raise_alert("low", account, window, f"{account['label']}’s {rules.phrase(window)} limit is running low",
                         _said(self.where(account), f"{rules.pct_left(left)}% left.", tail))

    def limit(self, account, window, best):
        """limit_reached once per episode: it ends when the window is no longer out. A window Claude locked
        says so (it is no quota used up, so it names no time to wait for) and lasts until a reading clears it. One that
        begins in the quiet hours `waits` for their end, and is told then if the account is still out and in use."""
        key = f"{account['id']}|{window['id']}"
        locked = rules.locked(window)
        if window["state"] != "out" and not locked:
            self.latches["limit"].pop(key, None)
            self.latches["limit"].pop(f"{key}|wait", None)
            return
        on_credits = account["id"] in self.latches["on_credits"]
        if (not on_credits and self.waits("limit", key)) or not self.arm("limit", key) or on_credits:
            return
        if locked:
            title = f"{account['label']}’s {rules.phrase(window)} limit is locked by Claude"
            back = "No refill brings it back."
        else:
            title = f"{account['label']} is out of its {rules.phrase(window)} limit"
            back = f"Back {back_when(window['reset'], self.now, self.tz)}." \
                if window["reset"] is not None and window["reset"] > self.now else "When it refills isn’t known yet."
        # What comes next, only for what this Mac uses: the terminals have not moved yet when this is raised.
        then = None
        if account["active"] and account["provider"] == "claude_cli" and self.heir:
            then = f"Terminals move to {self.heir}."
        elif account["active"] and best.get("state") == "ok" and best.get("account") != account["id"]:
            then = f"Best alternative: {best.get('label')}."
        self.raise_alert("limit_reached", account, window, title, _said(self.where(account), back, then))

    def suggest(self, account, best):
        """suggest_switch once per (active account, binding window cycle). Snoozing the alert only
        hides it (Store.update_alert); the cycle latch keeps it from being raised again. None for the terminals
        while auto-switch is on (as cli_policy reads the setting): it moves them itself."""
        if (not best.get("suggest_switch") or not best.get("account")
                or (account["provider"] == "claude_cli" and self.settings.get("cli_autoswitch", True))):
            return
        limiting = next((w for w in account["windows"] if w["binding"]), None)
        if self.cycle("suggest", account, limiting, limiting["reset"] if limiting else None):
            self.raise_alert("suggest_switch", account, limiting, f"{best['label']} has more room",
                             f"{best['label']} has {rules.pct_left(best['headroom'])}% left; "
                             f"{account['label']} is running low.")

    def on_credits(self, account):
        """The terminals' account is past a limit, its usage credits can still pay (`_spends`) and no other account
        can take over (`stranded`): real money from here on. One critical alert per episode, which ends when the
        account is back under the limit, no longer in use or its credits can pay no more (a pool that changes its
        mind does not end it). It says what `limit` would, so `limit` stays silent for this account meanwhile."""
        latch, credit = self.latches["on_credits"], _credit(account)
        out = account["active"] and account["provider"] == "claude_cli" and _full(account, self.settings, self.now)
        if not (out and _spends(credit)):
            if latch.pop(account["id"], None) is not None and out:
                # Its credits can pay no more: the terminals stop, and `limit` says so after all.
                for key in [key for key in self.latches["limit"] if key.split("|")[0] == account["id"]]:
                    del self.latches["limit"][key]
        elif self.stranded and not self.quiet and account["id"] not in latch:
            latch[account["id"]] = self.now
            label = account["label"]
            self.alerts.append(_alert("limit_reached", account["id"], OUT_OF_PLAN_WINDOW, f"{label} now spends usage credits",
                                      f"{label} is out of plan usage and now spends usage credits; no other account "
                                      "can take over.", self.now, "critical"))

    def spent(self, accounts):
        """Usage credits are real money at API prices: the amount rising is news at once, also when it rose
        while the service was stopped or the Mac slept (it waits out the quiet period), at most every
        CREDITS_EVERY while it keeps rising. The last amount announced stays the baseline until the next
        alert, so a rise that came too soon for one is still announced. A first reading is a baseline and a
        lower amount a new month: neither is an event. Credit fields never gate a switch (cli_policy)."""
        latch, told = self.latches["credits"], self.latches["credits_told"]
        for account, credit in _payers(accounts):
            key, used, limit = account["id"], credit["used"], credit.get("limit")
            base = latch.get(key)
            if base is None or used < base:
                latch[key] = used
            elif (not self.quiet and money(used, credit) != money(base, credit)
                  and self.now - told.get(key, -math.inf) >= CREDITS_EVERY):
                latch[key], told[key] = used, self.now
                share = used / limit * 100 if _is_num(limit) and limit > 0 else credit.get("percent")
                level = "critical" if _is_num(share) and share >= CREDITS_CRITICAL else "warning"
                amount = money(used, credit)
                tail = f" ({amount} of {money(limit, credit, fit=True)})" if _is_num(limit) else ""
                self.alerts.append(_alert("limit_reached", key, SPENT_WINDOW, f"{account['label']} is spending usage credits",
                                          f"{account['label']} spent {amount} of usage credits this month{tail}.",
                                          self.now, level))

    def runway(self, forecast):
        """The terminal pool's run-out (`runway.forecast`), once per event and once more when it comes close (the latch
        "critical"). An event lasts until the forecast recovers or the refill its alert named has come; an idle
        night (confidence low) says nothing either way, and the morning's forecast is still the same event.
        Once the pool has run dry (`stranded`) auto-switch's "Every Claude Code account is out" says so."""
        latch = self.latches["runway"]
        for key, refill in list(latch.items()):
            if 0 < refill <= self.now:
                del latch[key]
        if not isinstance(forecast, dict) or forecast.get("confidence") != "ok":
            return
        out, gap, refill = forecast.get("runs_out_at"), forecast.get("gap_s"), forecast.get("refill_after_out_at")
        away = math.inf if out is None else out - self.now
        if away > RUNWAY_CLEAR or (gap is not None and gap < RUNWAY_GAP_CLEAR):
            latch.clear()
            return
        if away > RUNWAY_REARM:
            latch.pop("critical", None)
        level = "critical" if away < RUNWAY_CRITICAL else "warning"
        if (level in latch or self.quiet or self.stranded or away >= RUNWAY_SOON or self.quiet_hours()
                or (gap is not None and gap <= RUNWAY_GAP)):
            return
        latch[level] = latch["warning"] = refill or 0
        if refill is None:
            message = "No weekly reset is known after that."
        else:
            # "The first" only when none comes before the run-out.
            sooner, when = forecast.get("next_refill_at"), _around(refill, 5, self.tz, self.now)
            message = (f"That’s before the next weekly reset, {when}." if sooner is not None and sooner < out
                       else f"That’s before the first weekly reset, {when}.")
        self.alerts.append(_alert("limit_reached", None, RUNWAY_WINDOW,
                                  f"Terminals may run out around {_around(out, 60, self.tz, self.now)}", message, self.now))

    def usage_report(self, report):
        """The next change to Claude's usage report must not pass in silence (`usage.report_status`): one alert while
        its answers do not tell the limits, which the engine dismisses when readings return, and one per new limits[]
        kind. Both wait out the quiet period and the quiet hours: a change during a sleep is still news. The first
        names no cause: a changed report, an outage answering with no JSON and lapsed plans look alike."""
        latch, report, hold = self.latches["report"], report or {}, self.quiet or self.quiet_hours()
        if not report.get("down"):
            latch.pop("down", None)
        elif "down" not in latch and not hold:
            latch["down"] = self.now
            self.alerts.append(_alert("limit_reached", None, USAGE_REPORT_WINDOW, "AccountDeck can’t read Claude’s limits",
                                      "It keeps trying. Switching still works.", self.now))
        for kind in report.get("kinds") or ():
            if f"kind|{kind}" not in latch and not hold:
                latch[f"kind|{kind}"] = self.now
                self.alerts.append(_alert("limit_reached", None, USAGE_KIND_WINDOW, "Claude reports a new kind of limit",
                                          f"Claude’s usage report now has a limit called “{title(kind)}”. AccountDeck counts "
                                          "it for your terminals unless it belongs to another app or model.", self.now))

    def forget(self, accounts):
        """Drops the latches of removed accounts and of cycles that ended long ago."""
        self.latches = {group: {key: at for key, at in latch.items()
                                if (group in ("runway", "report", "together", "copied", "claimed", "told")
                                    or key.split("|")[0] in accounts)
                                and (group not in CYCLE_GROUPS or self.now - at <= KEEP)}
                        for group, latch in self.latches.items()}


class AlertEngine:
    def __init__(self, *, started):
        self.hold_until = started + HOLD
        self.primed = False
        self.told = []          # what the link service told since the last evaluation (`tell`)

    def tell(self, window, at, *, account=None, provider="claude_cli", **args):
        """What another Mac did, as the link service hears of it: `LinkService.alert` hands a window of TOLD here instead
        of raising it, with `link_alert`'s arguments and `at`, when it happened. The next evaluation raises it, when the
        quiet hours are over, and the latches keep it till then (`_Run.afar`), so `args` must be JSON. Safe from another
        thread."""
        if window not in TOLD or provider not in APP_NAMES or not _is_num(at):
            raise ValueError(f"Not what another Mac did: {window!r}.")
        args = json.loads(json.dumps(args))        # as the latches will keep it; TypeError here rather than later
        self.told.append({"window": window, "at": at, "account": account, "provider": provider, "args": args})

    def resumed(self, now):
        """A resume from sleep: hold again, and prime again on the next observation."""
        self.hold_until = max(self.hold_until, now + HOLD)
        self.primed = False

    def evaluate(self, prev_state, state, latches, now, *, low_left=15, reset_minutes=15, tz=None, logins=None,
                 stranded=False, report=None, lent=(), elsewhere=()):
        """(new alerts, latches). Alerts are dicts for Store.add_alert; `latches` is the stored
        `alert_latches` value (not modified) and the returned one replaces it. `prev_state` is the
        state of the previous evaluation, which tells a downward crossing from a window that was
        low already. `logins` maps terminal account ids to the end of their saved login (unix
        seconds, None when unknown). `stranded` says no terminal account can take over from the active
        one (cli_policy's `exhausted`). `report` is `usage.report_status`. `lent` and `elsewhere`: `link_parts`. What
        `tell` took since the last evaluation goes into the latches, or is raised."""
        told = self.told[:]
        quiet = not self.primed or now < self.hold_until
        self.primed = True
        state = state or {}
        previous, saved = _accounts(prev_state), _accounts(state)
        # A Linked Mac leaves what it has from the Main Mac, and the accounts of the deck, to the Main Mac.
        current = {key: a for key, a in saved.items() if key not in elsewhere and not a.get("remote")}
        theirs = [a for key, a in saved.items() if key not in current]
        link = state.get("link") or {}
        terminal = (state.get("providers") or {}).get("claude_cli") or {}
        auto = terminal.get("autoswitch") or {}
        heir = next((row["label"] for row in auto.get("next_up") or () if not row.get("skip")), None) \
            if auto.get("enabled") and not auto.get("paused") else None
        run = _Run(_latches(latches), now, quiet, tz, low_left, reset_minutes, logins, stranded, state.get("settings"),
                   lent, heir)
        best = (state.get("now_band") or {}).get("best") or {}
        for account in current.values():
            run.account(account, previous.get(account["id"]), best.get(account["provider"]) or {})
        run.together(current.values())
        if not any(a["active"] and a["provider"] == "claude_cli" for a in theirs):      # else the pool is the Main Mac's
            run.runway(terminal.get("runway"))
        if link.get("role") != "linked":
            run.usage_report(report)
        run.copied(link)
        run.afar(link, current, told)
        # Last: merged notifications lead with the newest alert, and this is money. Once for each person: a Claude
        # Desktop row here of an account of the Main Mac spends the same.
        people = {(a.get("email") or "").casefold() for a in theirs} - {""}
        run.spent([a for a in current.values() if (a.get("email") or "").casefold() not in people])
        run.forget(current)
        del self.told[:len(told)]
        return run.alerts, run.latches


def all_out(decision, now):
    """Auto-switch has nowhere to go: cli_policy's `exhausted`, in its own words. Not critical where only a model's own
    limit is spent everywhere, as the terminals still work for the other models."""
    return _alert("limit_reached", None, ALL_OUT_WINDOW, decision["title"], decision["reason"], now,
                  "warning" if decision["models"] else "critical")


def claude_code_mismatch(version, passed, problems, now):
    """The compatibility watch's one alert for a Claude Code version (doctor.watch): a limit_reached alert like the
    runway's (the kind notifications carry), told apart by its `window`."""
    since = f" It last matched {passed}." if passed else ""
    return _alert("limit_reached", None, CLAUDE_CODE_WINDOW, f"Claude Code {version} no longer matches AccountDeck",
                  " ".join(problems[:3]) + since + " Terminal switching may not work until AccountDeck is updated.", now)


def switch_result(label, provider, verified, now, *, reason=None, before=None):
    """The switch_result alert for a finished switch (`verified` as in the SwitchReport); its `window` is the app.
    `reason`: why auto-switch made it, or why it failed; `before`: the label of the account still in use after one
    that failed."""
    name = APP_NAMES.get(provider, "the app")
    if verified == "verified":
        return _alert("switch_result", None, provider, f"Switched {name} to {label}",
                      reason or f"It is signed in as {label}.", now)
    if verified == "unconfirmed":
        return _alert("switch_result", None, provider, f"Switched {name} to {label}",
                      f"{name[:1].upper()}{name[1:]} is open. Its sign-in isn’t confirmed yet.", now, "info")
    why = reason or ("It opened a different account. Choose in AccountDeck which sign-in it keeps." if provider == "claude"
                     else f"It isn’t signed in as {label}.")
    return _alert("switch_result", None, provider, f"Couldn’t switch {name} to {label}",
                  _said(f"{why.rstrip('. ')}.", before and f"{before} is still in use."), now, "critical")


def provider_of(alert):
    """The app an alert without an account is about, or None: the state's `alerts[].provider` (SPEC §8.3)."""
    if alert["kind"] == "switch_result":
        return alert["window"]
    terminals = (RUNWAY_WINDOW, ALL_OUT_WINDOW, CLAUDE_CODE_WINDOW, USAGE_REPORT_WINDOW, USAGE_KIND_WINDOW)
    return "claude_cli" if alert["kind"] == "credential_expired" or alert["window"] in terminals else None


# ---- the service itself (engine.Watchdog, Engine.announce): kind "service", never about one account ----

def restarted_itself(reason, now, *, interrupted=None, stalled=None):
    """`stalled`: for how many seconds it was stuck, where that is known (the watchdog's `stalled_s`)."""
    if reason == "db_damaged":
        why = "It found damage in its database."
    else:
        why = f"It was stuck for {_span(stalled)}." if stalled and stalled >= 1 else "It was stuck."
    then = ("An action under way was cut short. If AccountDeck asks which sign-in to keep, choose that first."
            if interrupted else "Nothing was switched.")
    return _alert("service", None, None, "AccountDeck restarted itself", f"{why} {then}", now)


def restarts_braked(reason, count, now):
    """After `count` restarts within an hour it stays as it is. The list of what needs the owner says the rest."""
    return _alert("service", None, None, "AccountDeck keeps getting stuck",
                  "More\u00a0› Diagnostics in its window shows why.", now)


def port_moved(wanted, port, now):
    return _alert("service", None, None, "AccountDeck moved to another port", "Open it from the menu bar.", now)


def database_restored(backup_at, now, *, why="damaged", back=0, lost=0, checked=True, tz=None):
    """A restored database: what was lost (everything recorded since `backup_at`) and how the logins fared."""
    parts = [f"Its database was {why}, so it went back to the backup of {clock_text(backup_at, now, tz)}. Usage readings "
             "and changes to settings since then are gone."]
    if not checked:
        parts.append("Your saved logins are in the encrypted vault, which a backup does not touch, but the keychain did "
                     "not answer, so they could not be checked yet.")
    elif lost:
        parts.append(f"{lost} saved login(s) could not be read and need signing in again (an account removed since the "
                     "backup shows up this way: remove it again). The others are safe in the encrypted vault, which a "
                     "backup does not touch.")
    else:
        parts.append("Your saved logins are safe: they live in the encrypted vault, which a backup does not touch.")
    if back:
        parts.append(f"{back} account(s) added since the backup came back from the vault.")
    parts.append("The old file is kept in the backups folder.")
    return _alert("service", None, None, "AccountDeck restored its database", " ".join(parts), now)


def database_damaged(has_backup, now):
    tail = ("It restarts as soon as it can and restores its newest backup." if has_backup else
            "It has no backup yet, so it keeps running on the file as it is. Your saved logins are safe in the "
            "encrypted vault.")
    return _alert("service", None, None, "AccountDeck found damage in its database", tail, now)


# ---- linked Macs: kind "link", told apart by `window` (SPEC §8.3) ----

def _swap_title(label, leave, pays=False, **_):
    return f"{label} now spends usage credits" if pays else {
        "out": f"{label} is out", "login": f"{label} needs a new sign-in"}.get(leave, f"{label} is almost out")


def _swap_blocked(label, main, leave, reachable, why, pays=False, **_):
    """With the args of the link's notice `keeping`: `why` is what a Main Mac that is `reachable` says when it has none to
    give (cli_policy.LEND_WHY). `leave` is cli_policy's; `pays` is cli_auto.pays: it goes on, with real money."""
    then = ("spends real money" if pays else f"keeps using {label} until 1% is left" if leave == "threshold" else
            "has no other account to go on with")
    return _said(why if reachable else f"{main} can’t be reached, so", f"Claude Code here {then}.",
                 pays and f"To stop it, turn {label}’s usage credits off on claude.ai under Settings › Usage.")


def _link_down(me, names, age, **_):
    return (f"Last heard {_span(age)} ago. Look whether it is on and AccountDeck runs there. "
            f"{_names(names)} {'keeps' if len(names) == 1 else 'keep'} working on {me}.")


def _ghost(app, mac, label, holder, uses, **_):
    """`holder`: None when `label` is on this Mac, or on none; `uses`: None when no account could take its place."""
    place = f", which is on {holder} now" if holder else ""
    then = f"It uses {uses} again." if uses else "It asks for a sign-in now."
    return f"{app} on {mac} had gone back to an old sign-in of {label}{place}. {then}"


def _restored(labels, other, signin=(), **_):
    """With the args of the link's notice `restored`: `labels`, the old sign-ins the restore put away, and `signin`, the
    accounts that ask for a new sign-in because the one in the copy was out of date (§0A A31 point 2). Either list may be
    empty, not both; a notice without `signin` reads as before it had one. The page says the same (`needs.restored*`)."""
    away = asks = None
    if len(labels) > 1:
        away = f"It still held {_names(labels)}. Those old sign-ins were put away."
    elif labels:
        away = (f"It still held {_names(labels)}, which {f'is on {other}' if other else 'has moved since'}. "
                "That old sign-in was put away.")
    if signin:
        asks = (f"{_names(signin)} need new sign-ins. The ones in the copy were out of date." if len(signin) > 1
                else f"{_names(signin)} needs a new sign-in. The one in the copy was out of date.")
    return _said(away, asks)


def _claimed(main, mac, labels, left=False, away=True, **_):
    """`left`: the claim was made in that Mac's goodbye, so there is no Mac to remove (SPEC §0A A36 point 2). `away`
    false: this Mac had no sign-in of its own to put away for it (§0A A38 point 4)."""
    them, own = ("them", "sign-ins for them") if len(labels) > 1 else ("it", "sign-in for it")
    if away is False:
        unlent = f"{main} has no record of lending {them} to {mac}."
        return unlent if left is True else f"{unlent} If {mac} shouldn’t have {them}, remove {mac} in Settings › Macs."
    if left is True:
        return f"{main} put its own {own} away when {mac} was unlinked. To use {them} on {main}, sign in again."
    return f"{main} put its own {own} away. If that’s wrong, remove {mac} in Settings › Macs."


def _by_hand(label, main, outcome, **_):
    once = "once no session uses it here"
    return (f"{main} already has {label}, so this sign-in is put away {once}." if outcome == "retired"
            else f"It goes to {main} {once}.")


def _delivered(main, waits=False, **_):
    """`waits`: the Main Mac had no row of the account and its `accept_new` is on, so the account waits for the owner
    there (§6.5, §0A A18 point 1 f, A23 point 4). The second sentence is the Add sheet's (`signin.addedWaits`)."""
    return _said("It is kept there now.", f"{main} uses it once you accept it there." if waits else None)


def _added_title(mac, email=None, **_):
    """By the e-mail the provider gave, never by the label, which the other Mac chose (§0A A21 point 2; the item and
    the history line say it so too)."""
    return f"{mac or 'Another Mac'} added {email or 'an account'}"


def _added(main, mac, app, accepted=False, **_):
    """`accepted`: the Main Mac takes what another Mac brings as it comes (its setting `link_accept_new` off). The last
    sentence is the item's (§8.6, §0A A21 point 4)."""
    return _said(f"{main} uses it like any other {app} account." if accepted
                 else f"{main} doesn’t use this {app} account until you accept it.",
                 f"If you don’t know this account, remove {mac} in Settings › Macs." if mac
                 else "If you don’t know this account, remove it.")


def _copied_title(mac, **_):
    return f"This AccountDeck was copied from {mac or 'another Mac'}"


def _copied(mac, signed_in=(), **_):
    """With the args of the link's notice `copied`: `mac` is None when nothing here knows that Mac's name, `signed_in` the
    apps that still have a sign-in that came along (Codex while it runs, or one that can't be saved)."""
    out = [APP_NAMES[app] for app in LINK_PROVIDERS if app not in signed_in]
    signed_out = f", and {_names(out)} {'are' if len(out) > 1 else 'is'} signed out" if out else ""
    return _said(f"The sign-ins from {mac or 'that Mac'} are off here{signed_out}.",
                 *(f"{APP_NAMES[app]} is still signed in with a copied sign-in." for app in signed_in),
                 "Open AccountDeck to choose what to do.")


# window -> (level, title, message): the words, or what makes them. `label`, `old`, `new`, `uses`, `names` and `labels`
# are accounts by their labels (the last two lists); `me`, `main`, `mac`, `other`, `holder` and `giver` Macs by their
# names; `minutes` is the setting link_return_minutes, `age` and `days` the time since a Mac was heard (seconds, days).
LINK = {
    "moved_here": ("info", "{me} uses {label} now", "It goes back to {main} {minutes} after the last session."),
    "took_one": ("info", "Claude Code started on {me}", "It uses {label}, from {main}."),
    "went_back": ("good", "{label} is back on {main}", "No {app} session ran on {mac} for {minutes}."),
    "swapped": ("info", "Swapped {old} for {new}", "{old} was out and went back to {main}."),
    "swap_blocked": ("critical", _swap_title, _swap_blocked),
    "link_down": ("warning", "Can’t reach {main}", _link_down),
    "mac_quiet": ("warning", "{mac} hasn’t been heard from in {days} days",
                  "It holds {names}. If {mac} is lost, remove it in Settings › Macs."),
    "delivered": ("good", "{label}’s sign-in reached {main}", _delivered),
    "version_gap": ("warning", "Update AccountDeck on {mac}", "{mac} runs {old}; {other} runs {new}."),
    "unusable": ("warning", "{app} sign-ins from {giver} didn’t work on {mac}",
                 "Nothing was lost. {label} is still on {giver}."),
    "ghost": ("info", "An old sign-in of {label} was put away", _ghost),
    "restored": ("warning", "AccountDeck’s data on {mac} was restored from a copy", _restored),
    "claimed": ("warning", "{mac} says it has {labels}", _claimed),       # raised by `_Run.afar`, from the notice
    # SPEC §0A A11, point 4.
    "wrong_account": ("warning", "{mac} sent a sign-in for {label} that belongs to another account",
                      "It was not used."),
    "by_hand": ("info", "{label} was signed in on {me}", _by_hand),
    "put_away": ("info", "{label} is signed in already", "{mac} is using {label}, so the new sign-in was put away."),
    # SPEC §0A A15, point 5. Not raised by the service: `_Run.copied` does it, from the state.
    "copied": ("warning", _copied_title, _copied),
    # SPEC §0A A18, point 4. `_Run.afar` raises them: `added` from the state, `removed_afar` as the service tells it.
    "added": ("warning", _added_title, _added),
    "removed_afar": ("warning", "{mac} removed {label}",
                     "The {app} account is gone from AccountDeck, with its sign-in. If that wasn’t you, remove {mac} in "
                     "Settings › Macs."),
}


def link_alert(window, now, *, account=None, provider="claude_cli", **args):
    """The alert `LinkService.alert` raises for `window`, worded with the names in LINK. `account` is the id of the
    account it is about in this Mac's own state, or None; `provider` the app."""
    level, *words = LINK[window]
    args["app"] = APP_NAMES[provider]
    if "minutes" in args:
        hours, rest = divmod(args["minutes"], 60)
        args["minutes"] = _span(hours * 3600) if rest == 0 else f"{args['minutes']} minutes"
    said = {**args, **{key: _names(args[key]) for key in ("names", "labels") if key in args}}
    heading, message = (text(**args) if callable(text) else text.format(**said) for text in words)
    return _alert("link", account, window, heading, message, now, level)


def of_mac(alert, mac, macs):
    """`alert` as a notification when Macs are linked: one about the terminals, an app or AccountDeck on the Mac that
    raised it (`mac`, its name) says which Mac that is, unless it names one of `macs` already (DESIGN §6.5). The rest is
    about an account wherever it is, or is of kind `link`, which names its Macs."""
    message = alert["message"] or ""
    if (alert["kind"] not in (*OF_ONE_MAC, "limit_reached") or alert["window"] in (SPENT_WINDOW, USAGE_KIND_WINDOW)
            or any(name in message for name in macs)):
        return alert
    return {**alert, "message": _said(f"On {mac}.", message)}
