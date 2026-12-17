# The relay

Linked Macs pass each other sealed notes. The relay is the place they leave them: a small program on your own
Cloudflare account. It keeps the latest note from one Mac to another and hands it over the moment that Mac asks for
it. You put it there once, and it then serves every Mac you link.

You need a Cloudflare account (the free plan is enough, but read [Which account](#which-account) first) and, on the
Mac you do this from, [Node.js](https://nodejs.org) 22.19 or newer. Nothing of this stays running on your Mac.

## Which account

Every request to the relay counts against the Cloudflare account it runs on, also a request it refuses. On the free
plan the daily limits belong to the whole account, not to one Worker: past one, every Worker of the account refuses
requests until midnight UTC. Anybody who finds the relay's address can send it requests. Without a token they get
nothing and change nothing, but some 100,000 of them in a day use up the free plan's day: your Macs then can't reach
the relay until midnight UTC (they catch up afterwards), and every other Worker of that account stops as well.

So put the relay on a Cloudflare account that runs nothing else that matters (a free account of its own is fine), or
on a paid plan. A paid plan doesn't stop at a daily limit, but it bills the requests past what the plan includes,
a stranger's too. The random part in the relay's name (step 1) keeps its address from being guessed: keep the address
to yourself, as you keep the setup token.

## Set it up

In Terminal, in this folder (`relay` in AccountDeck's source code):

1. Give the relay a name of its own. Its address starts with the name, and a random part makes it one that nobody
   can guess. Until it has one, `wrangler` refuses to run here.

   ```sh
   sed -i '' "s/CHOOSE-A-RANDOM-PART/$(openssl rand -hex 8)/" wrangler.toml
   grep -m1 '^name' wrangler.toml
   ```

   Keep the name with the setup token (step 4): you need it again to update the relay.

2. Sign in to Cloudflare. A browser window asks you to allow it.

   ```sh
   npx wrangler@4.173.1 login
   ```

3. Put the relay on your account. The first time, Cloudflare may ask you to choose a name for your `workers.dev`
   addresses.

   ```sh
   npx wrangler@4.173.1 deploy
   ```

   It prints the relay's address, like `https://accountdeck-relay-0123456789abcdef.your-name.workers.dev`.

4. Make the setup token. Only someone who has it can set up linking on your relay. These lines make one, give
   Cloudflare its fingerprint (a SHA-256: the token itself stays with you) and put the token on the clipboard.

   ```sh
   token=$(openssl rand -hex 24)
   printf %s "$token" | shasum -a 256 | cut -d' ' -f1 | npx wrangler@4.173.1 secret put SETUP_TOKEN_SHA256
   printf %s "$token" | pbcopy; unset token
   ```

   Paste it into your password manager. You need it now, and again only if you ever set up linking anew.

5. Open `<the relay's address>/v1/health` in a browser. It says `{"ok":true,"api":1}`.

6. On your Main Mac, open AccountDeck, then Settings › Macs › Add a Mac…, and choose **Your own relay**. It asks for
   the relay address and the setup token. The other Macs need neither: their invite says where the relay is.

## Later

- **Update it** when AccountDeck's release notes say so. In the new version's `relay` folder, give it the name you
  kept, then put it on your account again:

  ```sh
  sed -i '' "s/accountdeck-relay-CHOOSE-A-RANDOM-PART/<the name you kept>/" wrangler.toml
  npx wrangler@4.173.1 deploy
  ```

  The links, their notes and the setup token stay. Under another name it would be a new relay, empty, at another
  address.
- **Change the setup token:** do step 4 again. Macs that are linked already notice nothing.
- **See what it is doing:** `npx wrangler@4.173.1 tail` shows requests as they come. The relay keeps no log of its own
  (it prints one line, without the request, only when a request fails or its secret is missing), and `wrangler.toml`
  turns Workers Logs off. What Cloudflare itself records about requests to your account is Cloudflare's.
- **Remove it:** unlink your Macs first, then run `npx wrangler@4.173.1 delete`. Whether the links and notes it
  stored are deleted with it hasn't been checked yet.
- **A link that stayed:** Stop Linking deletes the link here only if the relay can be reached at that moment. If it
  couldn't, the link stays, and your Main Mac no longer has the key that deletes it: a Mac that was in the link can go
  on writing to the relay, which counts against your daily requests, though no Mac reads it. The setup token can't
  delete a link: the relay takes it only to make one. What you can do is remove the relay as above, so that no Mac
  reaches the link any more; to link Macs again after that, deploy a new one from step 1.

These run in a `relay` folder whose `wrangler.toml` has the relay's name.

## What it knows

A note is encrypted and signed by the Mac that sends it, for the one Mac it is meant for. The relay cannot read it, and
a note it changed or made up is thrown away by the Mac that gets it. It does see when which Mac talks to it, how much,
and from which internet address, and the paths of the requests carry the link's id and the Macs' ids (random ones).
It stores no token, only fingerprints. What Cloudflare itself keeps of the requests, with `observability` off in
`wrangler.toml`, is checked when the relay is set up. Somebody who took it over could hold notes back, but not get at
a sign-in.

Anyone can reach its address, but without the setup token, an invite or a linked Mac's own token every request is
refused.

## What it costs

Nothing, on the free plan, as long as only your Macs use it. Two Macs make under 5,000 requests a day while the Linked
Mac stays off, about 15,000 when it is in use for eight hours and about 20,000 for fourteen (measured in December 2026;
[the guide](../docs/GUIDE.md#what-the-relay-costs) has them by the hour); the plan allows 100,000 for all your Workers
together. A Mac spends most of its time waiting for news, and the relay is built so that Cloudflare counts next to
nothing for that: on the day with 20,000 requests, the part Cloudflare bills by time ran for about three minutes in
all. The relay also limits itself: a note is at most 256 KB, a link has at most 9 Macs and 2 open invites, a Mac gets
at most 240 requests a minute, and a note nobody replaced for 30 days is deleted. Those limits keep one Mac from
crowding a link; they don't keep a day's requests within the free plan, and the requests it refuses count too
([Which account](#which-account)). Past one of Cloudflare's daily limits it refuses requests until midnight UTC; the
Macs then say that they can't reach it and catch up afterwards.

## For developers

`worker.js` is the whole program and `wrangler.toml` its settings. The API is the same as that of
`accountdeck/link/fake_relay.py`, which the tests use, and one list of checks holds for both: change them together.

To run the list against `worker.js` on this Mac, with no Cloudflare account, give it a name (step 1 above, or any
name; don't commit it) and start it here with a made-up token:

```sh
npx wrangler@4.173.1 dev --local --ip 127.0.0.1 --port 8787 \
  --var SETUP_TOKEN_SHA256:$(printf %s made-up | shasum -a 256 | cut -d' ' -f1)
```

and then, from the top folder of the source code (`$PY` is the Python of [CONTRIBUTING.md](../CONTRIBUTING.md)):

```sh
ACCOUNTDECK_RELAY_URL=http://127.0.0.1:8787 ACCOUNTDECK_RELAY_SETUP_TOKEN=made-up \
  "$PY" -E -s -m unittest -v tests.test_link_relay
```

For the relay you deployed, give its address instead, and the real setup token without leaving it in the shell's
history: `read -rs ACCOUNTDECK_RELAY_SETUP_TOKEN; export ACCOUNTDECK_RELAY_SETUP_TOKEN`. The run takes about two
minutes and makes about 20 links of its own, which it deletes again; linked Macs are not disturbed. It cannot check
from outside that notes are deleted after 30 days, that a newer note always gets a higher number even if Cloudflare's
clock steps back, or what the relay answers when it fails inside. AccountDeck's own client it checks only against a
relay on this Mac.
