# AccountDeck guide

How AccountDeck behaves once it is installed: what the menu bar item and the dashboard do, how switching
works for Claude Code in terminals, Claude Desktop, Codex and Antigravity, how auto-switch works for the
terminals, what the alerts mean, how several Macs share one deck and how AccountDeck looks after itself. For
installing, the first run and updating, see the [README](../README.md); for problems, [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

AccountDeck manages four apps: **Claude Code** in terminals (the `Claude Code-credentials` Keychain
login), **Claude Desktop**, **Codex** (`~/.codex/auth.json`) and **Antigravity**'s command-line tool
`agy` (its `gemini` Keychain item). A small Python service serves the dashboard on 127.0.0.1 and keeps
every saved sign-in in an encrypted vault whose key lives in your login keychain.

## Contents

- [The app and the menu bar](#the-app-and-the-menu-bar)
- [Claude Code in terminals](#claude-code-in-terminals)
  - [Adding and switching accounts](#adding-and-switching-accounts)
  - [Plans and limits](#plans-and-limits)
  - [Auto-switch](#auto-switch)
  - [Limit errors](#limit-errors)
  - [Logins that end](#logins-that-end)
  - [Things AccountDeck never does](#things-accountdeck-never-does)
- [Claude Desktop and Codex](#claude-desktop-and-codex)
  - [Claude Desktop](#claude-desktop)
  - [Codex](#codex)
  - [Interrupted switches and Recover](#interrupted-switches-and-recover)
- [Antigravity](#antigravity)
  - [What AccountDeck manages](#what-accountdeck-manages)
  - [Antigravity usage](#antigravity-usage)
  - [Saving, adding and switching](#saving-adding-and-switching)
  - [No automatic switching](#no-automatic-switching)
  - [Google's terms](#googles-terms)
- [Usage and alerts](#usage-and-alerts)
- [Limit resets](#limit-resets)
  - [What you see](#what-you-see)
  - [Using one](#using-one)
  - [What AccountDeck never does with them](#what-accountdeck-never-does-with-them)
- [Linked Macs](#linked-macs)
  - [Linking a Mac](#linking-a-mac)
  - [Working from a Linked Mac](#working-from-a-linked-mac)
  - [An account added on a Linked Mac](#an-account-added-on-a-linked-mac)
  - [Notifications and quiet hours](#notifications-and-quiet-hours)
  - [Removing a Mac, unlinking, stopping](#removing-a-mac-unlinking-stopping)
  - [If a Mac is lost](#if-a-mac-is-lost)
  - [A Mac set up from another one](#a-mac-set-up-from-another-one)
  - [What the relay costs](#what-the-relay-costs)
  - [Known limits](#known-limits)
- [Reliability](#reliability)
- [Updates](#updates)
- [Command line](#command-line)
- [Accounts from the PC (optional)](#accounts-from-the-pc-optional)

## The app and the menu bar

Open **AccountDeck 2** from your Applications folder or with Spotlight. It has no Dock icon: the menu bar item
is the app. Opening it again while it runs reaches the running copy and shows its dashboard.

The dashboard is one page. On the left is the overview of your Claude Code accounts. The blue card, **Claude usage
left**, adds up the room across the accounts auto-switch may use, with a bar each for the 5-hour, the weekly and the
Fable 5.1 weekly limit, and says how long that room lasts at your pace. Under it stand **Sign-ins due** (the logins
that have ended or end within the week, each with **Sign In Again…**), **In use by your terminals**, **Auto-switch**,
**Next reset** and **Fable 5.1 weekly room**. **Auto-switch** names the account that takes over next ("Takes over
when Alpha reaches 5% left"), the ones that follow it under **Then**, and under **Waiting** the accounts it passes
over, each with the reason.

On the right, each app you have an account for has a table of its accounts; ⌘1 to ⌘4 go to Claude Code, Codex,
Claude Desktop and Antigravity. A row shows the account's limits as bars, each with what is left and when it resets:
5-hour (where the account has one), weekly and, for Claude Code, Fable 5.1 weekly, also while Claude reports none
for it. Claude Desktop's table shows the Fable limit once Claude reports it for one of its accounts. The notch on a
Claude Code or Codex bar marks where auto-switch moves on. Each row has **Switch** (or **Sign In Again…**) and a ⋯ menu:
**Show Details**, **Switch**, **Leave Out of Auto-Switch**, **Use a Limit Reset…**, **Sign In Again…**,
**Rename…**, **Copy Email Address** and **Remove…**. Click an account's name for its details. Above a table,
**Sort by** orders its rows, **Add Account…** adds an account of that app and ⌘F filters a table of more than 12.
An app you have no account of yet has its button under the tables ("Add an account of another app"), and ⌘N asks
which app. What needs you stands above the tables, each item with its button, and the line under the window's
title counts it ("2 things need you"). At the top right are **Refresh Now** (⌘R), **Settings** (⌘,) and **More**:
**Activity**, **Explain Last Switch**, **Diagnostics**, **Import from PC…**, **Keyboard Shortcuts** and **Quit
AccountDeck 2…**. **Update to X…** stands beside them while a newer release is offered.

![The dashboard in light mode (demo mode, synthetic accounts)](images/dashboard-light.png)

In **Settings → General → Menu bar ring**, choose **Codex** to see how much is left on the tightest limit of
this Mac's current Codex workspace. Hover over the ring to see the account, limit and time to refill. **Claude
Code** shows the smaller of the 5-hour and weekly percentages left across its pool. **Auto** (the default)
shows Claude Code if you have Claude Code accounts, otherwise Codex. The ring dims for readings over an hour
old. A dot means something needs you. When every Claude Code account is out, the Claude Code ring turns red
and shows “Out until 2:20 PM” beside it.

Its menu starts with this Mac's name and what needs you, with a button for what can be done
from there, such as **Sign In Again to Epsilon…**. Then comes a line for each app: the account it uses and that
account's tightest limit, as `Claude Code: Alpha · 30% left (weekly)`. Its submenu (**Switch Terminals To**,
**Switch Codex To**, **Switch Claude Desktop To**, **Switch Antigravity To**) checks the account in use and
switches to another; a line that can't be chosen says why. Then the room across the accounts auto-switch may use,
**Open AccountDeck** (⌘O, in the app's own window; hold ⌥ for **Open AccountDeck in Browser**), **Refresh Now**
(⌘R), **Settings…** (⌘,), **Update to X…** while a newer release is offered or else **Check for Updates…** (only
in an installed copy, which is the one that checks) and **Quit AccountDeck 2** (⌘Q). A switch from the menu
shows what will happen and asks first, as the dashboard does. With [linked Macs](#linked-macs), the menu has
such a part for each Mac.

Closing the dashboard window or the browser leaves the service running. **Open at login** and **Show in the menu
bar** are in **Settings → General**. Open at login is a per-user LaunchAgent, `local.accountdeck2`; macOS lists
it in System Settings › General › Login Items, where it can also be switched off.

## Claude Code in terminals

### Adding and switching accounts

AccountDeck saves your current terminal login by itself and mirrors later token rotations into the vault.
**Add Account…** above the Claude Code table (or ⌘N, then **Claude Code**), then **Open Sign-In Page**, opens a separate
Terminal window for the sign-in; the login is saved only after that window closes (use a private browser window if
the sign-in picks the wrong account). Switches and auto-switch go on while that window is open: its sign-in has its
own folder and Keychain item. **Sign In Again…** repairs an expired saved login the same way. For the account your
terminals are using, the new login reaches them within seconds, under a switch's transaction and
rollback, unless Claude Code holds a newer one; it waits while an interrupted terminal switch is settled.

A switch changes the default Claude Code login under Claude Code's own locks. Every open terminal and the
VS Code extension follow on their next message; nothing is closed. MCP logins, plugins, projects,
settings and history stay shared. Claude Desktop's Code tabs keep their Desktop login. A switch renews
its target's login first, so a login that no longer works fails the switch and asks for sign-in instead
of failing in your terminals. If Claude's sign-in service doesn't answer, AccountDeck stops renewing for
a while and switches only to logins that are still valid without renewing them. A renewal that could not
connect at all used nothing up: it never asks for sign-in, it only pauses renewals.

### Plans and limits

Accounts with and without a 5-hour limit sit side by side. Since 2026-10-30 verified **Ultra** accounts
(the former Max 20x) have only weekly limits: the general one and Fable's. Max, Pro and Ultra accounts
still on Anthropic's temporary limit also have a 5-hour limit. Plans read Ultra, Max or Pro from the
login's tier. Limits come from Claude's own list of meters, so a new meter holds and moves the terminals
without a release, unless it belongs to another app or to a model that is neither Fable nor pinned; codenames
Claude doesn't list are never shown or counted.

![The dashboard with Max and Ultra accounts side by side (demo mode, synthetic accounts)](images/dashboard-mixed.png)

### Auto-switch

**Auto-switch** is on at **95 % used**, watching the 5-hour (where the account has one), the weekly and the
Fable weekly limits, and the weekly limit of a model you pinned (a name also matches its versions: "Fable" is
"Fable 5.1" too). Fable's limit always counts, whatever is pinned: an account that is out of Fable is left, and
is no target. Order: **Soonest Reset First**, **Most
Room Left First** or **My Own Order**; the same accounts always give the same pick. A target needs a reading under 15
minutes old, 10 points of room below the threshold in every watched window, no limit locked by Claude and,
once known, a login lasting 12 more hours. Accounts whose reads are paused or failing, or whose automatic
switch failed for a reason about that account (retried after 10 minutes, doubling to an hour), wait. A
failure about this Mac (Keychain, disk, Claude Code's locks) keeps every account eligible, pauses
auto-switch for a minute, doubling to 15 minutes, and alerts at once; an ongoing failure alerts at most
hourly. While none qualifies, an account whose last read failed is read again (at most every 3 minutes)
rather than waiting for its next scheduled read.

A passed reset counts as refilled until the next reading. A limit filling fast switches early when its
burn rate would pass the threshold before the next check; the burn rate counts only readings since the
terminals came to that account and since the Mac last woke. When no account qualifies, every account is
used up to 99 %: the active one stays until 99 %, then terminals move to an account with at least 2
points left. An account that is out of a limit, needs sign-in or has under an hour of login left never
waits: terminals move to the account with the most room by its last reading (up to a day old and with at
least 3 % left), even one whose login ends within 12 hours if it has over 2 hours left. When the account in use
works for no model at all (its weekly or 5-hour limit is spent, it is on hold or its login is gone) and every
other account is out of a model's own limit only, the terminals move to the one whose week has the most
room: other models still work there. An account that is only out of Fable is never left for another one
that is out of Fable too; when that is all that is low, the alert says "Every Claude Code account is out of
its Fable weekly limit" and "Other models still work." A 5-hour refill within
10 minutes and an expired idle terminal token hold only a threshold switch; a Claude outage holds nothing.

Another action in progress holds auto-switch until it finishes, except a Claude Desktop, Codex or
Antigravity switch still waiting for sessions to close: a switch your terminals need (threshold, limit
reached or sign-in; never an early switch) cancels it before anything changed and tells you to start it
again. Alerts say why no account can take over, and the dashboard says why auto-switch is paused. The
early switch, on by default (**Use weekly allowance before it resets** in Settings → Auto-Switch), spends weekly allowance expiring
within 24 hours: only on an account whose week ends more than an hour before that of the account in use,
and never within 2 hours of another automatic switch or of your own choice. **Leave Out of Auto-Switch** in
an account's **More** (⋯) menu excludes it (**Let Auto-Switch Use It** takes it back); after an automatic
switch **Undo** is available for 10 minutes.

Your own choice stands. After **Undo**, or any switch you make in AccountDeck, auto-switch leaves the
terminals on that account for 2 hours even when it is past your threshold, until a reading or the burn
rate says 99 %. A limit reached, a lock or a login that ends still moves them at once.

With **Use a limit reset when every terminal account is out** on (off by default), AccountDeck uses one
limit reset by itself once every account has 3 % or less left, instead of using each up to 99 %, and
auto-switch waits up to 2 minutes for the reading that shows the room.
[Using one automatically](#using-one-automatically) has the rules.

### Limit errors

AccountDeck also watches Claude Code's transcripts (read-only, every 3 s, only the lines added since).
When a terminal session writes that it hit its 5-hour, weekly, Fable or pinned-model limit, AccountDeck reads
that account once more and, unless the reading shows room in that limit, moves the terminals within
seconds, also while its own usage reads fail. An error up to 90 s after an account change belongs to the
account just left, and an account left at a limit is not switched back to until a reading shows room or
its reset passes. After 3 such switches in an hour it stops and sends one alert. Spend limits, shared
budgets, Fast mode and plain 429s never count. Sessions a limit stopped are listed; they need a
"continue" from you, as AccountDeck never messages a session. AccountDeck also uses the usage answer
Claude Code saves in `~/.claude.json` as a free reading. The account in use is read again at most 3
minutes after a failed read, and one alert says when it has been unreadable for 15 minutes.

### Logins that end

AccountDeck tracks when each terminal login ends (Claude Code logins end about 30 days after you sign
in): it alerts 3 days before, on the last day and when the login has ended (not for accounts left out or
on hold; never during quiet hours, it waits for them to end), and a week ahead when three or more logins
end within 72 hours with at most two other accounts left. **Sign-ins due** lists the logins that have ended or
end within the week. It never switches to a login ending within 12 hours (except one with over 2 hours left when the
terminals' account is out or needs sign-in and nothing else can take over), and moves terminals off a login
in its last hour. If Claude refuses the terminals' own login twice in a row, at least 3 minutes apart,
AccountDeck gives them a sign-in saved since, if any; otherwise it asks you to sign in again and moves them
off. A login they renewed past never goes back. An account Claude has put on hold is not switched to, and
you aren't asked to sign in for it; it shows **On hold** with Claude's message and isn't counted in the
totals.

When Claude Code has lost its login while `~/.claude.json` still names the account, AccountDeck renews
that account's saved login once before it asks for a new sign-in. When the renewal works, the login goes
into Claude Code and the alert "Terminal login updated" says so; only when Claude refuses it does the
account ask you to sign in again. The cost: a Claude Code session still running on the older login is
refused at its next renewal.

### Things AccountDeck never does

Never use `/login` or `/logout` in Claude Code to change accounts; use AccountDeck (the exceptions:
when AccountDeck asks for it about an interrupted switch, because the login can't be confirmed
or belongs to another account, and on a Mac set up from another one, as [Known limits](#known-limits)
says). A custom `CLAUDE_CONFIG_DIR` or `CLAUDE_SECURESTORAGE_CONFIG_DIR` makes terminal management
read-only. AccountDeck never renews a token an app is using; inactive tokens are
renewed with an encrypted recovery stash written first, and an uncertain renewal (one that may have
reached Claude) asks for sign-in again instead of replaying a refresh token. While an interrupted
terminal switch is not settled, the accounts it concerns are not renewed (all others are), and an older
login never replaces a newer saved one, except from a sign-in. When Claude refuses a renewal, the log
records Claude's reason (for example "Refresh token expired"), never the token.

## Claude Desktop and Codex

### Claude Desktop

The **Claude Desktop accounts** table (⌘3) has the accounts saved for Claude Desktop, with their usage. An
account Claude is signed in to that isn't saved shows **Not saved** and **Save**, which saves it. **Add
Account…** above the table, then **Continue**, saves the current account first if it isn't saved, then
reopens Claude on its sign-in screen: sign in there with the other account, then choose **Save Account**
(**Stop…** puts the previous sign-in back). A saved account whose sign-in is incomplete, or that Claude no longer
accepts, offers **Sign In Again…**, which goes through the same steps. Rename and remove an account from its ⋯
menu. In the menu bar menu, **Switch Claude Desktop To** switches between the same accounts.

Saving, adding and switching all close Claude, so each first shows what will happen. **Switch When Claude
Is Idle** (**Save When Claude Is Idle** and **Continue When Claude Is Idle** for saving and adding) waits for
Code sessions to finish; **Switch Now…** names any work it will interrupt and asks once more.
AccountDeck quits Claude (SIGTERM,
Claude's own quit), saves the outgoing sign-in, restores the target's, reopens Claude and checks the
result. New or unidentifiable processes stop the switch before any file changes; until the files are
replaced, a failure reopens Claude with the account it had. Cowork and Chat activity cannot be detected:
save that work yourself.

### Codex

The **Codex accounts** table (⌘2) has your ChatGPT sign-ins for Codex. Choose **Save** on the account
Codex uses now to keep it. Click an account name for the limits, credits and token activity OpenAI
reported. A workspace allowance shows how many credits or dollars you have used and the cap, if any.
If a workspace restriction applies, a quota reset alone may not restore access. The account details
show the reason OpenAI gave. Two workspaces can have the same email. AccountDeck gives new ones
distinct names, and you can rename either from its **…** menu or search by workspace name.

**Add Account…** starts a private Codex sign-in while your sessions keep their account. Choose
**Open Sign-In Page**, or **Use Device Code** to sign in on another device. Enter the code only on
OpenAI's page. If the browser chooses the wrong account, use a private window. AccountDeck saves the
workspace as soon as Codex reports success, even if you closed the sheet. Choose **Check Now** if the
page says you are done but AccountDeck still waits, or **Save Sign-In** with an older Codex.
The sign-in page expires after 15 minutes. Completing a sign-in saves it even if you then cancel.

**Switch** checks the workspace you chose and changes only `auth.json`. If a terminal, editor or desktop
app still uses that login, **Switch When Closed** lists the sessions and waits up to 30 minutes.
You can cancel the wait. A new session needs another review. The next time Codex starts, it picks up
the new workspace. **Undo** offers to switch back. If you chose a switch yourself while OpenAI was
unreachable, the result tells you when only the local sign-in could be checked.

If you sign in again to the workspace already in use on a Mac that isn't linked, **Use New Sign-In**
can apply it without first switching away. You confirm it, Codex must be closed and OpenAI must
recognize the sign-in. The offer goes away when the login changes or AccountDeck restarts.

Codex must keep its login in a file
(`cli_auth_credentials_store = "file"`, Codex's default); Keychain-backed setups are reported as
unsupported. A Codex session on its own separate login (its own `CODEX_HOME` with its own `auth.json`)
doesn't hold a switch; anything AccountDeck can't tell apart does. A saved Codex login is renewed only
while Codex is not using it and no interrupted switch could put it back. An encrypted record exists before
the refresh token can be spent and holds the renewed login before the saved copy changes, so a crash
recovers it. AccountDeck never asks twice with one refresh token: a renewal without a clear answer marks
the account **Sign In Again**; offline it is simply retried. A saved Codex account that isn't in use and whose
usage read is refused, although its token says more than an hour is left, is renewed at once: a renewal that
works needs no new sign-in, and a refused one asks for it.

### Codex auto-switch

**Next for Codex** recommends the saved account with the most room. See the other choices in order
and the reason for each one that has to wait. To have AccountDeck make the switch, turn on the switch
on that card or open **Settings → Auto-Switch → Codex**. It starts off. Choose a switch point
(95 % used by default), pick most room or soonest weekly reset first, or choose **My Own Order** and
drag accounts or use the arrows. Leave out any accounts you want to switch only by hand.
These settings apply on this Mac and are independent of Claude Code.

AccountDeck waits for every session and the Codex daemon to exit on their own. When an account-wide
limit reaches the switch point, the next workspace needs a margin of 10 percentage points
(at least 15 % left at the default switch point), a login good for more than a day and a reading
from the last 15 minutes. AccountDeck
checks it again with OpenAI before switching. Model limits alone never trigger a switch. A refill due
within five minutes, a service incident or an uncertain reading can delay it. A manual switch or Undo
keeps your choice for two hours. With Linked Macs, only the Main Mac can use this option, with
accounts available on that Mac. Auto-switch never spends a Codex limit reset.

### Interrupted switches and Recover

Every switch writes an encrypted transaction first. **Recover** puts an interrupted switch back without
overwriting anything an app changed afterwards; for terminals it puts back the account's newest saved
login, never one already renewed. AccountDeck settles an interrupted terminal switch by itself (at start,
as a job ends, then every 30 s up to 15 minutes): it is put back, or, if Claude Code changed its login
since, closed with that login kept for good. An interrupted update of the terminals' own login keeps what
it gave them. Only an unconfirmed login or an unreadable record waits for you, and the dashboard says what
to do; Recover sets an unreadable record aside, kept encrypted. Claude Desktop and Codex keep the manual
Recover. Only an unsettled terminal switch, or a record that can't be read, holds terminal switches and
auto-switch. **Explain Last Switch** shows the secret-free manifest.

Never use an app's own **Log out** to change accounts: it can invalidate a saved sign-in.

## Antigravity

![Antigravity's accounts in the dashboard (demo mode, synthetic accounts)](images/antigravity.png)

### What AccountDeck manages

For Antigravity, AccountDeck manages Google's command-line tool `agy`: the one sign-in `agy` keeps in your
login keychain (the generic password `gemini`, account `antigravity`), for personal Google accounts. It
looks for `agy` at `~/.local/bin/agy`, `/opt/homebrew/bin/agy` and `/usr/local/bin/agy`, then on your
`PATH`. Antigravity has a card in the dashboard once `agy` is signed in or an account is saved.

Not covered: the Antigravity desktop app and the Antigravity IDE. AccountDeck does not see whether they
run, and Google describes one sign-in shared by Antigravity's programs on a Mac, so a switch here may
change their account too: quit them before you switch. Also not covered: work and Google Cloud sign-ins
("Antigravity is signed in with a work or Google Cloud sign-in. AccountDeck handles personal Google
sign-ins only."), and the sign-in T3 Code keeps for its own Antigravity agent. When T3 Code's own
Antigravity folder exists on the Mac, a switch says: "T3 Code keeps its own Antigravity sign-in. This doesn't
change it." To use another account there, add another Antigravity instance in T3 Code's settings. AccountDeck
only checks that the folder exists; it reads nothing in it.

### Antigravity usage

AccountDeck reads Antigravity's usage with Antigravity's own usage command
(`agy -p "/usage" --output-format json`), for the account `agy` is signed in to, and only when you ask:
**Refresh Usage** above Antigravity's table (once a minute at most; until then it says "Again in …"), and opening the
menu bar menu or the dashboard while that account's last reading and last try are over 15 minutes old.
**Read Antigravity usage when I open AccountDeck** in **Settings → Advanced** turns the second off. It never
reads in the background or on a timer, the menu bar's **Refresh Now** does not read it, and paused usage
checks pause it too. Each run has `agy`'s self-update turned off and starts in a folder of AccountDeck's
own. After 60 seconds it is asked to end, and 5 seconds later it is stopped. `agy` writes its log for
that run to `logs/agy-usage.log` in AccountDeck's data folder, readable only by you. An answer counts
only when `agy` says no turn ran and was signed in to the same account before and after the run.

Each account shows what is left of each model group (Gemini, and Claude and GPT) with when it resets, and
how old the reading is ("Usage read 3 h ago"). A saved account that is not signed in can't be read: it shows
its last reading with its age, and a limit whose reset has passed since then reads "100% left" with "Reset since
this reading" (one that is not available stays so). A failed read keeps the last reading and says why.
Antigravity's limits raise no alerts, have no forecast and are not counted in the totals or the menu bar
ring.

### Saving, adding and switching

**Save**, beside an account `agy` is signed in to that isn't saved, keeps a copy of the sign-in `agy` holds in
AccountDeck's encrypted vault; `agy` itself is not changed. While a saved account stays signed in, its
copy follows a new sign-in or a new plan, not `agy`'s hourly renewals. **Rename…** and **Remove…** are in
an account's ⋯ menu. Remove forgets the saved copy: your Google account is not affected, and
`agy` stays signed in as it is.

**Add Account…** above the Antigravity table, then **Open Sign-In Page**, saves the current sign-in first, then
takes `agy`'s sign-in out of the
keychain (on this Mac only; nothing is revoked at Google) and opens `agy` in a Terminal window, where it
shows its sign-in screen: sign in with Google in the browser (use a private window if the browser picks the
wrong account). When the new sign-in appears, AccountDeck saves it, and that account stays signed in.

**Stop…** while you sign in, closing `agy`'s sign-in window, or 15 minutes without a sign-in ends the wait
for a sign-in. Closing the window ends that wait at once. If there was an earlier sign-in, the Add waits
until no `agy` runs and the keychain answers before putting it back. The dashboard shows the Add as ending,
with a message saying what it waits for; other Antigravity actions wait too. A Google sign-in that finishes
meanwhile is saved and kept, even after Stop. Writing `agy`'s sign-in while its window is open could
overwrite a sign-in that had just finished. With no earlier sign-in to put back, the Add ends without
waiting for `agy` to close. If AccountDeck restarts during an Add, the Add goes on.

Add needs every `agy` closed, because a running session would be signed out. Add is also refused while
AccountDeck reads Antigravity's usage ("Antigravity's usage is being checked. Try again in a moment.").
A work or school sign-in, or one whose form AccountDeck cannot read, is left alone and the Add ends
with an explanation ([what to do](TROUBLESHOOTING.md#antigravity)). An account whose sign-in Google no
longer accepts, or whose saved copy is missing, shows **Signed out** and **Sign In Again…**, which
is the same Add for that account; signing in there as someone else saves that sign-in too and leaves
the account as it was.

**Switch** shows what will happen first. It saves the current sign-in (an account not saved yet becomes a
saved one), writes an encrypted record of the switch, puts the other account's saved sign-in where `agy`
keeps it, reads it back and checks the account. `agy` picks it up the next time it starts; AccountDeck
renews nothing. A switch waits until no `agy` runs and never ends one: a running `agy` reads its sign-in
again when it renews it, about once an hour, and would move to the other account in the middle of its
work. With `agy` running, choose **Switch When Antigravity Closes**, in the dashboard or the menu bar; a
switch goes at once only while none runs. If another `agy` starts while the switch waits, it stops with
nothing changed and shows itself again for you to confirm. A waiting switch gives up after 30 minutes, when
its confirmation expires, with nothing changed.

A switch that fails puts the earlier sign-in back. When it can't, or `agy` started in the meantime, **Needs
you** shows "A switch didn't finish" with **Recover…**, which asks which sign-in `agy`
keeps: the one from before the switch, the one it was moving to, or what is there now. The first two need
every `agy` closed. Before putting a sign-in back, Recover reads what `agy` holds: the same account is
left alone, another account is saved first, and an unreadable sign-in stops it with nothing changed.
Switch, Add and Recover look once more right before they write: if an `agy` started or `agy`'s sign-in
changed in that moment, they stop with nothing changed.
Until you choose, Save, Add, Switch and **Refresh Usage** stay off for Antigravity.

Change Antigravity accounts here, not with `/logout` in `agy`: it deletes the sign-in `agy` keeps. The
exception is an Add whose message asks you to sign out of an unsupported sign-in before switching back.

### No automatic switching

AccountDeck never switches Antigravity accounts by itself, and it is not meant to. Auto-switch, the
limit-error watch and the forecast never see Antigravity, and a switch happens only when you click and
confirm it. Google's FAQ for Antigravity says that automating account rotation is not supported under
consumer plans and can result in the suspension or termination of an account
([Google's terms](#googles-terms)).

### Google's terms

Before your first Save, Add or Switch for Antigravity, the dashboard shows this note once, with **Cancel**
and **Continue**:

> **Antigravity accounts and Google's terms**
>
> Google's terms for Antigravity say that using third-party tools to access it is not allowed, and that
> automating account rotation is not supported.
>
> AccountDeck never contacts Google with your sign-in and never switches Antigravity accounts by itself: it
> stores the sign-in Antigravity keeps on this Mac and puts it back when you click Switch.
>
> Google could still object to the use of several accounts and suspend an account's access to Antigravity.
> Continue only if you accept that.

What AccountDeck does: it keeps an encrypted copy of the sign-in `agy` keeps in your login keychain, puts
a saved copy back in that place when you click Switch, and runs `agy`'s own usage command when you click
**Refresh Usage** or open AccountDeck (the setting above turns that off). It also opens `agy` in a
Terminal window when you add an account. When you open AccountDeck or act on Antigravity, it asks
`agy --version` for the health report, once per installed `agy` file during a service run. The service's
health report uses the remembered version and says when it is not checked yet; it runs no version check of
its own. The report run by hand (`run.py --doctor`) shows no `agy` version and does not run `agy`.
AccountDeck never changes a part of a sign-in, never sends a request to Google and never uses an
Antigravity sign-in itself: the only program that talks to Google is your own `agy`.

Google's FAQ also says that wrapping `agy` inside third-party applications is not supported under consumer
plans, and the usage read runs `agy` from AccountDeck. If you would rather it didn't, turn off **Read
Antigravity usage when I open AccountDeck** and don't use **Refresh Usage**; saving and switching work
without it.

It is still a third-party tool beside Antigravity, and keeping several accounts is your own decision and
your own risk. Google decides what its terms allow, and AccountDeck can't promise that Google will accept
how you use it. Read [Google's terms for Antigravity](https://antigravity.google/terms) and its
[FAQ](https://antigravity.google/docs/faq) yourself, and use only accounts that are yours.

## Usage and alerts

Each limit shows what is left, or what is used if you choose so under **Show usage as** in Settings → General,
and when it resets: "in 40m" when it is near, else the day and time. A reset that has passed reads "resetting…"
until a reading confirms the refill ("refill expected" while the last reading is over an hour old), and a refill
reads "refilled" with its time for an hour. A reading over an hour old says so under the account's name
("Reading 3 h old"), and missing usage shows as "–", never as zero. A usage answer without the weekly limit
counts as a failed check: the last reading is kept and the account shows the error. A limit Claude has locked reads
**Locked by Claude** and counts as out until a reading clears it; a lock has no known end, so that account shows no
reset countdown or refill. Alerts (low, limit reached, reset confirmed, switch result) respect quiet hours and use macOS
notifications through the menu bar item. An alert is raised once per limit cycle. Five come through quiet hours:
every Claude Code account is out; a switch failed; usage credits are being spent, from half the monthly limit on;
the terminals go on with paid credits because no account can take over; and, with [linked Macs](#linked-macs), a
swap that can't be made, once more when the borrowed account starts on paid credits. An alert about a sign-in that
ends or is gone, the run-out, limits that can't be read, a new kind of limit, an account that is out, or a Mac that
was copied from another one waits for the end of quiet hours and is told then if it still holds. The rest is not
sent later; what needs you stands at the top of the dashboard and in the menu bar menu. Turning alerts or
notifications off still silences them all.

The blue card, **Claude usage left**, gives the room across the Claude Code accounts auto-switch may use, 100 %
for each account: weekly over all of them, 5-hour only over those that have that limit (no 5-hour bar when none
has) and never more than an account's weekly room, Fable 5.1 weekly over those that report it. Accounts left out of
auto-switch, signed out, on hold or without a reading don't count; the card names them.

AccountDeck forecasts when the terminal accounts run dry at the pace of the last 6 hours, simulated up to
7 days ahead to 99 %, each account's room returning at its weekly reset. The blue card says it in its last line
("At this pace: lasts past the next refill", or "runs out around Wed 7:00 PM"). A confident forecast under 24
hours, with over an hour's wait for a refill, raises one warning, "Terminals may run out before a weekly reset",
and once more under 3 hours; both wait for the end of quiet hours. Usage credits are real money: when the amount
spent rises, AccountDeck alerts at once (at most
hourly per account, critical from half the monthly limit), and when the terminals' account is out with
credits still able to pay and nobody can take over, one critical alert says so. Credits never gate a
switch.

If Claude's usage report stops giving the weekly limit, AccountDeck raises one alert ("AccountDeck can't
read Claude's limits"), which waits for the end of quiet hours, and clears it when readings return; terminals that hit a
limit still move, and sign-ins and manual switches still work. Changes in the report's shape are logged
by name.

## Limit resets

Anthropic and OpenAI sometimes give an account a **limit reset**: a one-time refill of a usage limit that you
keep and use when you choose (OpenAI calls it a banked reset). AccountDeck shows how many each Claude Code,
Claude Desktop and Codex account holds, and can use one for you. Antigravity has none.

### What you see

An account that holds any shows a chip with their number, titled for example "2 limit resets". The account's
details (click its name, or **Show Details** in its ⋯ menu) list them: each reset's name, what it refills, its
use-by date and, when it cannot be used right now, why ("It can be used only once a limit it refills is
reached.", "No limit is below 80% left, so there is nothing to reset right now.").

- **Codex:** the count comes with every usage reading. Nothing more is asked.
- **Claude:** Claude's usage answer leaves the resets out, so AccountDeck asks once more after a successful
  usage read of an account: at most once an hour, or every 15 minutes when you refresh. A read that fails or
  is refused never touches the usage reading; after a refusal, or three failures in a row, AccountDeck waits 6
  hours for that account and shows the earlier answer with its age. **Read Claude limit resets** in
  Settings → Advanced turns the read off: AccountDeck then shows no limit resets for Claude accounts and
  cannot use one, by your click or automatically. It is on by default. Enabling it queues an ordinary usage refresh; the reset read still
  respects those intervals and any refusal backoff. Before a successful reset read, the account shows no
  limit resets. A manual refresh may need to wait for the
  15-minute interval even when ordinary usage has already changed.

Anthropic decides where an account's resets are offered. When it answers that they are for claude.ai only,
or that the account gets none, the list says so in one sentence and there is nothing to use here: open
claude.ai → Settings → Usage for that account instead.

### Using one

**Use a Limit Reset…** in the account's ⋯ menu, its chip, or **Use…** beside a reset in its details opens a
sheet with the account, the reset (a
choice when it holds several kinds), what will happen and what to know first. **Keep It** is the default
button; **Use Limit Reset** sends it. Nothing is sent before that click, and a reset that is used cannot be
had back.

- **Codex:** the reset is used through Codex's own app-server, as Codex's own "Redeem reset" does. Codex
  applies one only when a limit it covers has less than 80% left; otherwise nothing is used. The limits it
  refills start a new period, so their reset times move.
- **Claude:** AccountDeck sends the request itself with that account's saved sign-in: the request Claude
  Code's `/limit-reset` sends, under Claude Code's name, as it reads the resets. Anthropic lists an account's
  resets only to Claude Code and claude.ai, so AccountDeck names itself Claude Code on these two requests and
  nowhere else. The day the weekly limits reset stays the same,
  and extra usage already billed is not refunded. Anthropic documents its own button for this on claude.ai
  only (Settings → Usage) and may refuse the request from anywhere else; AccountDeck then says "No limit
  reset was used" with the reason. Using your sign-in from a tool beside Anthropic's own apps is your
  decision, as keeping several accounts is.

AccountDeck looks once more right before it sends: a reset that changed since the sheet was drawn, or that
is gone, is not used, and the sheet is shown again. The outcome arrives as a report:

- **Used one … on ….** The account's limits are read again, within the request limits.
- **No limit reset was used**, with the reason: nothing to reset, not available here, another one was just
  started, the sign-in did not work.
- **It is not known whether the limit reset was used.** The request went out and no answer came back. The
  account shows "A limit reset may have been used at …" while AccountDeck reads it again; the next readings
  settle it. Using the same reset again meanwhile repeats the same request, which the provider counts
  once, so one reset can never be used twice by a lost answer.

For a Claude account saved in both Code and Desktop, an unresolved use also blocks the other entry.
Retry from the original entry, or wait for a reading to settle it. Neither entry can be removed while that
request is unresolved. The same request key can be retried for ten minutes; an incomplete answer after
that time still keeps the warning and blocks a new use until the matching count is known. A Fable reset
refills Fable's weekly limit, and its session limit if it has one; it does not refill all weekly usage.

A use needs a sign-in that works now and a reading under an hour old: an account that needs a sign-in, a
Codex sign-in about to expire, or a stale reading is refused with what to do first (usually **Refresh Now**).

### Using one automatically

**Use a limit reset when every terminal account is out**, in Settings → Auto-Switch, lets AccountDeck use a
Claude Code limit reset without asking. It is off unless you turn it on, and it works only while
auto-switch and **Read Claude limit resets** are on. A reset that is used cannot be had back, so the rules
are narrow:

- **When.** Every terminal account your terminals could run on must be out: with 3 % or less left of its
  weekly limit or its Fable weekly limit, by a reading under 15 minutes old, with that limit's own reset still
  ahead. For the account in use it is your switch point, if you set that below 3 % left: auto-switch
  looks for another account only from there. The accounts that count are the one in use and
  those auto-switch may move to. Accounts you left out of auto-switch, accounts still signed in on the PC,
  and accounts that need sign-in, are on hold, are locked by Claude or are about to lose their login do
  not count. One account with room is enough to use nothing, the one in use too while its sign-in is ending
  or needs attention (a reset does not mend a sign-in). So is one whose reading cannot say (none
  yet, too old, incomplete): that account is read again first. A reading that shows an account out cannot
  say either when it was taken before a limit reset used on that account through AccountDeck (by you or
  automatically) or in the 10 minutes after it, because usage can lag behind a reset. A limit that refills
  by itself within 10 minutes is waited for. The 5-hour limit never causes a reset.
- **Which.** A reset fits when the account's list would let you use it now and it refills every limit that
  holds that account back: a Fable reset when only Fable's limit is out, a weekly or full reset when the
  week is. The account in use comes first, so your terminals stay where they are. Otherwise AccountDeck
  takes the reset that refills the least beyond what is out, then the one that expires first, then
  auto-switch's order, and auto-switch moves the terminals there once a reading shows the room. An account
  you left out of auto-switch is never reset. Codex and Claude Desktop resets are never used automatically.
- **One at a time.** AccountDeck looks once more right before it sends, as it does for your own use, and
  checks again that every account is still out, that the three settings are still on and that the reset
  still refills what is out. It uses no further reset while another action runs, while the outcome of a use
  on any Claude account is not known, before a reading of the account shows the refill, within an hour of
  the last automatic reset, or within 10 minutes (doubling to an hour) of a try that used nothing.
- **When it stops itself.** If a reading taken 10 minutes or more after a reset still shows that limit
  out, AccountDeck uses no more limit resets by itself and raises the alert **Automatic limit
  resets stopped**. Turn the setting off and on to start again. A reset used before you turned the setting
  off is still checked by the account's next readings, so turning it on later starts afresh.
- **Telling you.** Each automatic use shows as a report in the dashboard and a line in **Activity** (in **More**):
  "AccountDeck used one Fable reset on work by itself: every terminal account had 3% left or less." Its
  notification says "Used a limit reset on work" and "It refilled the Fable weekly limit. 1 left on this
  account." A try that used nothing is reported once, with the reason.

A reset that works only once a limit is reached becomes usable after Claude's next resets read (hourly).

### What AccountDeck never does with them

- It never uses a limit reset by itself unless you turned on **Use a limit reset when every terminal
  account is out**, and then only as described above: never before one expires, never from an alert or the
  forecast, never for Codex or Claude Desktop, never two at a time.
- It never renews a sign-in in order to read or use one.
- Its requests carry AccountDeck's own name, except the two about a Claude account's limit resets (the
  read and the use), which go out under Claude Code's name; Codex's are made by Codex itself.
- It keeps no reset's id, no organisation id and no request key in the dashboard's data or in its log.

## Linked Macs

AccountDeck can show one deck on several Macs. One Mac, the **Main Mac**, keeps the list of accounts and every Claude
Code and Codex sign-in, the shared settings, the readings, the alerts and the limit-reset decisions, and it runs
auto-switch for its own terminals. Every other Mac is a **Linked Mac**: it shows the Main Mac's deck and acts on it,
and holds a Claude Code or Codex sign-in only while it uses one. At any moment at most one Mac holds a usable copy of a
sign-in. Claude Desktop and Antigravity stay each Mac's own. Linking is off until you turn it on.

The Macs talk only through sealed notes, which a carrier passes on and can neither read nor change: **a shared
folder** that both Macs can open, such as one in iCloud Drive, or **your own relay**, a small Cloudflare Worker that
you deploy yourself from this repository
([relay/README.md](https://github.com/boha-k/accountdeck/blob/main/relay/README.md) says how). The folder is the
simplest; through the relay, changes arrive in seconds instead of minutes. AccountDeck still listens on 127.0.0.1
only.

![The Main Mac's dashboard with two Linked Macs in the picker (demo mode, synthetic accounts)](images/linked-macs.png)

### Linking a Mac

You start on the Mac that is to keep the sign-ins, then go to the other Mac. To link through a relay, deploy it first
([relay/README.md](https://github.com/boha-k/accountdeck/blob/main/relay/README.md)).

1. **On the Main Mac**, open **Settings → Macs** and choose **Add a Mac…** beside **Keep the sign-ins on this Mac**.
   **Set up linking** asks how your Macs reach each other:
   - **A shared folder** (the simplest; changes can take a few minutes). Type or paste the folder's full path on this
     Mac. To copy it, select the folder in Finder and press ⌥⌘C (Option-Command-C).
   - **Your own relay** (changes arrive in seconds). Its address, such as `https://relay.example.workers.dev`, and
     the setup token you made when you deployed it. The token is used once and never stored.

   Choose **Continue**. This Mac is the Main Mac from now on.
2. The sheet shows an invite. **Copy Invite** and paste it on the other Mac. It works once, for the next 15 minutes,
   and it is a secret: paste it only on your own Mac.
3. **On the other Mac**, open **Settings → Macs** and choose **Link to a Main Mac…** beside **Use another Mac's deck
   here** (a Mac with no account yet also offers it on its first page). Paste the invite. For a shared folder it then
   asks where that folder is on this Mac: type or paste its path, ⌥⌘C copies it here too.
4. That Mac now shows a code of 8 characters, such as `ABCD-EFGH`: "Enter this code on Mac Studio".
5. **On the Main Mac**, the sheet asks "Link MacBook Pro?" and says what that Mac may do (below). Type the code there
   and choose **Link MacBook Pro**.
6. **On the other Mac**, review what linking does there (below) and choose **Link to Mac Studio**. Until you do,
   nothing changes on either Mac, and both say "Review linking" at the top of the dashboard.

A slip of the finger costs one of five tries and changes nothing; after five wrong codes the invite is burned, and you
make a new one (if you typed the code as it was shown, the invite was changed on its way). If the invite was swapped on
its way, or the code is typed on another Mac than the one that made the invite, the new Mac says that the invite is not
from your Main Mac: nothing about your accounts was sent.

Before you type the code, the Main Mac says what the new Mac may do: it shows this deck and can act on it as you can
at the Main Mac (switch the Main Mac's terminals, Claude Desktop and Codex, quit Claude Desktop or end a Codex session
there for such a switch, use limit resets, rename, reorder and remove accounts, change the shared settings), and it can
use one Claude Code and one Codex account of the deck at a time. Each change that a Linked Mac makes leaves a line with
that Mac's name in the Main Mac's history.

The review on the new Mac comes once the Main Mac's deck is there, and says what linking does with that Mac's own
Claude Code and Codex sign-ins. The deck of the Main Mac replaces its list. A sign-in for an account that both Macs
have is put away (unlink within 7 days and it comes back); one that works only there goes to the Main Mac ("Only this
Mac has a working sign-in for Lambda. It goes to Mac Studio."); one that works nowhere asks for a sign-in. Claude
Desktop and Antigravity stay as they are. In the first minutes after you confirm, those sign-ins go one at a time,
each once no session has used it there for 2 minutes, so nothing is interrupted. If something changes meanwhile, as
when a sign-in ends, nothing more goes until you confirm again. Linking can't, by itself, cost a Mac a sign-in it had:
a put-away one stays at least 7 days, and as long as no other Mac is known to have a working one. One that went to the
Main Mac stays there, though, and a data folder put back from a copy loses the way back too.

From then on you sign in once: a new sign-in or **Sign In Again** on either Mac reaches the Main Mac by itself, and
every Mac of the link can use it from there.

Over SSH, without a window: `run.py --link-setup --relay URL` (or `--folder DIR`) and `run.py --link-invite` on the
Main Mac, `run.py --link-join` on the new Mac (it reads the invite from the terminal, shows the code, then the review),
then `run.py --link-confirm` on the Main Mac (see [Command line](#command-line)).

### Working from a Linked Mac

The dashboard shows one Mac at a time; the picker at the top right chooses which. On a Linked Mac it opens on the Main
Mac: its whole deck with all four apps, and every button acts there, with the Main Mac's own plans and confirmations.
While the Main Mac can't be reached its buttons are off, and the deck says when it was last heard from. A click that
the Main Mac hasn't confirmed within 60 seconds (10 minutes over a shared folder) says so; it may still have run, and
the next deck shows it. Where an app on the Main Mac uses an account AccountDeck hasn't saved, a Linked Mac says "No
saved account in use": choose **Save** for it on the Main Mac.

In the Linked Mac's own view, **Switch** on a Claude Code or Codex account of the deck brings that sign-in here; the
Main Mac's copy goes out of use before the sign-in leaves it. The account goes back after 30 minutes without a session
here, counted in awake time from the last session, on **Give Back**, or when another account replaces it. **Keep It
Here** keeps it until you give it back, and **Settings → Macs → Accounts come back after** sets the time, from 10
minutes to 4 hours. The Main Mac can **Ask for It Back**: it goes back once no session uses it here. A Claude Code
session that was running while its account moved can go on with the access token it has, for up to about 8 hours.
When a borrowed account runs out, the Main Mac picks the next one and swaps them; nobody on a Linked Mac leaves a
borrowed account by themselves, and Codex has no automatic switch. The Main Mac never lends the account its own
terminals use, nor the one its Codex is signed in with. A Codex account goes back once Codex is closed on the Linked
Mac.

With **Take an account when Claude Code starts here** (Settings → Macs on the Linked Mac, off by default), a Claude
Code that starts without an account takes the one with the most room that the Main Mac isn't using, and a
notification says which. Codex is never borrowed by itself.

### An account added on a Linked Mac

**Add Account…** on a Linked Mac signs in there and sends the new sign-in to the Main Mac, which keeps it. A new
sign-in for an account that the Main Mac already has (**Sign In Again**) needs nothing more: the provider's answer shows
whose sign-in it is. A new account waits at the Main Mac until you accept it there. Until then the Main Mac never
switches to it, and lends it only to the Mac that added it. The Main Mac's dashboard lists each such account by its
e-mail ("MacBook Pro added work@example.com") with **Use It Here**; `run.py --link-accept` on the Main Mac asks about
each in the same way. With the Main Mac's own setting **Ask me here before this Mac uses an account that another Mac
added** off (Settings → Macs there; it is on by default), such an account is used at once: turn it off only if nobody
else can get at your other Macs. If an account shows up that you don't know, remove the Mac that added it (below): the
accounts it added that you didn't accept go with it.

### Notifications and quiet hours

With linked Macs you get each alert once, on one Mac. What the Main Mac has to say, about itself and about every account
in its list, shows on the Mac you used last. What a Linked Mac has to say about itself shows on that Mac while it is the
one you used last, or while the Main Mac can't be reached. Its critical alerts always show there, also in quiet hours: a
swap that can't be made, a switch that failed, and usage credits being spent as described above.

A Linked Mac that has an account of the deck tells you when it can't reach the Main Mac: after an hour when that is a
desktop, after a day when it is a laptop. Advice to switch that came with the last deck isn't shown meanwhile.

Five alerts tell what another Mac did or holds: it says it has an account (this one can also come when a Mac unlinks
itself, and then stands until you put it away on the Main Mac), it added one, it sent a sign-in of another account, it
removed one, or it holds an account and hasn't been heard from for 3 days. They are also told on the Main
Mac itself, whichever Mac you use and also with alerts turned off, and they can't be put away from another Mac. Quiet
hours are each Mac's own (see [Usage and alerts](#usage-and-alerts) for what comes through them).

### Removing a Mac, unlinking, stopping

**Unlink…** in Settings → Macs on a Linked Mac ends its link, and its sheet says first what becomes of each account.
What no session uses here goes back to the Main Mac, if the Main Mac can be reached. What a session uses, or what can't
go back, stays on this Mac as its own account, still the only sign-in of it, and the Main Mac shows Sign In Again for
it. A sign-in that was put away when you linked comes back where the account has no working sign-in here, one for each
account. Nothing else is deleted. If the Main Mac hasn't confirmed taking an account back after 2 minutes, **Unlink
Anyway** forgets that move, and the sheet says what that means for the account. Then the Mac works on its own again.
After an Unlink the last deck can stay in that Mac's backups.

**Remove…** beside a Linked Mac in Settings → Macs on the Main Mac shows its plan first. What that Mac held shows Sign
In Again on the Main Mac, and that Mac keeps what it held; the plan says, for each account, what you can do at the
provider if that Mac is lost ([If a Mac is lost](#if-a-mac-is-lost)). The accounts it added that you didn't accept go
with it; those you accepted stay. Where that Mac only said it had an account and the Main Mac put its own sign-in away
for it, a Claude Code sign-in comes back to the Main Mac and a Codex account asks for a new sign-in. The Main Mac has
no record of lending such an account, so that Mac may have it too and go on using it: the plan says so and names it
with the others. Over a shared folder, also stop sharing the folder with that Mac: removing it can't take the folder
away. A removed Mac is told, keeps what it held and works on its own again. Its relay token works for up to 30 days
and does nothing but tell it that it was removed. A Linked Mac that holds an account and hasn't been heard from for 3
days raises an alert, and Remove is offered.

**Stop Linking…** on the Main Mac is offered once no Linked Mac is left, or when the relay has deleted the link. It
deletes no account: every account that was on another Mac shows Sign In Again here, and one that another Mac added
and you haven't accepted goes on waiting. Over a relay, the link is deleted there if the relay can be reached at that
moment ([relay/README.md](https://github.com/boha-k/accountdeck/blob/main/relay/README.md) says what to do about one
that stayed). Over a shared folder, the link's files stay in it, in a folder such as `AccountDeck2 Link 3f2a9c1e`,
and you can delete that. If the relay answers that it doesn't know this link any more, nothing is deleted on any Mac:
choose **Set Up Again…** there and paste the relay's setup token. If the relay has deleted the link, Stop Linking
works with Linked Macs left too: its plan says which accounts they have, and on each of them you then choose
**Unlink…**.

A move that isn't confirmed after 2 minutes says so, and neither Mac uses the sign-in meanwhile. After 24 hours the Mac
that gave the account away offers **Forget This Move…**: the account then shows Sign In Again there, and if the other
Mac has it, it keeps working there until you remove that Mac.

### If a Mac is lost

AccountDeck ends no sign-in at a provider, and doesn't try to. What the providers' own pages offer:

- **Claude Code.** On claude.ai, **Settings → Account** lists your Claude Code sign-ins under **Where you're logged
  in**, after your other sessions; the three-dot menu beside one has **Log out**. If they aren't listed there,
  **Settings → Claude Code** has a trash can icon for each. **Log out of all devices** (also under Settings → Account)
  ends every session, Claude Code's included, but not API keys; it isn't in the mobile apps. Logging out a device
  listed among your active sessions logs it out of your Claude account, but not out of Claude Code.
- **Codex.** ChatGPT can't end just that sign-in. Logging out of all devices in your ChatGPT account settings is the
  closest, and OpenAI doesn't say whether that reaches Codex. Its list of active sessions (Settings → Security and
  login, or Security) doesn't show or manage Codex sign-ins; **Log out all**, confirmed with **Log out of all
  devices**, can take up to 30 minutes. `codex logout` removes the sign-in saved on the Mac where you run it.
  OpenAI's pages don't say whether it ends anything elsewhere, so change accounts in AccountDeck, not with
  `codex logout`.

These are taken from the providers' own pages, read on December 14, 2026: the Claude Help Center's "How do I log out
of all active sessions?" and "Manage your active sessions"; the OpenAI Help Center's "Managing active sessions in
ChatGPT" and "How do I log out of all of my devices?"; and OpenAI's Codex documentation, "Developer commands" and
"Authentication". Their menus may have changed since.

### A Mac set up from another one

When a Mac is set up from another one with its keychain (Migration Assistant, a cloned disk) or gets a new logic board,
AccountDeck there says "This AccountDeck was copied from MacBook Pro". A sign-in works on one Mac at a time, so nothing
of the link runs there, every Claude Code and Codex sign-in that came along is off, and both apps are signed out (Codex
once it is closed). Nothing is deleted. AccountDeck tells you once, two minutes after it first starts on the copy, or
when the quiet hours end. Then choose in Settings → Macs:

- **If MacBook Pro still runs AccountDeck: Link to a Main Mac…** links this Mac to your Main Mac. The copied sign-ins
  keep working on MacBook Pro and stay off here; sign-ins made on this Mac since the copy are its own and go through
  the review like any other. Before anything is sent it says: "The sign-ins that came with the copy stay off on this
  Mac. They keep working on MacBook Pro. If MacBook Pro is gone, cancel and choose Use Them Here." While Codex still
  runs with a sign-in that came along, quit Codex first.
- **If MacBook Pro is gone: Use Them Here…** keeps the copied sign-ins on this Mac, without a link. Choose it only if
  MacBook Pro no longer runs AccountDeck: a sign-in that moved between Macs after the copy was made may then work on two
  Macs, until this Mac is linked again. Macs that were linked to a copied Main Mac have to be linked again.

### What the relay costs

Cloudflare's free plan (its numbers as of December 2026) allows 100,000 requests a day for Workers and 100,000 for
Durable Objects. One Main Mac and one Linked Mac, measured in December 2026, make about 200 requests an hour while the
Linked Mac is off or away, about 320 while it sleeps, and 1,000 to 1,450 while it is in use: under 5,000 a day when it
stays off, about 15,000 with eight hours of use and about 20,000 with fourteen. Cloudflare's count for the Durable
Object runs some 40% above that, because the end of each wait counts there too. A second Linked Mac was not measured:
reckon with about 1,000 more for every hour it is in use. Each Mac counts its own requests, and above 20,000 in a day
(UTC) it asks slowly: "Updates from Mac Studio are slower until … The relay is near its daily limit. Actions still go
through." The free plan's daily limits belong to the whole Cloudflare account, so put the relay on an account that runs
nothing else that matters, or on a paid plan.

### Known limits

- **The Main Mac can change nothing on a Linked Mac** but asking for an account back (**Ask for It Back**) and removing
  that Mac. What a Linked Mac holds goes back by itself after the time you set, or with **Give Back** there.
- **A Codex sign-in that stops working while Codex uses it**, for example after somebody typed another sign-in over it
  in Terminal (`codex login`). AccountDeck saves Codex's sign-in when it switches Codex to another account, when it
  gives the account to another Mac and after a restore, not while Codex runs, so a sign-in typed over it loses a renewal
  that Codex made since, as in 2.3. The account looks fine while Codex is on it. AccountDeck notices only after Codex is
  on another account, at its own next renewal of that sign-in, or at the next sign-in; that can take up to eight days.
  If another Mac has a working copy put away, the account then mends itself. A whole Mac put back from a backup can show
  it too (below). Sign in to Codex accounts through AccountDeck (**Add Account…**, **Sign In Again**), and if Codex
  says an account's sign-in no longer works, choose **Sign In Again** for it: that always works.
- **A sign-in that Claude or OpenAI ends after AccountDeck renewed it**: a put-away copy of it that would still have
  worked may already be gone on another Mac (put-away copies go after 7 days). The account then asks for a new
  sign-in.
- **A data folder put back from a copy** loses the sign-ins saved in it after the copy was made, also one that another
  Mac sent to this Mac in the meantime: that Mac counts it as delivered and doesn't keep it. Those accounts ask for a
  new sign-in on this Mac (not the one Claude Code or Codex is signed in to there).
- **A data folder put back from a copy made before linking** loses the sign-ins that linking put away on that Mac.
  That costs nothing while the Main Mac's sign-in for the account works. If that one stopped working while the other
  Mac was off, the account asks for a new sign-in.
- **A data folder put back in the first minutes after you confirmed linking, from a copy made before you confirmed
  it**: the accounts whose sign-ins were still on their way to the Main Mac ask for a new sign-in on that Mac (not the
  one Claude Code or Codex is signed in to there), and AccountDeck's notice about the restore names them. No other Mac
  has their sign-in, so sign in to each again.
- **AccountDeck stopping at one exact moment while it puts a data folder right**: the notice about the restore then
  doesn't name the accounts that need a new sign-in. They still ask for one in their rows.
- **A whole Mac put back from a backup** (Time Machine, Migration Assistant) can bring back a newer Codex sign-in of a
  borrowed account than the one that Mac gave back, if somebody typed another sign-in over Codex's before AccountDeck
  saved its renewal. AccountDeck then takes that copy out of use, and the account asks for a new sign-in, as it did
  before the backup was put back.
- **The Main Mac's data folder put back from a copy made before it lent an account**: the Mac that borrowed it keeps
  it, but the other Macs don't take that Mac's word on its sign-in until the account moves again. Until then the
  account may ask for a sign-in on that Mac although a working one lies put away on another. Nothing is lost.
- **An account that shows as moving and says nothing more**: a step of the move fails again and again. The health
  report (`run.py --doctor`) counts it among the last hour's warnings as `link.part_failed`, and that line in the log
  names the step and its error.
- **A Mac set up from another one that keeps saying "AccountDeck is still signing Claude Code out. Try again in a
  minute."**: AccountDeck can't sign Claude Code out there. You can sign out by hand on that Mac (`/logout`); what that
  does at Claude hasn't been checked. Either way the copy is then signed out there, and the account may ask for a new
  sign-in on the other Mac.
- The Main Mac has to be awake for 11 minutes in a row to tell whether another Mac is silent. Until then a new sign-in
  for an account that another Mac has waits, sealed, on the Mac where it was made.
- A clock that jumps forward can delete a put-away sign-in before its 7 days are over, though only while another Mac
  is known to have a working one.
- **A Linked Mac whose clock was ahead and has been set right**: if you then sign in by hand in Claude Code there to
  an account it has borrowed, that account can take about as long as the clock was ahead to go back, and goes back
  only once you have used Claude Code there. Nothing is lost.
- Over a relay, a Linked Mac removed while it was off for more than 30 days, or while the relay was set up again,
  isn't told. It says "The relay doesn't know this link any more", and that if you removed it on the Main Mac, you
  unlink it there: choose **Unlink…** on it.
- **Stop Linking while the relay can't be reached** leaves the link at the relay, and AccountDeck no longer has the key
  to delete it there. A Mac that was in the link can go on writing to your relay, though no Mac reads it;
  [relay/README.md](https://github.com/boha-k/accountdeck/blob/main/relay/README.md) says what you can do. Over a
  shared folder, the link's files stay in the folder, and removing a Mac can't take the folder away from it: stop
  sharing the folder with that Mac.
- **Stop Linking while the Main Mac can't tell whether an account's sign-in works** (OpenAI refused the Main Mac's
  last look at a Codex sign-in, or the sign-in can't be read at that moment) deletes what the Main Mac had put away
  for that account, though that may be the sign-in that works.
- **A new sign-in that a Linked Mac sends for a Codex account while OpenAI refuses the Main Mac's look at the one it
  has**, at a moment when the Main Mac can't check the new one with OpenAI, is kept beside the old one, and used only
  once the old one is known to have ended.
- **A new sign-in for the Codex account a Mac is on, after the one there had ended** (made on that Mac, or sent from
  another one): Codex reads its sign-in only when it starts. While a Codex runs there, AccountDeck asks you to quit it
  once, and gives Codex the new one by itself as soon as the last Codex is closed. If the link ends before that, switch
  Codex to another account and back; should the account ask for a sign-in after that, sign in once more. The copy
  that AccountDeck kept of the sign-in that the new one replaced is not used again, also where it still worked.
- **After an Unlink, an account may ask for a sign-in once although an older sign-in of it lies put away on that
  Mac**: Unlink brings back the newest one, and when that one no longer works, nothing tries the next. Nothing is lost;
  linking again finds it.
- **A Mac that keeps a borrowed account at Unlink**, because a session was using it, leaves the Main Mac asking for a
  sign-in for that account, also when that Mac has a sign-in of its own for it put away: that one stays put away
  there.
- **A Linked Mac's data folder put back from a copy made before its Unlink** asks for a new sign-in for each account
  whose sign-in the Unlink had brought back.
- Over a shared folder a click can still run 10 minutes later.
- Quiet hours are each Mac's own, but an alert that waits for their end goes by the Main Mac's. One raised outside
  them and meant for a MacBook inside its own quiet hours isn't shown there; the list has it.
- Alert texts are made on the Main Mac, with its clock and time zone: "Back at 3:40 PM" is wrong on a Mac in another
  time zone. The reasons beside each account in the Main Mac's view follow that Mac's **Show usage as**.
- A tool that moves the mouse to keep a Mac awake makes it the Mac in use, and so the one that shows notifications.
- An alert raised while the MacBook sleeps shows on the Mac Studio only; one raised within a minute before a MacBook
  is closed may show on both.
- Some copies can't be told apart from the Mac they came from: a Mac put back whole from an image of its own disk,
  keychain included; a copy before AccountDeck first started on it; a copy of a Mac that was never linked or only ran
  2.3.0; a copy under another user name. [UPGRADING.md](UPGRADING.md#restoring-a-mac-that-is-or-was-linked) says what
  each means.

## Reliability

AccountDeck restarts itself if its background loop or all usage checks hang (5 and 10 minutes; 15 during
a switch), at most 3 times an hour, and tells you. It also starts again when another program stops it (`kill`, or a
script's `pkill` that matches too much): only **Quit** keeps it off. It checks its database at start and daily and keeps 7
daily backups in `backups/`. A damaged database is moved aside and restored; readings since the backup
are lost, logins are not, as they live in the vault. With no good backup it stops and changes nothing.
If port 53157 is busy at start it waits up to 20 s before using another one, and says so.

`run.py --doctor [--json]` says in one command whether AccountDeck is healthy and still fits the
installed Claude Code: service, runtime, database, Claude Code's files (key names only; the Keychain item
by its attributes only), each terminal account by label, auto-switch, Antigravity (whether `agy` is
installed, its sign-in by the Keychain item's attributes only, the saved accounts), notifications, disk
and the last hour's log warnings. It only reads, and exits 0 when healthy, 1 when not. The dashboard gets
the report every 5 minutes, using the remembered Antigravity sign-in state and `agy` version. A Claude
Code update is a log line; only a format that no longer matches raises one alert, which at night only stands
in the dashboard.
[TROUBLESHOOTING.md](TROUBLESHOOTING.md#the-health-report) has the full command line.

## Updates

Every 5 minutes, and when you open its menu or its dashboard, an installed AccountDeck asks GitHub whether a
newer release is out, so it hears of one within minutes. Each check is one small request that names only
AccountDeck's version; after checks that fail it waits longer, up to an hour. When one is out, the dashboard's
toolbar and the menu bar menu offer **Update to X…**, and one notification says so. **Update to X…** first says
what will happen, with **What's New** and **Skip This Version**; **Update** then opens a Terminal window that
installs the release with the same installer as a manual update: it keeps every saved account, restarts only
AccountDeck and puts the previous version back if the new one is not healthy. Open Claude, Codex and `agy`
sessions are not touched. **Update** is off, and says why, while another action or a sign-in is in progress (an
Antigravity Add counts until it has ended), and while an update started from AccountDeck is still running ("An
update is already running in a Terminal window.").

**Settings → About** shows what the last check found, with **Check for updates automatically** (turn it off
and AccountDeck never asks) and **Check Now**. `run.py` started straight from a git checkout does not check; a
copy installed from a checkout with `install.sh` does.
[UPGRADING.md](UPGRADING.md) has the whole story.

## Command line

The installed app runs `run.py` with its own Python. In Terminal:

```sh
AD="$HOME/Library/Application Support/AccountDeck2"
"$AD/runtime/python/bin/python3.14" -E -s "$AD/app/run.py" --version     # version and build
"$AD/runtime/python/bin/python3.14" -E -s "$AD/app/run.py" --doctor      # health report (--json too)
"$AD/runtime/python/bin/python3.14" -E -s "$AD/app/run.py" --help        # every option
```

`--version` prints the version and the build it was installed from. `--set-autostart on|off` does what
**Open at login** does. `--serve` runs the service without the menu bar item and `--demo [SCENARIO]`
serves synthetic accounts from a temporary folder; both are for development (see
[CONTRIBUTING.md](../CONTRIBUTING.md)).

The `--link-*` commands do what Settings → Macs does, through the running AccountDeck, for a Mac you reach over SSH
([Linked Macs](#linked-macs)). A secret (the relay's setup token, an invite, a code) is read from the terminal, never
from the command line. On the Main Mac: `--link-setup --relay URL` or `--link-setup --folder DIR` makes this Mac the
Main Mac; `--link-invite` prints an invite, on this terminal only; `--link-confirm` takes the code the new Mac shows;
`--link-remove NAME` and `--link-stop` show their plan and ask; `--link-accept` asks about each account another Mac
added. On the Mac that joins: `--link-join [--folder DIR]` reads the invite, shows the code to type on the Main Mac,
waits, then shows the review and asks; when the join fails it says why and ends with exit code 1. `--link-merge` shows
that review again if the terminal was closed, and `--link-unlink` unlinks, after saying what it does. `--link-status`
prints the link as JSON: the role, this Mac's name, each Mac with its state and the accounts it holds, the number of
open moves and the connection, nothing secret. Each command exits 0 when it is done, 1 when it was refused or not
confirmed.

## Accounts from the PC (optional)

Most people never need this. AccountDeck 2 began on Windows; that build is retired, and this one keeps
only the Mac's side of the move. **Import from PC…** in the dashboard's **More** menu (or `run.py --import-from-pc
BUNDLE --passphrase-file FILE` against the running service) imports an `.adeck` bundle exported by the
Windows build and shows its confirmation code; `run.py --move-status` prints the import status. An
account still signed in on the PC is listed without a sign-in and is never read or switched until its
hand-over bundle is imported. A Claude Desktop account imported before Claude Desktop was set up here
finishes once Claude Desktop has been opened once.
