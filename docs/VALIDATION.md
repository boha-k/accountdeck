# AccountDeck 2 for Mac: validation

What the automated checks prove, and the checks a maintainer runs by hand on real accounts.
[CONTRIBUTING.md](../CONTRIBUTING.md) says how to set up a development Python (`$PY` below).

## Automated (safe mode, synthetic only)

```sh
bash tools/check.sh                                                      # everything below except the install tests
ACCOUNTDECK_SAFE_MODE=1 "$PY" -E -s -m unittest discover -s tests -t .   # the unit tests alone
```

A suite that guards the paths where a regression would lose or corrupt a sign-in or switch the wrong
account. The link's tests, at the end of the table, make up most of it:

| Area | Tests |
| --- | --- |
| Vault and database | Mac vault cipher round trip, three generations, tamper/wrong-key fail closed; a guarded Codex save never replaces a newer refresh token; an older terminal login never replaces a newer one; a damaged database goes back to its backup with every login following the vault, and with no good backup the start stops and changes nothing; Antigravity's sign-ins stay in their own table and `agy-` records, which a restore never takes for another app's, and removing one removes only its records (`test_vault.py`) |
| Data compatibility | A data folder saved by each released version (2.0.0 and 2.1.0, in `tests/fixtures/`, made by `make_baseline_data.py`) loads in this build with every account, owner, secret, setting and import record, and its schema is unchanged but for Antigravity's table, added after a backup; the old builds named by `ACCOUNTDECK_BASELINES` (`tools/check.sh` makes them from the tags `v2.0.0` and `v2.1.0`) still open the folder after this build used it, with every kind of Antigravity data in it (two accounts, a reading, an error, an older copy, an unfinished switch and Add, both settings), and see none of it (`test_data_compat.py`). The frozen identifiers that live in code keep their values, Antigravity's table, columns, record names and settings among them (the frozen-identifiers test) |
| Updates | `tools/upgrade_test.sh`, in a temporary prefix: each older version installed with a released version's data, this build installed over it; the data files are unchanged byte for byte, the old app is in `app-backups/`, the snapshot in `update-backups/` equals the vault, and the installed code reads every account and secret. With a stub service: a healthy update reports every saved account still there, an unhealthy one rolls back with the data untouched, a busy service and a downgrade are refused. With two Antigravity accounts saved, an update keeps and counts them (`--dry-run` too), and a new version that loses one is rolled back |
| Update check | GitHub's answer is untrusted: only a redirect to exactly this repository's tag page of a plain version names one (another repository or host, extra path parts, an over-long or non-numeric version are refused; the release list and a 404 mean no release); the API, asked only when the redirect cannot be read and at most once a day, offers nothing for a draft, a prerelease or a malformed, hostile or oversized answer; the last good answer stays; checks that fail wait 5, 10, 20, 40, then 60 minutes, GitHub's Retry-After holds every check back up to 6 hours, and one success resets the wait; a check that found nothing new writes and logs nothing, and what earlier builds saved still loads; versions compare as dotted numbers; a failing or hanging check never fails a tick and never raises, and a look at the app never waits for it; safe mode and a source checkout never reach the network; a version is notified once and a skipped one never; start-update runs only the offered, validated version and refuses where it must; `updates.REPO` equals `REPO=` in `get.sh` (`test_updates.py`, with a stand-in for GitHub) |
| Release package | `tools/mac_package_test.sh`: the package installs into an empty folder, holds exactly the shipped file set and nothing private, and `get.sh` installs it from a `file://` release folder |
| Terminal auto-switch | Threshold order and eligibility, the 99 % fallback, refill/outage/expired-token holds, burn-rate early switch; accounts with and without a 5-hour window side by side; a new meter moves terminals and a codename does not; a lock counts only on a limit that holds terminals; Fable's weekly limit holds them whatever is pinned, and an account whose week is spent is left for one that is only out of Fable; the user's own choice holds against the threshold until 99 %; the early switch never trades places nor follows an automatic switch; a limit error counts only after the settle margin (a Fable one with no model pinned too), a reading with room takes it back, and auto-switch never returns to an account left at a limit; the forecast forgets readings from before the terminals came or the Mac slept (`test_cli_policy.py`) |
| Switches and rollback | Terminal switch keeps shared MCP/plugin logins and saves the outgoing login; an unverifiable switch restores the exact previous bytes; a rollback never undoes a later Claude Code write and keeps its encrypted backup; a Claude Desktop switch with Claude closed restores the target and saves the outgoing account; two refused reads at least 3 minutes apart mark the live login dead; a sign-in on the account in use goes live at once and never over a newer login; an interrupted switch settles by itself and keeps a newer login; the account in use is never removed, also while Claude Code holds no login; an automatic switch ends the user's own choice; a failure about this Mac holds auto-switch and backs off no target (`test_switching.py`) |
| Codex | A dropped sign-in asks for sign-in again. A login Codex holds or Recover may put back is never renewed. Interrupted renewals recover without a second send. A missing refresh token, another workspace or a renewal during backup cannot overwrite a login. Only a session certainly on another login is left out of a switch (`test_codex_refresh.py`). |
| Codex switching | An early Save keeps Add open. The matching login can finish while sessions run. Replacing the current workspace's sign-in requires confirmation and an unchanged file. Auto-switch needs opt-in and a closed Codex, honors Undo and rechecks the workspace, limits, settings and sessions before writing (`test_codex_refresh.py`). A Main Mac can switch to a borrowed account only after it comes back (`test_link_scenarios.py`, S1). |
| Antigravity | Save is refused before the notice about Google's terms is accepted (Add and Switch pass the same gate); a switch never loses the outgoing sign-in: a failed write puts the earlier one back, and when that fails too both sign-ins wait for **Recover**, which refuses an unreadable current sign-in and saves another account before writing; a switch waits while `agy` runs and never stops it, **Switch Now** and Add are refused then; an Add that is cancelled, loses its sign-in window, times out or outlives a restart puts the earlier sign-in back only once no `agy` runs; `test_ending_an_add_never_writes_while_agy_runs` checks that a sign-in finishing after Cancel is saved and kept; a Switch, an Add or a Recover looks again right before it writes, and stops with nothing changed when `agy` started or its sign-in changed since the first look; a third account's sign-in found after a failed switch is left for **Recover**, which saves it first (a work or school sign-in is left as well); Sign In Again as someone else saves that sign-in apart; a reading is dropped when `agy`'s account changed during the run; a day of ticks with `agy` renewing hourly and its account at its limits runs no `agy` usage or version check and switches no Antigravity account, even while a terminal account at its limit is switched automatically; opening AccountDeck reads once and checks the changed `agy` file's version; no Antigravity id enters alerts or events, including when a waiting switch gives way; a restored database gets its rows back from the saved sign-ins and marks a row whose sign-in is gone (`test_antigravity.py`). With a stand-in for `security` and a stand-in `agy`: the real usage sample and the shapes `agy` may print parse, including missing limit names or windows and empty group names, and hostile or broken answers fail cleanly; a sign-in is read and put back whole with `agy`'s own `security -i` command on stdin, every store state reads without raising, one too long is refused and never sent another way, and no part of a sign-in reaches a log, an argument or a message; the usage run's command, environment, folder and log; a run counts as AccountDeck's own and ends at its limits; failures are told apart; `agy` counts as running even behind a link, T3 Code's agent does not, and the sign-in window unsets what would move its sign-in (`test_antigravity_store.py`) |
| Limit resets | `test_resets.py`: a reset is used only through the plan the user confirmed, once per plan and never for another account's plan; a use whose outcome is not known sends the same request key again, also after a restart, and a reading settles it; a second click then never spends a second reset (the look that shows the first went through sends nothing, Claude's `unavailable`, a try that never left and a `cooldown` answering the key sent again keep the key, a count Codex left out proves nothing); a damaged memory never stops the state; the last look refuses a reset that changed; Claude's resets read runs only after a successful ordinary read, within its limits and never with the setting off; no reset id, request key, organisation id or token reaches the state, the log or an error text. Automatic resets: none with the setting off, with one account that has room or one whose reading is too old, and accounts left out or in need of sign-in do not count; the account in use comes first; a Fable reset is used when only Fable is out, and another account's weekly reset (the one expiring first) when the one in use holds none that fits, where auto-switch then moves; none while another job runs, while a use the user started or the automatic one has no known outcome, within the hour, or within 10 minutes of a try that used nothing; a reset that did not refill stops them, across a restart, until the setting is turned off and on; nothing is used by a reading from before a reset the user used on that account or from the minutes after it, for a limit about to refill by itself, or when the reset no longer refills what is out at the last look; an idle account between 97 % and a higher switch point counts as out |
| Move import | Main bundle (Desktop, terminal, Codex, still-on-PC), confirmation code, settings remapping, idempotent re-import, wrong passphrase writes nothing; hand-over fills only a waiting account (`test_move_import.py`) |
| Dashboard API | Loopback/session/origin rules, a valid Mac state on the demo engine, retired actions and settings refused (`test_server.py`) |
| Usage | An answer without the weekly limit is a failed read that keeps the last reading; malformed answers never raise; `limits[]` is the list of meters; only a rise in money spent alerts (`test_usage.py`) |
| Linked Macs: the rig | `tests/link_rig.py` links two or three made-up Macs, each the real engine on a synthetic home, and checks after every note and every tick that no two Macs can use one sign-in, that none is used once a newer one exists, and that nothing AccountDeck does by itself loses the only one that works. Each thing the check is there to catch is planted, caught and named, and a run in which nothing is wrong stays quiet (`test_link_rig.py`) |
| Linked Macs: notes and carriers | The exact bytes of a note, a sealed sign-in, an invite and the code, from vectors made apart from the code, and nothing changed, reflected, meant for another Mac or made to unpack without end is opened (`test_link_crypto.py`); a note in the shared folder is there whole or not at all, and only the link's own files count (`test_link_carrier.py`); the relay's conformance items against `link/fake_relay.py` always, and against the Worker when `ACCOUNTDECK_RELAY_URL` names one, with the client that talks to it and the Worker's settings (`test_link_relay.py`); what the link puts in `/api/state` and in its notes, and a state that would mislead is refused (`test_link_contract.py`) |
| Linked Macs: pairing and data | Two Macs become one link and end with each other's keys; someone between them, or with a copy of the invite, doesn't get in; the new Mac doesn't link to somebody who put their own invite in the Main Mac's place; a step that fails is finished later or leaves nothing; no secret reaches a command line, and a data folder put back from a copy is told from a crash (`test_link_pairing.py`); the link's tables inside schema 2: a note is accepted once, a move is decided once and goes one way, a take is one commit (`test_link_store.py`) |
| Linked Macs: moves | A sign-in that moves between two Macs, with the rig's check all along (`test_link_moves.py`); what becomes of the sign-ins a Mac had when it was linked (`test_link_merge.py`); a data folder put back from a copy (`test_link_recover.py`); a Mac set up from another one (`test_link_copied.py`); the spec's scenarios S1 to S38, each on the real service, ending with the check holding (`test_link_scenarios.py`) |
| Linked Macs: the service | The deck, the requests a Linked Mac sends, the `link-*` actions, which Mac tells the owner what, and the history's lines from afar (`test_link_deck.py`); where an action runs and what each link action answers, with plans good once and for 300 s (`test_link_service.py`); a Linked Mac asks for another account instead of switching by itself, the Main Mac alone lends and decides about limit resets, and an alert is shown on one Mac (`test_link_roles.py`); `run.py`'s `--link-*` commands against a demo service on a test port (`test_link_cli.py`); what the Macs keep secret never reaches the log (`test_diagnostics.py`); the health report (`test_doctor.py`) |
| Linked Macs: install and old data | `install.sh`'s count of the saved accounts before and after an update, where a row whose sign-in another Mac has may leave (`test_install_count.py`); the installer's lock functions under `tools/upgrade_test.sh`'s wrapper (`test_install_lock_check.py`); a part of `install.sh` or `uninstall.sh` that runs alone stops by itself (`test_install_guard.py`); the old builds open a data folder with the link's tables, records and keys and see none of it (`test_data_compat.py`); the link's tables, keychain items, records and marks keep their names (the frozen-identifiers test) |

`tests/test_mac_platform.py` covers process classification, the stop ladder, Keychain access on a
temporary keychain, the platform modules' imports, and what a stop signal does: after a SIGTERM AccountDeck starts
again, after a Quit it stays off. These checks do not prove that real providers
accept a switched or imported sign-in, or that the real `agy` behaves as its stand-in does; the manual
live checks below do.

## Manual live checks (maintainers)

These use a real install and real accounts, so a maintainer runs them by hand, on their own Mac, before a
release that touches the area. An automated agent never runs them. Save your work first and use accounts
you can afford to sign in to again.

- **Install and app:** install without preinstalled Python; open from Finder and Spotlight, then again
  while running — one service, the existing dashboard. Menu bar item in light/dark beside the notch;
  Quit; the browser can close while the menu bar keeps working.
- **Open at login:** toggle it; check the `local.accountdeck2` LaunchAgent, logout/login, no second
  service. Uninstall keeps data and removes the LaunchAgent.
- **Notifications:** send a test notification; check the permission prompt, denial and re-enabling.
- **Keychain:** note the access-dialog wording for `AccountDeck2 vault`, `Claude Safe Storage`,
  `Claude Code-credentials` and `gemini` (`agy`'s item) (metadata only; never copy values).
- **Claude Desktop:** switch while idle and with disposable work: SIGTERM quit, relaunch, two-way account
  verification, shared settings/MCP definitions intact. Cancel while waiting. In the dashboard's Claude
  Desktop table: **Save** keeps the account it is signed in to; **Add Account…** through to the end (Claude
  reopens on its sign-in screen, sign in with another account, **Save Account**) and once with **Stop…** (the
  previous sign-in comes back); switch both ways between two saved accounts with **Switch**; **Sign In Again…**
  on an account whose sign-in Claude no longer accepts.
- **Claude Code terminals:** enroll an account (saved only after its terminal closes); switch with a
  terminal open and check `/status` after its next message; VS Code extension follows; MCP OAuth and
  plugin logins survive both directions. Lower the threshold temporarily to watch an automatic switch,
  its reason and the 10-minute Undo.
- **Codex** — check terminal, editor and desktop app detection, the file-backed store, a switch in both
  directions, Undo, and **Add Account…** by browser and device code. Compare the workspace name, limits
  and credits with Codex. Check a wait and cancellation. With auto-switch enabled temporarily, confirm
  that an open session keeps its account and a switch after it closes respects the selected order.
  Try **Sign In Again…** with a different workspace of the same email and check the sheet names the right one.
- **Antigravity** (personal Google accounts you can sign in to again):
  `security find-generic-password -s gemini -a antigravity` (never with `-w` or `-g`) shows the item
  without asking, and its modification date moves about hourly while `agy` runs. Read the note about
  Google's terms, then **Save**; **Add Account…** through to the end (the Terminal window shows `agy`'s
  Google sign-in) and once with **Stop…** while the sign-in window is open:
  the earlier sign-in comes back only after the window is closed and no `agy` runs. **Switch** both ways. Most
  important: after a switch, `agy` starts as the target account with no Keychain prompt, so the item
  AccountDeck rewrote stays readable by `agy`. Then `agy` keeps saving its renewals into that item (the
  modification date moves again about an hour later; a record `agy` takes for another process's, by its
  `writer_id`, would stop that), and the account switched away from still works when you switch back to it
  later. A switch started with `agy` running waits and leaves it running, and finishes after you quit
  `agy`. **Refresh Usage** matches `/usage` in `agy`, with no self-update during the read;
  `logs/agy-usage.log` is readable only by you; a read that hangs is asked to end after 60 seconds and stopped 5 seconds later; an account whose
  sign-in Google refused shows **Signed out**. Opening AccountDeck or acting on Antigravity checks
  the installed `agy` version; **More › Diagnostics** shows the remembered version after its next report, or says
  it is not checked yet. An `agy` started through a link counts as running too (T3 Code's agent,
  `agy_acp_server.par`, does not).
  The only file stores looked for are `~/.gemini/antigravity-cli/antigravity-oauth-token` and
  `~/.gemini/jetski-standalone-oauth-token`. Where the Antigravity desktop app or IDE is installed: whether
  a switch changes its account too (Google describes a shared sign-in; AccountDeck's plan says "may").
- **Limit resets** (an account that holds one, and that you mean to use it on): the count and the use-by
  date match Codex's `/usage` or claude.ai → Settings → Usage for the same account. For Claude, read what
  Anthropic answers to AccountDeck: **More › Diagnostics** names how many accounts answered that they are eligible and
  the reasons the others gave; an account answered "claude.ai only" offers no use. Open the sheet and choose
  **Keep It**: nothing is sent (no `resets.use` line in the log). Then one real use on an account that
  needs it, through to the report: the count goes down and the next reading shows the limits refilled. A
  Codex account whose limits are all above 80% left offers no use.
- **Recovery:** with disposable accounts only, interrupt a switch and Recover; a later app change must
  not be overwritten and the encrypted backup must remain. For terminals, Recover then closes the switch
  and the terminals keep the login Claude Code changed.
- **Usage:** compare readings with provider screens; wait for a real reset (Resetting, then Refilled);
  check 429 pauses and outage banners against status pages.
- **Logs:** `~/Library/Application Support/AccountDeck2/logs/accountdeck2.log` must hold no secrets.
- **Update:** update from the previous release with `get.sh`: it names both versions, ends with every
  saved account still there, and `update-backups/` holds a snapshot readable only by you (folder 0700).
  `get.sh --check` exits 0 afterwards.
- **Update prompt** (once a release newer than the installed one is published): within 5 minutes, or at once
  when you open the menu bar menu or the dashboard (or choose **Check Now** in Settings › About), the dashboard
  shows "AccountDeck X is available. You have Y.", the menu bar menu shows **Update to X…**, and one
  notification arrives (it waits for the end of quiet hours). **What's New** opens that release's page in the
  browser; **Skip This Version** hides it until a later version or **Check Now**. **Update…** with no switch
  running: the confirmation, then a Terminal window running `get.sh --version X` that ends with "All N saved
  accounts are still here" (or "The saved account is still here"; on a linked Mac whose sign-in went to another
  Mac meanwhile, followed by "(1 more, whose sign-in is on another Mac, is no longer listed here)"), and the new
  version in Settings › About once you open it again. With **Check for updates automatically** off, the log
  gets no `update.checked` or `update.check_failed` line. While nothing changes, a running copy adds no
  `update.` line to the log.
- **After an update:** `run.py --doctor` exits 0 and Settings › About names the installed build; every
  terminal account reads **Ultra**, **Max** or **Pro** as on claude.ai; an Ultra account without a 5-hour
  limit shows none; nothing shows a codename such as "Iguana necktie".
- **Limit errors:** with a disposable account near its limit, let a terminal session hit it: the terminals
  move within seconds, the switch alert says how fast, and the stopped session is listed until you type
  "continue" in it.
- **Sign-ins that end:** a login ending within a week is in **Sign-ins due** with **Sign In Again…** (and **Renew N…**
  for several at once); signing in on the
  account the terminals use reaches them within seconds (check `/status` after the next message).

## Live checks with two Macs

Each is **not run** until somebody has run it, and says since when and what was seen. They need two Macs, real accounts
and, for the relay, a real Cloudflare account, so the owner runs them, or a maintainer with the owner's yes. Each one that
touches a sign-in is done on the least valuable account, and each live step is asked first.

| Sign-ins on a second Mac | Result |
| --- | --- |
| A Claude Code sign-in borrowed by the other Mac works there, also at its first renewal there. | Dec 15, 2026: yes, with two accounts. The Mac that gets a sign-in renews it as it arrives, so the first renewal is part of the borrow, which took 2 to 3 seconds; a message sent there with each was answered. One of them went back within a second, and the other Mac went on with it. |
| The same for Codex: one message on the other Mac after the first borrow, and its first renewal there. | not run |
| An old session does no harm to a sign-in that moved on: a session on the Main Mac that used the account before runs into its renewal with the used-up login, and the account is then used on the Linked Mac again. Does Claude only refuse the old login, or end the whole sign-in? Afterwards Claude Code on the Main Mac is still signed in to the account it uses. Done with one account before any other is lent. It weighs more now: two ends of a link may try a used-up login once (a Claude Code sign-in that Remove This Mac brings back, and one kept for a move that was forgotten and offered again in a later link), and both are harmless only if trying it can't end the newer sign-in. | not run |
| A session across a switch and across a move keeps answering with the access token it has, and goes on with the login it finds when that ends. | Dec 15, 2026, the first half: a session on the Linked Mac that was open while its own sign-in was put away, across two switches to borrowed accounts, went on answering. The end of its access token: not run. |
| A sign-in that waits a week unused, to be sent or put away, still works. | not run |
| What Claude and OpenAI do when a sign-in appears from a second Mac. | not run |
| A running Claude Code without a login picks up one that is written, and how fast. This decides **Take an account when Claude Code starts here**. | not run |
| Taking the login out of Claude Code: its keychain item keeps its other keys, the next `claude` asks to sign in, `/login` works, MCP servers stay signed in, and no old login comes back, also with a session that was open and quiet meanwhile. | not run |
| The session check sees every Claude Code on both Macs: in a terminal, through the Agent SDK, in the VS Code extension. Claude Desktop's own Code tabs never count. | not run |
| The Mac in use is read without a permission prompt on both Macs, `pmset` tells the laptop from the desktop, both link keychain items are made and read without a prompt, also after a restart with the keychain locked, and `gethostuuid` gives the same value before and after a restart and an update of macOS, and another value on the other Mac. | Dec 15, 2026: no prompt on either Mac; the laptop, the desktop and the one in use were each told rightly. After a restart, and after an update of macOS: not run. |
| What a real Codex leaves in `auth.json` when its renewal is refused, and what AccountDeck shows then. | not run |
| What `codex logout` does to the account's sign-ins on other Macs. | not run |
| What Claude Code's `/logout` does at Claude: whether it ends only the copy on that Mac or the sign-in itself, also on another Mac with the same sign-in, as on a Mac set up from another one (the guide's [Known limits](GUIDE.md#known-limits) mention it there and promise nothing). | not run |
| Whether Claude renews a login that can't read its own profile, such as one made with `claude setup-token`. | not run |
| The menus that the guide's [If a Mac is lost](GUIDE.md#if-a-mac-is-lost) names, on claude.ai and in ChatGPT's settings. | not run |

| The relay, on a real Cloudflare account | Result |
| --- | --- |
| Deployed as [relay/README.md](../relay/README.md) says: before its step 1 `wrangler` refuses to run, after it the address is `https://accountdeck-relay-<16 hex>.<subdomain>.workers.dev`. | Dec 15, 2026: as it says. |
| `tests/test_link_relay.py` against the deployed Worker, its item 21 included: Cloudflare sends the early 401 at once although the announced body never comes. | Dec 15, 2026: passed, but for item 21 as it was then. Cloudflare holds its answer until the whole announced note has come, and closes the connection after 15 seconds without it. Harmless, as the app always sends a note whole; the test sends it there now, and passes. |
| A made-up token of the right shape, for a made-up link, leaves no stored object and no storage. | Dec 15, 2026: ten such requests, each answered 401; nothing more was stored. What stays for good is the name of each deleted link, so that nobody can make it again. |
| The free plan's daily limits that day, that they are the whole account's, and what Cloudflare answers past one (status, Retry-After). | not run |
| The Worker's name shows nowhere public, such as certificate transparency logs. | not run |
| `Uint8Array.fromBase64` and `crypto.subtle.timingSafeEqual` work at the compatibility date in `wrangler.toml`. | Dec 15, 2026: both work; every request's token goes through them. |
| The limit of 240 requests a minute for one Mac holds after the Durable Object was evicted or woke from hibernation, under load from one Mac. | not run |
| A fetch with a full inbox, 34 notes of 256 KiB, fits in one WebSocket message. | not run |
| What Cloudflare keeps about the requests with `observability` off: request logs, analytics, Logpush, with IP addresses and paths, which carry the link's id and the Macs' ids. [SECURITY.md](../SECURITY.md) then says it. | not run |
| A Linked Mac removed while it was off for more than 30 days: what the relay answers it then (401 or 410), and that its notice says "The relay doesn't know this link any more" with the advice to unlink it. | not run |
| What `npx wrangler@4.173.1 delete` leaves of the relay: whether the links and notes its Durable Objects stored are deleted with the Worker. **Remove it** in [relay/README.md](../relay/README.md) then says it. | not run |
| Cloudflare accepts the `exports` entry of `wrangler.toml` and lets AccountDeck's `User-Agent` through; CPU time stays under 10 ms; p50 and p95 of a round trip from both Macs; a waiting request survives hours on the owner's network; after an hour with both Macs waiting the namespace's duration (`durableObjectsPeriodicGroups.activeTime`) is close to none; a request with a token of the wrong shape reaches no Durable Object. | Dec 15, 2026: the entry and the `User-Agent` are accepted. CPU time: p50 1.1 ms, p99 3.6 ms. Round trips: p50 18 ms and p95 39 ms from one Mac, 29 ms and 94 ms from the other. Active time in the first hour, with both Macs waiting all along: 1 to 2 seconds in 15 minutes. Cloudflare counts each wait that a Mac ended itself as an error (`responseStreamDisconnected`), which it isn't. Hours on end, and a token of the wrong shape: not run. |

| On a real screen | Result |
| --- | --- |
| The menu bar menu and its ring images, the window's title, a click on a notification, and the page's colour under the title bar in both themes. So far they were drawn only in made-up pictures, or not at all. | not run |
| On a Mac set to 24-hour time, AccountDeck's own window follows it. | not run |

| Linking two Macs, start to end | Result |
| --- | --- |
| Before the first install over a Mac with 2.3: what it has stored for quiet hours (the key `quiet_hours` in its database's `settings` table). A stored `null` is quiet hours turned off, which 2.3 turned back on at each start and 2.4 keeps off: ask the owner whether that is still wanted. | Dec 15, 2026: nothing on either Mac, before or after, so the usual hours apply. |
| Both Macs on this version, each updated by itself, after `tools/upgrade_test.sh` passed. | Dec 15, 2026: yes, 2.3.0 to 2.4.0 on both; every account, setting and open session as before. |
| The relay on a Cloudflare account that runs nothing else that matters, or on a paid plan; linking set up on the Main Mac; **Ask me here before this Mac uses an account that another Mac added** decided there. | Dec 15, 2026: set up on an account whose other Workers need a small part of the day's requests; the owner decided to have the setting off. |
| The invite joined on the other Mac (in the window, or `run.py --link-join` over SSH), the code typed on the Main Mac. | Dec 15, 2026: yes, with `--link-join` and `--link-confirm`. |
| The review read and confirmed on the other Mac; no terminal session is interrupted on either Mac. | Dec 15, 2026: yes, with `--link-merge`. The sign-ins that no longer worked were dropped, those no session used were put away within a minute, and the one in use two minutes after a switch had replaced it. Codex's wait while Codex is open. No session was interrupted. |
| The first two checks of the first table, then the old session's, with the same Claude Code account, before any other one is lent. | Dec 15, 2026: the first one. Codex's and the old session's: not run. |
| An account goes back by itself after 30 minutes; the Main Mac's terminals switched from the Linked Mac; a limit-reset plan opened and cancelled there; a sign-in added on the Linked Mac waits on the Main Mac, named by its e-mail, until it is accepted, and its alert comes on the Main Mac, also while the Linked Mac is in use. | Dec 15, 2026: the plan of a switch and of a limit reset on the Main Mac opened on the Linked Mac, each in a quarter of a second, and neither was confirmed; a reading asked for there came within half a minute. The rest: not run. |
| After a day: the health report's link checks are clean on both Macs, the relay stays under 20,000 requests a day, and its duration is close to none. | Dec 16, 2026: the link checks were clean on both Macs, on the Main Mac 23 hours after linking and on the Linked Mac 21. The Main Mac's log has two moments in which it could not reach the relay, each over within a minute. Cloudflare counted 20,412 requests that day (UTC), so not under 20,000: the Linked Mac was in use for about 14 hours. By the hour: about 200 with the Linked Mac off or away, about 320 while it slept, 950 to 1,460 while it was in use. From 05:20 UTC on, after the linking and the relay's tests, every request was answered 200, but for 5 that ended on the Mac's side. The Durable Object: 28,205 calls, as Cloudflare counts the end of each held wait as one more, and each held wait as an error (`responseStreamDisconnected`), which it isn't; active for 188 seconds, a duration of 24 GB-s; 9,572 rows written. [The guide](GUIDE.md#what-the-relay-costs) and [relay/README.md](../relay/README.md) say these numbers now. |
| The way back: **Unlink…** on the Linked Mac (what no session uses goes back, as its sheet says), then **Stop Linking…** on the Main Mac; or `install.sh`'s rollback on either Mac. | not run |
| Over a shared folder, the end of a link: what Stop Linking leaves in the folder (the folder `AccountDeck2 Link …` and its files). | not run |
