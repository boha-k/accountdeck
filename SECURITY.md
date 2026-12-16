# Security policy

AccountDeck keeps Claude, Codex and Antigravity sign-ins on your Mac and switches the apps that use them; with
linked Macs it also moves Claude Code and Codex sign-ins between your Macs. A flaw in it can expose a sign-in or
put the wrong account in front of someone's work, so security reports are welcome.

## Supported versions

Only the latest release receives security fixes. Before you report, check whether you have it: the
dashboard's update prompt and **Check Now** in Settings → About say whether a newer release exists, and so does
`bash "$HOME/Library/Application Support/AccountDeck2/app/get.sh" --check`.

## Reporting a vulnerability

Report it privately through GitHub: open the repository's **Security** tab and choose
**Report a vulnerability**
([direct link](https://github.com/boha-k/accountdeck/security/advisories/new)). Never report it in a public
issue, pull request or discussion. If the **Report a vulnerability** button is missing, open an issue (the
bug report form will do) that says only that you have a security report, with no details, and wait to be
contacted.

Please include:

- the AccountDeck version (`run.py --version`) and the macOS version;
- which app is involved: Claude Code, Claude Desktop, Codex or Antigravity (`agy`);
- what you did, what you expected and what happened, as steps someone else can follow;
- the output of `run.py --doctor`, when it helps.

The [guide](docs/GUIDE.md#command-line) shows how to run `run.py` from an installed copy.

### Never include secrets

Never put any of these in a report, an issue or an attachment: tokens, cookies, API keys, the dashboard URL (it
carries a session token after `#token=`), the `vault/` folder, `accounts.sqlite3`, `runtime.json`, an app's
credential files (such as `~/.codex/auth.json`, `~/.claude/.credentials.json` or a sign-in file of `agy`'s under
`~/.gemini/`), Keychain values, `logs/agy-usage.log` (`agy`'s own log, which can name your email address), or a
log you have not read through. With linked Macs also never an invite (it starts `AD2LINK1-`), the relay's setup
token, or your relay's address (anybody who knows it can use up its free plan's daily requests). If the problem
involves a secret, describe its shape (its length, which field it sits in) instead of its value.

Antigravity sign-ins are Google sign-ins with a refresh token. AccountDeck keeps them as it keeps the others,
encrypted in its vault. It moves one whole, only between `agy`'s Keychain item and the vault, writes one to
the item on the standard input of `security`, never in a process argument, and never uses one itself or
sends it anywhere.
`logs/agy-usage.log`, the log `agy` writes during AccountDeck's usage read, is made new for each read and
only you can read it.

AccountDeck checks whether T3 Code's own Antigravity folder exists, to decide whether to show the note
about its separate sign-in. It reads and writes nothing in that folder.

`run.py --doctor` output is safe to share: it holds versions, check results and the names of keys and files,
never a token, a cookie or an email address. It does name your accounts by their labels in AccountDeck and your
Macs by their names, with any email address in them masked; look them over first if they say more than you want to
share. Of a relay it says only that there is one, never its address.

## Linked Macs

With [linked Macs](docs/GUIDE.md#linked-macs) AccountDeck protects your sign-ins, the account list with its
e-mails, plans and readings, and control of what the Main Mac does. It protects them against whoever runs or
reaches the carrier (Cloudflare, the shared folder's host, anyone who learns the relay's address), the network,
someone who sees an invite, and someone with a lost or stolen Linked Mac.

**What the relay or the folder's host sees and can do.** The notes are sealed: it can't read one, forge one or open
a recorded sign-in later, and it never sees an invite, only a value derived from it. It does see when which Mac talks
to it, how much, and, for the relay, from which IP address. The relay's paths carry the link's id and the Macs' ids
(random ones), and so do the folder's names. It also sees how many Macs there are, which slot is written, and hashes
of tokens, and from that rhythm when somebody is looking. What Cloudflare itself keeps of the relay's requests, with
the relay's own logs (`observability`) off, is checked when the relay is set up. The host can drop, delay, replay or
reorder notes, or delete the link. Then linking stops and moves stay unconfirmed, but no sign-in is doubled or lost,
and a request held back for more than about two minutes (over a folder, about twenty) never runs. Without the setup
token nobody can make a link on your relay, and AccountDeck sends that token only to an address whose health check
showed a relay.

**The relay's free plan.** Anybody who knows the relay's address can use up the free plan's daily requests with
nonsense, and those limits belong to the whole Cloudflare account: other Workers on it stop too. Put the relay on
an account of its own, or on a paid plan, and give its name a random part.

**What a Linked Mac in the wrong hands can do.**

- **Act as the Main Mac's own dashboard can**, with the exceptions below. It can switch the Main Mac's terminals,
  Codex, Antigravity and Claude Desktop to any account you accepted; for Claude Desktop that closes and reopens Claude
  there, with the same plan and confirmation as at the Main Mac, so also **Switch Now**, which ends running work. It
  can end a running Codex session there (`stop-consumer`), quit Claude Desktop there (`quit-claude`), choose in
  Recover, and cancel a switch or a job. It can use limit resets, which can't be undone; rename, reorder and remove
  accounts (one removed from another Mac is gone for good); change every shared setting; and put away the Main Mac's
  lines, notices and most alerts. It sees every account's label, e-mail, plan and readings, and the names and folders
  of sessions. Each of these changes leaves a line with that Mac's name in the Main Mac's history; a removal also
  raises an alert there.
- **Use the accounts it holds, and ask for more.** It can use one Claude Code and one Codex sign-in at a time, and by
  giving one back and taking the next, every one the Main Mac can lend, one after another; never a copy of the vault.
  It can keep copies of Codex sign-ins as they pass, because nothing renews a Codex sign-in on its way.
- **Send sign-ins.** An account it brings waits for you at the Main Mac, named by the e-mail its provider gave, and at
  most 16 wait from one Mac. A sign-in it sends for an account the Main Mac has never replaces a working one there,
  unless Claude names it as that account's (a Codex one never does): it is put away instead, and while one that nobody
  named lies put away for an account, the next is refused. Each sign-in it sends for an account the Main Mac has
  leaves a line in the Main Mac's history that says what became of it.
- **Say that it has accounts which the Main Mac never lent it.** Every such claim is told on the Main Mac: a line, the
  alert and a notice. Where the Main Mac has a working sign-in of its own for the account, it puts it away, because
  after a restore of its own the claim can be true; where it has none, the notice says that it has no record of
  lending the account to that Mac. A claim never takes an account from another Mac that holds it by a give on record:
  that Mac keeps it. With three Macs, a claim of an account that no Mac holds can make another Linked Mac's Codex
  sign-in of it go, which costs a Sign In Again. And what a Mac says about an account, such as that its sign-in no
  longer works, counts only if a give on record went to that Mac. Removing the Mac that claimed brings back the Claude
  Code sign-ins the Main Mac put away, though that Mac may have them too; a Codex account asks for a new sign-in. A
  Mac that unlinks itself can claim at most one account of each app in its last word, and a last word that names more
  is believed for none of that app. So the most a Mac in the wrong hands can do by leaving is put away one Claude Code
  and one Codex sign-in on the Main Mac, which is told and costs one Sign In Again each.

**What it can't do.**

- **Put away the five alerts that tell what another Mac did or holds**: that it says it has an account, added one,
  sent a sign-in of another account, removed one, or holds an account and hasn't been heard from for 3 days. Those
  show at the Main Mac whichever Mac is in use, also with the shared alert switch off.
- **Decide what is the Main Mac's own**: it can't accept an account, switch to one that waits, or change the Main
  Mac's own settings (its quiet hours, its notifications, and **Ask me here before this Mac uses an account that
  another Mac added**).
- **Hide what it did.** Each change it makes, each claim, and each sign-in it sends for an account the Main Mac has
  leaves a line with its name in the Main Mac's history, and the five alerts come whatever the history holds. A
  request that changed nothing leaves no line, and one Mac's lines are at most 60 an hour, then "MacBook Pro asked for
  more. The rest isn't listed." The limits of this are below.
- **Send sign-ins without end.** Once more than 64 of the sign-ins it sent have ended on the Main Mac in a day
  without being taken, the rest are turned down until a day has passed, and one line a day says so: "MacBook Pro sent
  many sign-ins today that weren't taken. Until a day has passed, the rest are turned down."
- **Break the Main Mac's pages**: every text and list in a note has a limit.
- **Pass for another Mac by its name.** Names that read as one are one name, and the second gets a number ("MacBook
  Pro 2"): capitals and spaces don't count, Cyrillic and Greek letters that look like Latin ones read as those, capital
  I and small l are one letter, and marks on Latin, Cyrillic and Greek letters are left out. A name that draws nothing
  shows as "Another Mac", and the app's own words ("This Mac", "the Main Mac", "Main Mac") are no Mac's name. A Mac
  that renames itself leaves a line: "MacBook Pro now calls itself Air." A new spelling that reads as the old name
  leaves none. **The limit, said plainly:** look-alike letters of other scripts (Armenian, Cherokee, Lisu, Coptic) are
  not caught, and a name that mixes scripts is not refused.

**Two limits that are not built in 2.4.** Once a Linked Mac has caused 60 history lines in an hour, what it does in
the rest of that hour isn't listed, though the five alerts still come; and the history keeps its newest 500 lines,
which one Mac at that pace fills in about 8 hours. And in two rare cases an account asks for a sign-in although its
sign-in works: one that lay put away because nobody had named it and later came back into use, and a new account
added on a Linked Mac while the Main Mac's renewal of it got no answer.

**A lost or stolen Linked Mac.** Switched off, or locked with FileVault, its keychain is locked and none of the
above applies. Otherwise choose **Remove…** for it on the Main Mac: from then on it gets no deck and no sign-in, no
action runs for it, and the accounts it brought that wait go with it. Its relay token works for up to 30 days more,
only to read that it was removed and to write notes that the Main Mac doesn't act on; those notes make no work for the
other Macs. Over a shared folder, also stop sharing the folder with it: removing it can't take the folder away, and
while it has the folder it can't read the notes there, but it can delete or replace their files, which holds notes
back. Then end its sessions where the providers allow it ([If a Mac is lost](docs/GUIDE.md#if-a-mac-is-lost)), also
for a sign-in that comes back to the Main Mac at the removal: the plan names those too. Claude lists each Claude Code
sign-in in its account settings and ends them one at a time. A Codex sign-in on a Mac that is lost can't be ended from
elsewhere by any control that OpenAI documents.

**A copy of a Mac.** Whoever has a copy of a Mac's disk and can open its login keychain is that Mac, for the link and
for the providers. What AccountDeck does on a Mac set up from another one is for an owner moving to a new Mac; it
doesn't stop somebody who means harm. Against them helps what helps after a theft: **Remove…**, then what the
providers allow.

**No forward secrecy for decks.** Each sign-in travels sealed to a one-time key that is deleted once its move is
over. Decks and the Macs' other notes are sealed to each Mac's lasting key: whoever recorded them at the carrier and
later takes a Mac's keys can open them, with the account list, its e-mails, plans and readings, and the requests
among them.

**Invites and the code.** An invite is a secret for 15 minutes, and whoever copies it can use it up first. What
gives that away is that your new Mac shows no code; the name of the Mac that joined proves nothing, because whoever
joined chose it. Make a new invite then. The code of 8 characters protects each Mac from the other side: the Main Mac
adds only the Mac whose code was typed on it, and the new Mac links only to the Mac its code was typed on. Each half
of the code has 4 characters, so one guess succeeds with a chance of 1 in 1,048,576: to get into the Main Mac, for
each code your new Mac shows; to link your new Mac to somebody else's, for each join, and twice that for somebody who
stands between the two Macs. Five wrong codes end an invite. The code protects neither Mac from somebody who can
read the new Mac's screen and has also swapped the invite.

**What stays.** Secrets are kept only in the keychain item `AccountDeck2 link` and in the vault. The item
`AccountDeck2 link ledger` holds none (ids, public keys, hashes, and which accounts wait for you) and stays after a
link ends. A Mac that left a link keeps its list of past moves for 400 days, with the accounts' ids; its link keys,
the relay's address and its token are gone. It also keeps the sign-ins it had put away, in its vault, until it is
linked again or its data is deleted (`uninstall.sh --delete-data`); nothing reads them meanwhile. After **Unlink…**
the Main Mac's last deck (labels, e-mails, plans) can stay in the Linked Mac's database backups and in free pages of
its database. `uninstall.sh --delete-data` leaves `AccountDeck2 link` and says so; removing that Mac on the Main Mac
makes its keys useless.

**What Stop Linking leaves at the carrier.** Over a relay, Stop Linking deletes the link there only if the relay can be
reached at that moment. If it can't, the link stays, and the Main Mac has forgotten the key that could delete it: a
Mac that was in the link can go on writing to your relay, which counts against your Cloudflare account's daily
requests, though no Mac reads it. [relay/README.md](relay/README.md) says what you can do about such a link. Over a
shared folder, the link's files stay in the folder, and a Mac keeps the folder until you stop sharing it with that
Mac.

## Scope

In scope, for example:

- anything that exposes a saved or live sign-in: to a log, a crash file, the dashboard, another app or the
  network;
- anything that lets another local user, another app or a web page read from or drive the AccountDeck service,
  which should answer only its own dashboard on 127.0.0.1;
- anything that makes AccountDeck switch the wrong account, put back an older or already used login, or lose a
  saved sign-in;
- anything that makes AccountDeck itself send a request to Google or use an Antigravity sign-in;
- with linked Macs: anything that lets two Macs use one sign-in at the same time; that lets the relay, the folder's
  host or the network read a note, forge one, or replay one to any effect; that lets a Linked Mac do more than
  [Linked Macs](#linked-macs) says, or do it without its name in the Main Mac's history; or that links a Mac
  without its code being typed on the other one;
- the installer or `get.sh` running code that is not the published release;
- the update check: anything that makes its request carry more than AccountDeck's version, or lets GitHub's
  answer, or whoever answers in its place, show text in the dashboard, reach a command line, or start an update
  you did not confirm.

Out of scope:

- flaws in Claude, Claude Code, Claude Desktop, Codex, Antigravity or the services behind them; report those to
  Anthropic, OpenAI or Google;
- a Mac that an attacker already controls as your user or as root, and a copy of a Mac's disk together with its
  opened login keychain;
- a relay or a shared folder that drops, delays or deletes notes: linking then stops, and no sign-in is doubled
  or lost. Cloudflare's own limits and outages too;
- reports that need a modified copy of AccountDeck.

## What happens next

You get an answer in the advisory. Once a fix is released, the advisory is published with credit to you, unless
you ask not to be named.
