# The relay

Linked Macs pass each other sealed notes. The relay is the place they leave them: a small program on your own
Cloudflare account. It keeps the latest note from one Mac to another and hands it over the moment that Mac asks for
it. You put it there once, and it then serves every Mac you link.

You need a Cloudflare account (the free plan is enough) and, on the Mac you do this from,
[Node.js](https://nodejs.org) 22.19 or newer. Nothing of this stays running on your Mac.

## Set it up

In Terminal, in this folder (`relay` in AccountDeck's source code):

1. Sign in to Cloudflare. A browser window asks you to allow it.

   ```sh
   npx wrangler@4.173.1 login
   ```

2. Put the relay on your account. The first time, Cloudflare may ask you to choose a name for your `workers.dev`
   addresses.

   ```sh
   npx wrangler@4.173.1 deploy
   ```

   It prints the relay's address, like `https://accountdeck-relay.your-name.workers.dev`.

3. Make the setup token. Only someone who has it can set up linking on your relay. These lines make one, give
   Cloudflare its fingerprint (a SHA-256: the token itself stays with you) and put the token on the clipboard.

   ```sh
   token=$(openssl rand -hex 24)
   printf %s "$token" | shasum -a 256 | cut -d' ' -f1 | npx wrangler@4.173.1 secret put SETUP_TOKEN_SHA256
   printf %s "$token" | pbcopy; unset token
   ```

   Paste it into your password manager. You need it now, and again only if you ever set up linking anew.

4. Open `<the relay's address>/v1/health` in a browser. It says `{"ok":true,"api":1}`.

5. On your Main Mac, open AccountDeck, then Settings › Macs › Add a Mac…, and choose **Your relay**. It asks for
   the relay address and the setup token. The other Macs need neither: their invite says where the relay is.

## Later

- **Update it** when AccountDeck's release notes say so: run `npx wrangler@4.173.1 deploy` again, from the new
  version's `relay` folder. The links, their notes and the setup token stay.
- **Change the setup token:** do step 3 again. Macs that are linked already notice nothing.
- **See what it is doing:** `npx wrangler@4.173.1 tail` shows requests as they come. Cloudflare keeps no log of them.
- **Remove it:** unlink your Macs first, then run `npx wrangler@4.173.1 delete`. Everything it kept is deleted with it.

## What it knows

A note is encrypted and signed by the Mac that sends it, for the one Mac it is meant for. The relay cannot read it, and
a note it changed or made up is thrown away by the Mac that gets it. It does see which Mac leaves a note for which (as
random ids), when, how big it is, and the Macs' internet addresses. It stores no token, only fingerprints. Somebody who
took it over could hold notes back, but not get at a sign-in.

Anyone can reach its address, but without the setup token, an invite or a linked Mac's own token every request is
refused.

## What it costs

Nothing, on the free plan. Two Macs make about 4,000 to 12,000 requests a day; the plan allows 100,000 for all your
Workers together. A Mac spends most of its time waiting for news, and the relay is built so that Cloudflare counts next
to nothing for that. It also limits itself: a note is at most 256 KB, a link has at most 9 Macs and 2 open invites, a
Mac gets at most 240 requests a minute, and a note nobody replaced for 30 days is deleted. Past one of Cloudflare's
daily limits it refuses requests until midnight UTC; the Macs then say that they can't reach it and catch up afterwards.

## For developers

`worker.js` is the whole program and `wrangler.toml` its settings. The API is the same as that of
`accountdeck/link/fake_relay.py`, which the tests use, and one list of checks holds for both: change them together.

To run the list against `worker.js` on this Mac, with no Cloudflare account, start it here with a made-up token:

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
