"""Every text the link shows (SPEC §8), built on the server and display-ready as `rules.py`'s texts are; the page does
not mirror them. Where the design's copy deck (DESIGN §7, web/js/copy.js) has the same message, its words stand here too:
a page that knows a kind uses its own, and this text is what the menu, a log or an older page shows.

Texts name Macs by their display names and accounts by their labels, never by an identity. A button that acts on
another Mac names it ("Switch Mac Studio to Work…"). Countdowns come as a time plus a text; the page may re-render
the countdown with the mirrored `countdown_text`.
"""
from __future__ import annotations

from .. import alerts
from ..rules import clock_text, countdown_text
from .protocol import LINK_PROVIDERS

TEST_MAC = "Test Mac"                      # this Mac's name in safe mode (§4.1)
NOT_LINKED = "This Mac isn’t linked."      # link.connection.text while standalone
NO_MAC = "No Mac is linked."               # ... and of a Main Mac that has no Linked Mac
APPS = {provider: alerts.APP_NAMES[provider] for provider in LINK_PROVIDERS}


# ---- lengths of time ----

def ago(seconds):
    """"3 s ago", "2 min ago", "2 hours ago", "3 days ago"."""
    if seconds < 60:
        return f"{max(int(seconds), 1)} s ago"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    count, unit = (int(seconds // 3600), "hour") if seconds < 86400 else (int(seconds // 86400), "day")
    return f"{count} {unit}{'' if count == 1 else 's'} ago"


def _minutes(count):
    """The setting link_return_minutes as the copy deck has it: "30 min", "2 h"."""
    return f"{count // 60} h" if count % 60 == 0 else f"{count} min"


# ---- refusals (§5.2, §5.3) ----
GONE = "That Mac isn’t linked any more."
UNKNOWN_CARRIER = "AccountDeck doesn’t know this link’s carrier."
THE_MAIN = "the Main Mac"            # a Main Mac whose name isn't known here
AN_ACCOUNT = "An account"            # an account whose label isn't known here


def no_deck_yet(main):
    """The Main Mac's view before its first deck came (§5.2)."""
    return f"Waiting for {main}’s accounts."
ON_A_LINKED_MAC = "Do this on the Linked Mac."
NOT_COPIED = "This AccountDeck isn’t a copy from another Mac."


def do_this_on(mac):
    return f"Do this on {mac}."


def change_there(main, label):
    """In a Linked Mac's own view, about an account of the Main Mac's list."""
    return f"Choose {main} at the top right to change {label}."


def unreachable(main):
    return f"Can’t reach {main}."


def no_answer(main):
    return f"{main} didn’t answer in time. Try again."


def setting_waits(main):
    return f"Can’t reach {main}, so this setting can’t change now."


def ask_back_first(label):
    return f"Ask for {label} back first."


# The start waits for the keychain (§6.11): the notice `keys_missing` with `waiting`, and every switch, save, renewal,
# Add and move that is refused meanwhile.
KEYCHAIN_WAIT = "AccountDeck is waiting for the keychain. Unlock it, or choose Allow when macOS asks."

# ---- how the link is (§8.1) ----
CARRIER = {"relay": "Linked through your relay", "folder": "Linked through a folder: updates can take a few minutes"}
CONNECTION_LEVELS = {"copied": "critical", "off": "info", "removed": "warning", "keys_missing": "warning",
                     "relay_lost": "warning", "connecting": "info", "offline": "warning", "update_needed": "warning",
                     "slowed": "info", "ok": "good"}


def connection(state, *, role, carrier="relay", main=None, macs=(), heard=None, copied_from=None, waiting=False,
               carrier_failed=False):
    """link.connection.text. `main`: the Main Mac's name. On the Main Mac `macs` are its Linked Macs' names. `heard`: how
    long ago the Main Mac was heard, None for never. `waiting`: the keychain can't be read yet. `carrier_failed`: this
    Mac can't reach the carrier itself."""
    by = "the relay" if carrier == "relay" else "the shared folder"
    last = "" if heard is None else f" Last heard from {main if carrier_failed else 'it'} {ago(heard)}."
    if state == "copied":
        return f"This AccountDeck was copied from {copied_from or 'another Mac'}."
    if state == "off":
        return NOT_LINKED
    if state == "removed":
        return f"{main} removed this Mac from the link."
    if state == "keys_missing":
        return "AccountDeck is waiting for the keychain." if waiting else "This Mac’s link keys are missing."
    if state == "relay_lost":
        return "The relay doesn’t know this link any more." if carrier == "relay" else "The shared folder is gone."
    if role == "main":
        return {"connecting": f"Connecting to {by}…",
                "offline": f"Linked Macs can’t reach this Mac: {by} doesn’t answer."}.get(state) or (
                    CARRIER[carrier] if macs else NO_MAC)
    return {"connecting": f"Connecting to {main}…",
            "offline": f"Can’t reach {by if carrier_failed else main}.{last}",
            "update_needed": f"{main} runs another version of AccountDeck."}.get(state) or f"Connected to {main}"


def mac(name, *, this=False, state="ok", heard=None, older=True):
    """macs[].text. `heard`: how long ago, None for never. `older`: while the two can't talk, the update is for that Mac."""
    if this:
        return f"{name} · this Mac"
    if state == "update_needed" and older:
        return f"{name} · needs an update"
    if state == "ok" and heard is not None and heard < 60:
        return f"{name} · connected"
    return f"{name} · {'not heard from yet' if heard is None else f'last heard {ago(heard)}'}"


# ---- an account's link fields (§8.2) ----
SIGN_IN_AGAIN = "Sign in again"


def removed_had(mac, provider):
    """place_text on the Main Mac of an account that Mac had when it was removed and that nobody has (§6.9, the
    removed Mac's `info.had`). The Codex sentence is §0A A20 point 1's: ChatGPT can't end one sign-in."""
    head = f"Sign in again. {mac} was removed while it had this account"
    if provider == "codex":
        return (f"{head}. ChatGPT can’t end just that sign-in. Logging out of all devices in your ChatGPT account "
                "settings is the closest, and OpenAI doesn’t say whether that reaches Codex.")
    return f"{head}: end that Mac’s session in your Claude account settings."


def held_by(name, in_use):
    return f"{'In use on' if in_use else 'Held by'} {name}"


def moving(to, *, back=False):
    return f"{'Coming back' if back else 'Moving'} to {to}…"


def waiting_for(name):
    return f"Waiting to hear from {name}"


def copied(name):
    """The row of an account that came with a copied Mac and is off there. `name`: the Mac it came from, or None."""
    return f"Copied from {name or 'another Mac'}, so it’s off here"


def returns(main, minutes, *, remaining=None, reachable=True, kept=False, recalled=False):
    """returns_text of an account this Mac borrows. `remaining`: the seconds until it goes back while no session uses
    it, else None."""
    if recalled:
        return f"{main} asked for it back"
    if kept:
        return "Kept on this Mac until you give it back"
    if not reachable:
        return f"Goes back when {main} can be reached"
    return (f"Goes back {_minutes(minutes)} after the last session" if remaining is None
            else f"Goes back to {main} in {countdown_text(remaining)}")


def returns_there(holder, minutes, *, kept=False, recalled=False):
    """The same on the Main Mac, of an account `holder` has."""
    if recalled:
        return "Goes back when no session there uses it"
    return f"Kept on {holder}" if kept else f"Goes back {_minutes(minutes)} after the last session there"


def lend_block(key, provider, main, label=None, mac=None):
    """Why a Linked Mac can't have an account of the Main Mac's, the first that fits: "review", "update" (the two
    can't talk until `mac` runs a newer AccountDeck; the design review's M4), "unreachable", "unusable", "accept" (it
    waits to be accepted there, and this Mac didn't bring it; needs `label`), then cli_policy.lend_block's keys. None
    for "away": place_text says where the sign-in is."""
    if key is None or key == "away":
        return None
    app = APPS[provider]
    if key == "accept":
        return accept_first(label, main)
    if key == "update":
        return f"Update AccountDeck on {mac or main} first. Until then nothing can move here."
    return {"review": "Review this Mac’s accounts first.", "unreachable": unreachable(main),
            "unusable": f"{app} sign-ins from {main} didn’t work on this Mac.",
            "in_use": f"{main}’s terminals are using it." if provider == "claude_cli" else f"{app} on {main} is using it.",
            "held": f"{app} sessions on {main} may still use it.", "on_hold": "Claude has put this account on hold.",
            "signin": "It needs a new sign-in.", "ending": "Its sign-in ends within 12 hours."}[key]


# ---- accounts another Mac brought (§0A A18 point 1, A21) ----
ANOTHER_MAC = "Another Mac"


def accept_first(label, main):
    """Why no switch goes to an account another Mac brought, and why no other Linked Mac borrows it."""
    return f"Accept {label} on {main} first."


def added(mac, email):
    """The history line when another Mac brings an account: by the e-mail the provider showed, else none (A21)."""
    return f"{mac or ANOTHER_MAC} added {email}." if email else f"{mac or ANOTHER_MAC} added an account."


def accepted(email, mac):
    """The history line when the owner accepts it (§4.9): by the e-mail the provider showed, else "an account", never by
    its label, which another Mac may have chosen (A21 point 2)."""
    return f"Accepted {email or 'an account'}, which {mac or 'another Mac'} added."


# ---- requests from afar (§5.3, §8.1 `requests`, §4.9) ----
# What a Linked Mac asked of the Main Mac, as `link.requests` says it there while no answer has come.
ASKING = {"switch-plan": "Plan a switch to {label}", "switch": "Switch {app} to {label}", "cancel": "Stop what runs",
          "refresh": "Check {label}", "rename": "Rename {label}", "reorder": "Change the order of the accounts",
          "remove-plan": "Plan the removal of {label}", "remove": "Remove {label}",
          "cli-exclude": "Change whether auto-switch uses {label}", "cli-undo": "Switch the terminals back",
          "hide-stopped": "Hide the stopped sessions", "reset-plan": "Plan a limit reset for {label}",
          "use-reset": "Use a limit reset for {label}", "dismiss-alert": "Dismiss an alert",
          "snooze-alert": "Snooze an alert", "dismiss": "Dismiss a message", "dismiss-report": "Dismiss the report",
          "recover": "Finish the interrupted switch", "verify": "Check the sign-in of {label}",
          "stop-consumer": "Stop a Codex session", "quit-claude": "Quit Claude", "settings": "Change settings",
          "history": "Show the history of {label}", "link-borrow": "Use {label} here"}
# The Main Mac's history line once a request from afar has changed something (§4.9): the Mac that asked comes first.
DID = {"switch": "{mac} switched {app} to {label}.", "cancel": "{mac} stopped what was running.",
       "rename": "{mac} renamed {label} to {new}.", "reorder": "{mac} changed the order of the accounts.",
       "remove": "{mac} removed {label}.", "cli-undo": "{mac} asked to switch the terminals back.",
       "hide-stopped": "{mac} hid the stopped sessions.", "use-reset": "{mac} used a limit reset for {label}.",
       "dismiss-alert": "{mac} dismissed an alert.", "snooze-alert": "{mac} snoozed an alert.",
       "dismiss": "{mac} dismissed a message.", "dismiss-report": "{mac} dismissed the report.",
       "recover": "{mac} finished the interrupted switch.", "stop-consumer": "{mac} stopped a Codex session.",
       "quit-claude": "{mac} quit Claude.", "settings": "{mac} changed settings.", "link-borrow": "{mac} borrowed {label}."}


def asking(action, *, label=None, provider=None, everything=False):
    """`link.requests[].text`: "Switch terminals to Work". `everything`: a refresh of every account."""
    if action == "refresh" and everything:
        return "Check every account"
    if action == "switch" and provider == "claude_cli":
        return f"Switch terminals to {label or 'another account'}"
    if action == "link-borrow" and label is None:
        return f"Use a {alerts.APP_NAMES.get(provider, 'Claude Code')} account here"
    return ASKING.get(action, "Do something").format(label=label or "an account",
                                                    app=alerts.APP_NAMES.get(provider, "the app"))


def did(action, mac, *, label=None, provider=None, new=None, excluded=None):
    """The history line of a request from afar that changed something: "MacBook Pro switched Claude Code to Work."."""
    if action == "cli-exclude":
        return (f"{mac} left {label or 'an account'} out of auto-switch." if excluded else
                f"{mac} let auto-switch use {label or 'an account'} again.")
    return DID.get(action, "{mac} changed something.").format(mac=mac, label=label or "an account", new=new or "a new name",
                                                              app=alerts.APP_NAMES.get(provider, "an app"))


def not_finished(mac, text, error):
    """The history line of a request from afar that failed after it may have changed something (§5.3)."""
    return f"{mac}’s request “{text}” didn’t finish: {error}"


def apart(accounts):
    """The labels of `accounts`, [(label, app)], as one list of them says them: a label that is there twice says its app
    too, "work (Claude Code)" (§0A A41 point 6). A claim's notice, its Needs-you item and its alert take such a list."""
    labels = [label for label, _app in accounts]
    return [f"{label} ({APPS[app]})" if labels.count(label) > 1 else label for label, app in accounts]


def ended(why, main):
    """The line in this Mac's own history when its link has ended (§6.8, §6.9): `why` as link_meta.left says it."""
    if why == "removed":
        return f"{'The Main Mac' if main == THE_MAIN else main} removed this Mac from the link. What it held stays here."
    return f"Unlinked this Mac from {main}."


def calls_itself(old, new):
    """The Main Mac's history line when a Linked Mac renamed itself (§0A A18 point 6): `new` as the Main Mac shows it."""
    return f"{old} now calls itself {new}."


def asked_for_more(mac):
    """The line after one Mac's AFAR_LINES lines of an hour: the rest of that hour isn't listed (§0A A34 point 2)."""
    return f"{mac} asked for more. The rest isn’t listed."


def idle_off(mac):
    """The second history line of a `switch` with `remember_idle` from afar (§4.9, §5.3)."""
    return f"{mac} turned off “Ask before switching when Claude is idle”."


def wait_for_answers(main):
    """A Linked Mac that has LIST_MAX requests open."""
    return f"Wait until {main} has answered what you asked."


TOO_LARGE = "The answer was too large to send. Try again with less."


def failed_there(main):
    return f"Something went wrong on {main}. Try again."


# ---- the merge plan (§7.4) ----

LINKED = "Linked."                  # the history line when the merge plan is done (K5)


def merge_row(outcome, label, provider, main, *, waits=None, accept=False, works=True):
    """link.merge.rows[].text: what linking does with one of this Mac's own sign-ins. `waits`: "session" while one here
    uses it, "mac" until the Mac that has the account was heard, else None. `accept`: one that goes to the Main Mac
    waits there for the owner (DESIGN.md `addedWaits`). `works`: this Mac's own sign-in of it works (merge._works); a
    `retired` one that doesn't keeps nothing here, whatever it waits for (the lead, after P8-12)."""
    if outcome == "signin":
        return f"No Mac has a working sign-in for {label}. Sign in again."
    if outcome == "coming":
        then = " when that session ends" if waits == "session" else ""
        text = f"Only this Mac has a working sign-in for {label}. It goes to {main}{then}."
        return f"{text} {main} uses it once you accept it there." if accept else text
    if outcome == "retired" and not works:
        return f"{main} already has {label}. The sign-in here no longer works, so nothing is kept."
    if waits == "session":
        return f"{APPS[provider]} is running here with {label}. Its sign-in is put away for now when that session ends."
    if waits == "mac":
        return f"{label}’s sign-in here is put away for now once the Mac that has it was heard from."
    return f"{main} already has {label}. The sign-in here is put away for now."


def deck_age(seconds):
    return f"Updated {ago(seconds)}"


# ---- the notices (§8.1) ----

def notice(kind, *, role, me, now, provider=None, account=None, tz=None, **args):
    """One entry of link.notice: its level, its text and the buttons it names follow from its kind, its `args` (§8.1's
    table; contract.LINK_NOTICES checks both) and this Mac, named `me`. `account`: its id in the state, or None."""
    level, actions, linked = "info", [], role == "linked"
    main, label = args.get("main"), args.get("label")
    said = {"account": account, "provider": provider or LINK_PROVIDERS[0]}
    if kind == "keys_missing":
        level, actions = "bad" if args["waiting"] else "warn", ["open_macs"]
        text = (KEYCHAIN_WAIT if args["waiting"] else
                f"{args['mac']}’s link keys are missing. Set up linking again. The accounts on {args['mac']} keep working.")
    elif kind == "copied":
        level, actions = "bad", ["use_here", "join"]       # side by side, neither of them blue (§0A A15 point 4)
        text = " ".join([connection("copied", role=role, copied_from=args["mac"]), "Its sign-ins work on one Mac at a time.",
                         *(f"{APPS[app]} is still signed in with a copied sign-in." for app in args["signed_in"])])
    elif kind == "relay_lost":
        gone, stays = args["deleted"], "Every account stays where it is"
        # A Linked Mac's says to unlink it in Settings › Macs either way, so it opens that (§0A A45 point 3).
        level, actions = "warn", ["open_macs"] if linked else ["stop" if gone else "relay_again"]
        text = ("This link was deleted at the relay. "
                + (f"Set linking up again on {main}, then unlink this Mac and link it again. " if linked
                   else "Stop linking, then set it up again. ") + f"{stays}." if gone else
                "The relay doesn’t know this link any more. "
                + (f"{stays}. If you removed this Mac on {main}, unlink it in Settings › Macs. If not, set the relay up "
                   f"again on {main}." if linked else f"{stays} until the relay is set up again."))
    elif kind == "claimed":             # made in a goodbye (`left`): no Mac to remove, only putting it away (§0A A36)
        level, actions = "warn", ["dismiss"] if args.get("left") is True else ["open_macs", "dismiss"]
        text = _told("claimed", now, main=me, **args)
    elif kind == "unusable":
        level, actions = "warn", ["lend_again"]
        text = _told("unusable", now, giver=args["from"], mac=args["to"], label=label, **said)
    elif kind == "keeping":
        level, text = "warn", _told("swap_blocked", now, **said, **args)
    elif kind == "deliver":
        level = "wait"
        text = (f"{label}’s new sign-in is waiting for {main}. It stays sealed on {me} and goes to {main} when it’s back. "
                "Don’t sign in again.")
    elif kind == "recall":
        actions, text = ["give_back"], f"{main} asked for {label} back. It goes back when no session here uses it."
    elif kind == "by_hand":
        text = _told("by_hand", now, me=me, **said, **args)
    elif kind == "swap":
        actions, text = ["dismiss"], _told("swapped", now, **said, **args)
    elif kind == "restored":           # `labels`: put away; `signin`: asking for a new sign-in; one may be empty (§0A A31)
        actions, text = ["dismiss"], _told("restored", now, **args)
    elif kind == "removed":
        actions, text = ["dismiss"], f"{main} removed this Mac from the link. It works on its own again. What it held stays here."
    elif kind == "budget":
        text = (f"Updates {f'from {main}' if linked else 'to your other Macs'} are slower until "
                f"{clock_text(args['until'], now, tz)}. The relay is near its daily limit. Actions still go through.")
    else:
        raise KeyError(kind)
    return {"kind": kind, "level": level, "text": text, "provider": provider, "account": account, "args": args,
            "actions": actions}


def _told(window, now, **args):
    """The words of the alert that tells the same: its title and its message."""
    alert = alerts.link_alert(window, now, **args)
    return f"{alert['title']}. {alert['message']}"


# ---- the banners (§8.3): (title, message) ----

def offline(main, me, heard):
    """link_offline. `heard`: how long ago the Main Mac was heard, None for never."""
    last = "" if heard is None else f"You’re looking at what it sent {ago(heard)}. "
    return unreachable(main).removesuffix("."), (f"{last}Check that it’s on and AccountDeck runs there. Its buttons are off "
                                                 f"until it’s back. {me} keeps working.")


def update_gap(mac, old, other, new):
    """link_update: `mac` runs the older version."""
    return f"Update AccountDeck on {mac}", f"{mac} runs {old} and {other} runs {new}. They can’t talk until {mac} is updated."


def unconfirmed(label, mac):
    """link_unknown."""
    return f"{label}’s move to {mac} isn’t confirmed", f"Neither Mac uses {label} until it is."
