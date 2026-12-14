"""Notification delivery policy (PLAN §8.3): which stored alerts reach a sink, and when.

Pure: `Notifier.poll` depends only on its arguments and on what the notifier remembers (the alert
ids it has settled, when its sink last delivered, the start/resume hold). Alerts are the state's
`alerts` list (`Store.alerts()`, newest first) and settings are the state's public settings.

Two sinks read the same alerts: `page` (in-page toasts) and `desktop` (macOS notifications from the menu bar
item, platform/notify_mac.py). A sink
delivers an alert at most once. A disabled sink drops it, and so do quiet hours unless it is critical (what is still
to be told when they end, alerts.py raises only then: `_Run.quiet_hours`); the start/resume hold, the
spacing between deliveries and a desktop that is not accepting notifications only defer it, for at most
`EXPIRE` seconds after it was raised.

With linked Macs one alert is shown on one Mac (SPEC §7.3): the one in use, or the Linked Mac that raised it when it is
critical. `mac_in_use` and `Router`, which the link service asks what to give this Mac's notifier in place of its own
alerts. What another Mac did or holds (`ABOUT_A_MAC`, SPEC §0A A18 point 4) is shown on the Main Mac as well, also with
alerts turned off, which another Mac can do; there quiet hours and a sleep hold it back instead of dropping it. The Mac
in use shows it besides by the ordinary rule.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
import time

from .contract import ALERT_KINDS, LEVELS
from .link.protocol import HEARD_FOR

HOLD = 120.0      # nothing is delivered for 2 min after start and after a resume
EXPIRE = 300.0    # an alert still waiting after 5 min is old news: only the dashboard keeps it
# One in-page toast a minute (§6.10); desktop notifications at least 20 s apart (§8.2). Alerts that arrive
# while a sink waits for its gap are merged into its next delivery.
GAP = {"page": 60.0, "desktop": 20.0}
# Desktop notifications carry the kinds that are on by default for browser notifications (§7.14).
KINDS = {"page": frozenset(ALERT_KINDS),
         "desktop": frozenset({"reset_confirmed", "limit_reached", "credential_expired", "switch_result", "service",
                               "link"})}
SINKS = tuple(GAP)
# An account may be called by its email address: a notification, which others can see, says only the part before the @.
EMAIL = re.compile(r"([\w.%+'-]+)@[\w-]+(?:\.[\w-]+)+")
# These are about one Mac, so with linked Macs the same words from two of them are two pieces of news.
OF_ONE_MAC = frozenset({"switch_result", "service"})
# How the id of a Main Mac's alert begins in what a Linked Mac's notifier is given (`Router.linked`).
THEIRS = "lk_"
# What another Mac did or holds, of the kind `link` (SPEC §0A A18 point 4): the Main Mac shows it whichever Mac is in use,
# and that one too unless it is the Mac the alert is about (`Router`). On the Main Mac it comes whatever `alerts_enabled`
# says, as a Mac in the wrong hands can turn that off from afar, and waits out quiet hours and a sleep (`Notifier`); the
# Mac in use shows its copy (`lk_`) by the ordinary rule. The Main Mac puts it away or snoozes it for no request from
# afar (`about_another_mac`, which the service asks).
ABOUT_A_MAC = frozenset({"claimed", "added", "wrong_account", "removed_afar", "mac_quiet"})
# A Mac still heard this long after an alert was raised has shown it: its deck (at most 30 s later), its menu bar's next
# look (5 s) and the gap between two notifications (20 s).
SHOWN_WITHIN = 60.0


@dataclass(frozen=True)
class Delivery:
    sink: str
    # "kind|account|window" of the alert it leads with, and "|lk" after that of a Main Mac's: a newer one with the same
    # key replaces it. macOS hands the key back on a click, so it also tells whose view to open.
    key: str
    ids: tuple[str, ...]    # every alert this delivery covers, the one it leads with first
    title: str
    message: str
    level: str              # the most severe level among the covered alerts
    at: float


def about_another_mac(alert) -> bool:
    """True for an alert that tells what another Mac did or holds (ABOUT_A_MAC): no request from afar puts it away."""
    return alert.get("kind") == "link" and alert.get("window") in ABOUT_A_MAC


def _told_here(alert) -> bool:
    """What another Mac did, raised on this Mac: not the copy of the Main Mac's that a Linked Mac in use is given."""
    return about_another_mac(alert) and not alert["id"].startswith(THEIRS)


def _about(alert, names):
    """The id of the Mac an alert about another Mac is about: the one whose name begins its title, the longest one when
    a name begins another ("MacBook Pro 2" and "MacBook Pro"). `names`: each Mac's name by its id."""
    title = alert.get("title") or ""
    return max(((len(name), mac) for mac, name in names.items() if name and title.startswith(f"{name} ")),
               default=(0, None))[1]


def in_quiet_hours(hours, local_hour: int) -> bool:
    """Whether `local_hour` falls in the quiet window [start, end), which may wrap past midnight."""
    if not hours:
        return False
    start, end = hours
    if start <= end:
        return start <= local_hour < end
    return local_hour >= start or local_hour < end


def mac_in_use(main, idle, others, now):
    """The id of the Mac in use: the one with the shortest time since its last input. `main` and `idle` are the Main
    Mac's own id and time (platform/idle.py), `others` (id, the time that Mac last reported, when that was heard) for
    each Linked Mac: only one heard within HEARD_FOR counts, with the age of what it said added. When nothing is known,
    the Main Mac."""
    known = [(idle, 0, main)] if idle is not None else []
    for mac, idle_s, heard in others:
        if idle_s is not None and heard is not None and now - heard <= HEARD_FOR:
            known.append((idle_s + max(0.0, now - heard), 1, mac))
    return min(known, default=(0, 0, main))[2]


class Router:
    """Which of the linked Macs shows an alert as a notification (SPEC §7.3). If each decided for itself, one raised
    while the owner walks from one Mac to the other would be shown twice or not at all, so the Main Mac decides once
    for each of its alerts. LinkService keeps one Router, from its start, and calls it under its own lock."""

    def __init__(self, started: float):
        self.started = started
        self.kept: dict[str, tuple] = {}      # alert id -> (the Mac that shows it, when it was raised)

    def aim(self, alerts, me, in_use, heard, now, *, names) -> dict[str, str]:
        """On the Main Mac (`me`), for each of its alerts the Mac that shows it: the one in use when the alert was new,
        unless the alert tells what that very Mac did (ABOUT_A_MAC). The deck says it as `for`. One aimed at a Mac that
        went silent before it can have shown it becomes the Main Mac's own. `heard`: when each Linked Mac was last
        heard; `names`: the name of each Mac of the link by its id."""
        self.kept = {key: (mac, at) for key, (mac, at) in self.kept.items() if now - at <= EXPIRE}
        for alert in alerts:
            at = alert["at"]
            if not (self.started <= at and now - at <= EXPIRE):      # no notifier shows it
                continue
            shows = me if about_another_mac(alert) and _about(alert, names) == in_use else in_use
            mac, _ = self.kept.setdefault(alert["id"], (shows, at))
            last = heard.get(mac, -math.inf)
            if mac != me and now - last > HEARD_FOR and last - at < SHOWN_WITHIN:
                self.kept[alert["id"]] = (me, at)
        return {alert["id"]: self.kept.get(alert["id"], (me, 0))[0] for alert in alerts}

    def main(self, alerts, me, in_use, heard, now, *, names) -> list:
        """What the Main Mac's (`me`) own notifier is given: the alerts `aim` gives it, and every one about what another
        Mac did, which the Main Mac shows whichever Mac is in use (SPEC §0A A18 point 4). The arguments are `aim`'s."""
        aimed = self.aim(alerts, me, in_use, heard, now, names=names)
        return [alert for alert in alerts if aimed[alert["id"]] == me or about_another_mac(alert)]

    def linked(self, own, deck, received, me, now, *, offline) -> list:
        """What the notifier of a Linked Mac (`me`) is given: its own alerts while it is the Mac in use or the Main Mac
        is `offline`, its critical ones always, as no other Mac knows of them, and the alerts of `deck` (None before the
        first) that are meant for it, as `lk_al_<n>`. What both Macs raised about an account or the link is said once.
        The two clocks may differ, so the age of the deck's alerts is taken from the deck: `received` is when it came,
        by this Mac's clock."""
        deck = deck or {}
        shows = offline or deck.get("in_use") == me
        found = [alert for alert in own if shows or alert.get("level") == "critical"]
        said = {(alert["kind"], alert["title"]) for alert in found
                if now - alert["at"] <= EXPIRE and alert["kind"] not in OF_ONE_MAC}
        self.kept = {key: (mac, at) for key, (mac, at) in self.kept.items() if now - at <= 2 * EXPIRE}
        for alert in deck.get("alerts") or ():
            if alert["for"] == me and (alert["kind"], alert["title"]) not in said:
                # Kept from the first deck that had it: one that came more slowly would make it look newer.
                key = THEIRS + alert["id"]
                _, at = self.kept.setdefault(key, (me, received - (deck["at"] - alert["at"])))
                found.append({**alert, "id": key, "at": at})
        return found


class Notifier:
    """The delivery policy of one sink. `started` is when this run of AccountDeck began: alerts
    raised earlier were someone else's news and are never delivered."""

    def __init__(self, sink: str, *, started: float, localtime=time.localtime):
        if sink not in GAP:
            raise ValueError(f"Unknown notification sink {sink!r}.")
        self.sink, self.started, self.localtime = sink, started, localtime
        self.hold_until = started + HOLD
        # Delivered or dropped alert ids, with when that happened. An id is forgotten after EXPIRE:
        # by then the alert is too old to be delivered anyway.
        self.settled: dict[str, float] = {}
        self.last: float | None = None      # when this sink last delivered
        # Alerts about another Mac (ABOUT_A_MAC) that wait, with when their EXPIRE starts: when they were raised, or
        # when quiet hours or a sleep (`resumed`) last held them back.
        self.held: dict[str, float] = {}

    def resumed(self, now: float) -> None:
        """A resume from sleep: hold again for `HOLD` seconds. What another Mac did, held back before the sleep, is not
        old news after it."""
        self.hold_until = max(self.hold_until, now + HOLD)
        self.held = dict.fromkeys(self.held, now)

    def poll(self, alerts, settings, now: float, *, accepting: bool = True) -> Delivery | None:
        """The delivery due now, or None. `accepting` is the desktop's answer to "may I notify?" (False
        while macOS has not allowed notifications yet); False defers."""
        settings = settings or {}
        self.settled = {alert_id: at for alert_id, at in self.settled.items() if now - at <= EXPIRE}
        waiting = []
        for alert in alerts or ():
            alert_id = alert.get("id")
            if not isinstance(alert_id, str) or alert_id in self.settled:
                continue
            if self._deliverable(alert, now):
                waiting.append(alert)
            else:
                self.settled[alert_id] = now
        self.held = {alert["id"]: self.held.get(alert["id"], alert["at"]) for alert in waiting if _told_here(alert)}
        if not waiting:
            return None
        if self.sink == "desktop" and not settings.get("notifications", True):      # this Mac's own switch
            self._settle(waiting, now)
            return None
        if not settings.get("alerts_enabled", True):
            # Shared by the linked Macs, so one of them may have turned it off: what another Mac did comes all the same.
            self._settle([alert for alert in waiting if not _told_here(alert)], now)
            waiting = [alert for alert in waiting if _told_here(alert)]
        if in_quiet_hours(settings.get("quiet_hours"), self.localtime(now).tm_hour):
            # A critical alert is let through: every account is out, a switch failed, a swap can't be made, real money
            # is being spent (alerts.py). What another Mac did waits for their end; the rest is dropped.
            self._settle([alert for alert in waiting if alert.get("level") != "critical" and not _told_here(alert)], now)
            self._hold([alert for alert in waiting if alert.get("level") != "critical"], now)
            waiting = [alert for alert in waiting if alert.get("level") == "critical"]
        if (not waiting or now < self.hold_until or not accepting
                or (self.last is not None and now - self.last < GAP[self.sink])):
            return None
        self._settle(waiting, now)
        self.last = now
        return _merge(self.sink, waiting, now)

    def _settle(self, alerts, now) -> None:
        for alert in alerts:
            self.settled[alert["id"]] = now
            self.held.pop(alert["id"], None)        # shown or dropped: a sleep doesn't make it news again

    def _hold(self, alerts, now) -> None:
        self.held.update((alert["id"], now) for alert in alerts if _told_here(alert))

    def _deliverable(self, alert, now) -> bool:
        at = alert.get("at")
        return (alert.get("kind") in KINDS[self.sink] and not alert.get("dismissed")
                and alert.get("snoozed_until") is None and isinstance(at, (int, float))
                and self.started <= at and now - max(at, self.held.get(alert["id"], at)) <= EXPIRE)


def _merge(sink, alerts, now) -> Delivery:
    """One delivery for every waiting alert: the newest one's text, a critical one's before any other, and "(+n more)"
    for the rest (the page's `alerts.more` copy)."""
    alerts = sorted(alerts, key=lambda alert: (alert.get("level") == "critical", alert["at"]), reverse=True)
    first = alerts[0]
    message = first.get("message") or ""
    if len(alerts) > 1:
        message = f"{message} (+{len(alerts) - 1} more)".strip()
    level = max((alert.get("level") for alert in alerts), key=lambda lvl: LEVELS.index(lvl) if lvl in LEVELS else 0)
    key = "|".join(str(first.get(part) or "") for part in ("kind", "account", "window"))
    if first["id"].startswith(THEIRS):
        key += "|lk"
    return Delivery(sink, key, tuple(alert["id"] for alert in alerts), EMAIL.sub(r"\1", first.get("title") or ""),
                    EMAIL.sub(r"\1", message), level if level in LEVELS else "info", now)
