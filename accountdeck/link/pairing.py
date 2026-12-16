"""Setting up linking, inviting a Mac and joining (SPEC §4.6-4.7), and setting the relay up again (§0A A4).

The steps of §4.7. The Main Mac makes an invite (P1, kept in memory only: a restart cancels it) and registers the relay
member `invite-<id>`. The new Mac commits to its nonce in join step 1 (P2), the Main Mac answers with its own nonce in
welcome step 1 (P3), the new Mac reveals its nonce in join step 2 and shows the code (P4). The owner types it on the
Main Mac (P5: 5 tries, then the invite is burned). On a match the Main Mac adds the peer and sends welcome step 2 with
the proof that it was given the code (P6), the new Mac checks that proof, writes its link data and sends its first ctl
(P7), and that ctl ends the invite's relay member (P8).

What the code rests on, beside the bytes in crypto.py. Its checked part protects the Main Mac; its secret part, which
only the new Mac's screen shows, protects the new Mac. Each is only 20 bits, which stop single guesses but no search:
- Each Mac takes the other's nonce exactly once. The first join note that opens binds the invite to that Mac, its keys
  and its commitment; the first welcome step 1 fixes the Main Mac's nonce; every later one is ignored. Someone between
  the two Macs who could get a second value accepted, after seeing the other side's nonce, could try values on their own
  computer until the checked parts match.
- The new Mac looks at one answer only. A welcome step 2 without the right proof ends the join: whoever sent it was not
  given the code, so the invite was not the Main Mac's.
- A wrong code says nothing about its parts. The checked part depends on the secret part, so not even the Main Mac can
  tell which one was wrong, and it sends nothing.
- Until the new Mac has seen the proof it is not linked. It has sent its two join notes and nothing else, its database
  holds no link, and `service.role` is "standalone": the service then sends nothing and acts on nothing it is sent.

A Mac whose data folder came from another Mac (a copied Mac, §6.11, `Keyring.copied`) can't set up a link or speak as
the Main Mac it was copied from, but it can join one, under a new id like any other. The sign-ins that came along are
put away as it is linked; one that comes to nothing leaves it the copy it was.

Threads: the actions (`setup`, `invite`, `cancel_invite`, `join`, `confirm`, `relay_again`) run on the server's threads,
one at a time; they wait for the carrier and the keychain. `receive`, `on_note`, `tick` and `carrier_failed` are the
link thread's, which never waits for an action (an action may be waiting for that thread to end, in
`LinkService.connect`). `view` may be called from anywhere and never waits for either.

Answers are the `link-*` actions' (contract.ACTIONS); refusals are DeckErrors whose texts are shown as they are.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import hmac
import os
from pathlib import Path
import sqlite3
import threading
import unicodedata

from .. import __version__, diagnostics
from ..alerts import APP_NAMES
from ..config import LOCAL_SETTINGS
from ..core import DeckError, is_frozen
from . import crypto, protocol
from .carrier import CarrierError
from .keyring import RESTORED, KeyringDoc, LedgerDoc, came_along

INVITE_GRACE = 120.0        # the relay keeps the invite's member this much longer than the invite: a code typed in the
#                             last second still gets its welcome to the new Mac
SHOWN_FOR = 600.0           # how long an invite or a join that has ended stays in the state
NAME_MAX = 60               # characters of another Mac's name that are kept

OTHER_OWNER = "Another AccountDeck 2 is managing your sign-ins. Quit it to make changes here."   # = engine.OTHER_OWNER
NOT_MAIN = "Set up linking on this Mac first."
IS_SET_UP = "Linking is already set up on this Mac."
IS_MAIN = "This Mac is the Main Mac. Paste the invite on the Mac you want to link."
IS_LINKED = "This Mac is already linked. Unlink it first."
JOINING = "This Mac is joining another Mac. Cancel that first."
KEYS_GONE = "This Mac’s link keys are missing. Set up linking again."
MOVING = "AccountDeck is still finishing a move. Try again in a minute."
IS_A_COPY = "This AccountDeck was copied from {mac}. Choose Use Them Here first, or link this Mac to your Main Mac."
QUIT_CODEX = "Quit Codex first. It still uses a sign-in that came from {mac}."
SIGNING_OUT = "AccountDeck is still signing {app} out. Try again in a minute."
ANOTHER_MAC = "another Mac"                     # the one a copied Mac came from, when nothing here knows its name
TOO_MANY = f"A Main Mac can have {protocol.MAX_LINKED} Linked Macs. Remove one first."
BAD_CARRIER = "Choose your relay or a shared folder."
BAD_RELAY = "That isn’t a relay address. It looks like https://relay.example.workers.dev, without anything after it."
NO_TOKEN = "Paste the setup token you made when you deployed the relay."
BAD_TOKEN = "The relay didn’t accept this setup token. Check it and the relay address."
BAD_FOLDER = "Choose a folder that exists on this Mac."
NEED_FOLDER = "This invite uses the shared folder “{name}”. Where is it on this Mac?"
WRONG_FOLDER = ("That isn’t the shared folder of this invite: it has no folder named {name}. If it is still syncing, "
                "wait for it and try again.")
NO_INVITE = "No Mac is being linked. Make an invite first."
NO_CODE_YET = ("The other Mac has not answered this invite yet. If it shows a code and this stays so for a minute, the "
               "invite may have been changed on its way: cancel it and make a new one.")
NOT_A_CODE = "The code has 8 characters, like ABCD-EFGH. Type it as the other Mac shows it."
EXPIRED = "This invite has expired. Make a new one on {main}."
BURNED = ("Too many wrong codes. Make a new invite on {main}. If you typed the code as it was shown, the invite was "
          "changed on its way: send the new one another way.")
CLOSED = "{main} closed this invite. Make a new one there."
UNFINISHED = "Linking could not be finished yet. AccountDeck tries again by itself."
NOT_PROVEN = ("This Mac was not linked. The Mac that answered doesn’t know the code shown here, so the invite is not "
              "from your Main Mac. Nothing about your accounts was sent. Make a new invite there and send it another "
              "way.")
MISMATCH = "The answer doesn’t fit the invite, so this Mac was not linked. Make a new invite on {main}."
UPDATE_THIS = "The Main Mac runs a newer AccountDeck. Update AccountDeck on this Mac first."
UPDATE_MAIN = "The Main Mac runs an older AccountDeck. Update AccountDeck there first."
UNREACHABLE = {"relay": "Can’t reach the relay. Check the connection and try again.",
               "folder": "Can’t use the shared folder. Check that it is there and try again."}
CARRIER_BUSY = "The relay is busy. Try again in a minute."
RELAY_FORGOT = "The relay doesn’t know this link any more. Set up the relay again."
RELAY_DELETED = "This link was deleted at the relay. Stop linking, then set it up again."
OLD_INVITES = "The relay still holds two earlier invites. Try again in a few minutes."
CARRIER_ODD = "The relay gave an answer AccountDeck doesn’t expect. Check the relay address and its version."
ONLY_A_RELAY = "This link uses a shared folder, so there is no relay to set up."
THE_MAIN = "the Main Mac"    # until the new Mac has heard its name
INVITE_TEXTS = {"waiting": NO_CODE_YET, "code_needed": None, "expired": EXPIRED, "burned": BURNED}

WAITING = "Waiting for {main}…"
ENTER_CODE = "Enter this code on {main}"
DONE = "Linked. This Mac now shows {main}’s deck."
LINKED_ANEW = "{name} was linked anew. Its earlier entry was removed."
PUT_AWAY = "The sign-ins that came from {mac} were put away."


class _Joiner:
    """The Mac that took the invite, as its first join note said. Its id, keys and commitment go into the code, and all
    the rest is signed with one of those keys. `base`: how payloads to it start."""

    def __init__(self, header, payload, base, *, join_key, welcome_key):
        self.mac, self.seq, self.base = header.sender, header.seq, base
        self.name, self.app = clean_name(payload["name"]), clean_name(payload["app"], "?")
        self.x25519, self.ed25519 = _unb64(payload["x25519"]), _unb64(payload["ed25519"])
        self.pv, self.token_sha256, self.commit = payload["pv_range"], payload["token_sha256"], payload["commit"]
        self.join_key, self.welcome_key = join_key, welcome_key     # what opens its notes; what seals ours to it
        self.nonce_main = os.urandom(32)
        self.seen = None            # what the code is made from (`_seen`), once it has shown its nonce


class _Invited:
    """An invite of this Main Mac, from P1 until its relay member is gone (P8)."""

    def __init__(self, invite, identity):
        self.invite, self.identity = invite, identity
        self.joiner, self.tries_left, self.burned = None, protocol.CODE_TRIES, False
        self.owed = None            # the welcome payload not delivered yet
        self.member_gone = False    # its relay member was taken away (or will end by itself)

    @property
    def member(self):
        return f"invite-{self.invite.invite_id}"

    def state(self, now):
        if self.burned:
            return "burned"
        if now >= self.invite.expires:
            return "expired"
        return "waiting" if self.joiner is None or self.joiner.seen is None else "code_needed"

    def note(self, seq, payload):
        return crypto.seal_note(self.identity, self.joiner.welcome_key, group=self.invite.group, seq=seq,
                                recipient=self.joiner.mac, slot=protocol.SLOT_NUMBERS["welcome"], payload=payload)


class _Joining:
    """A join under way on the new Mac, from P2 until this Mac is linked (P7) or the join ended. `base`: how its
    payloads start."""

    def __init__(self, invite, identity, base, *, settings, relay_token):
        self.invite, self.identity, self.base = invite, identity, base
        self.settings, self.relay_token = settings, relay_token
        self.join_key = crypto.join_key(invite, identity.mac)
        self.welcome_key = crypto.direction_key(identity, invite.main_x25519, group=invite.group,
                                                sender=invite.main_mac, recipient=identity.mac)
        self.nonce, self.nonce_main = os.urandom(32), None
        self.commit = crypto.commitment(self.nonce)
        self.seq, self.main, self.carrier = -1, None, None
        self.code, self.shown = None, False
        self.proof = None           # what the answer must carry: from the code on, until one answer was looked at
        self.owed = None            # the join payload not delivered yet
        self.welcome = None         # welcome step 2: the Main Mac added this one, what is left is ours (P7)
        self.copied_from = None     # on a copied Mac: the name of the Mac it came from
        self.put_away = False       # ... and whether the link put any of its sign-ins away
        self.stale = []             # accounts whose old sign-in has to go, once the link is written
        self.state, self.text, self.ended = "waiting", None, None

    def note(self, seq, payload):
        return crypto.seal_note(self.identity, self.join_key, group=self.invite.group, seq=seq, payload=payload,
                                recipient=self.invite.main_mac, slot=protocol.SLOT_NUMBERS["join"])


class Pairing:
    """The pairing side of one LinkService; what it may use there is listed on LinkService. It seals its own join and
    welcome notes (with `service.next_seq()`) and puts them itself: on the Main Mac through `service.carrier`, on the
    new Mac through the carrier it opens as the invite's member and hands to `service.connect`. The service's link
    thread fetches, and gives each join and welcome note to `receive`. Neither side has a peer row for the other before
    P6 and P7, so the seq check of these notes is here, in memory, until the row exists."""

    def __init__(self, service):
        self.service = service
        self._acting = threading.Lock()     # one action at a time, with its waits for the carrier and the keychain
        self._lock = threading.Lock()       # the fields below; held for moments only, never while calling anything else
        self._invited = None                # the Main Mac's open invite
        self._closing = []                  # _Invited whose Mac is linked, its first ctl not heard yet
        self._joining = None                # the new Mac's join
        self.welcomed = None                # {"settings", "return_minutes"} of the Main Mac that just linked this one,
        #                                     for the service until the first deck

    # ---- the Main Mac's actions ----
    def setup(self, carrier: dict, setup_token: str | None) -> dict:
        """link-setup on the Main Mac. `carrier` is {"kind": "relay", "url": "https://<host>"} or {"kind": "folder",
        "path": <abs path>}; `setup_token` (relay only) creates the group with POST /v1/groups and is never stored.
        Makes this Mac's identity and keychain items, writes link_meta (role "main"). Answers {}. What fails is undone:
        the Mac is then not linked; its ledger item stays, as after every link."""
        service, store = self.service, self.service.store
        with self._acting:
            self._may_link(joining=False)
            self._no_join()
            with self._lock:
                self._joining = None
            settings, setup_token = _chosen_carrier(carrier), str(setup_token or "").strip()
            if settings["kind"] == "relay" and not setup_token:
                raise DeckError(NO_TOKEN)
            identity, group = crypto.new_identity(), os.urandom(16).hex()
            token = os.urandom(crypto.KEY_SIZE) if settings["kind"] == "relay" else None
            undo = [service.keyring.delete]
            try:
                # The secrets first, then the database, then the ledger item: a crash in between never looks like a
                # data folder put back from a copy (keyring.py).
                service.keyring.save(KeyringDoc.of(identity, relay_token=token, group=group, role="main",
                                                   carrier=settings))
                link = service.open_carrier(settings, group=group, member=identity.mac, token=token)
                undo.append(link.close)
                link.create_group(setup_token)
                undo.append(link.delete_group)
                before, epochs = self._before_link()
                with store.transaction():
                    stale = self._start_link(before, epochs, group=group, role="main", identity=identity,
                                             main=identity.mac, carrier=settings)
                # `forget` runs first and does it all, unless the keychain is locked.
                undo += [store.forget_link, lambda: service.keyring.forget(store)]
                service.moves.after_forget()
                service.raise_ledger()
                self._clear(stale)
            except BaseException as error:
                for step in reversed(undo):
                    _try(step, "link.setup_undo")
                if isinstance(error, CarrierError):
                    raise _refusal(error, settings["kind"], auth=BAD_TOKEN) from None
                raise
            service.connect(link)
        _log("setup")
        service.engine.bump()
        return {}

    def invite(self) -> dict:
        """link-invite: {"text": <the invite, a secret: only in this answer>, "expires_at": <unix>}. Refused when
        linking is not set up, this Mac does not own the sign-ins (read-only) or it has MAX_LINKED Linked Macs. A new
        invite replaces the open one."""
        service = self.service
        with self._acting:
            identity, carrier = self._main()
            if len(service.store.peers()) >= protocol.MAX_LINKED:
                raise DeckError(TOO_MANY)
            with self._lock:
                # The relay holds two invite members at most: the new one, and one Mac still on its way in.
                old, self._closing = self._closing[:-1], self._closing[-1:]
                old += [self._invited] if self._invited is not None else []
                self._invited = None
            for invited in old:
                self._drop_member(invited)
            settings, group = service.store.meta("carrier"), service.store.meta("group")
            expires = float(int(service.engine.clock()) + protocol.INVITE_TTL)
            place = ({"kind": "relay", "url": settings["url"]} if settings["kind"] == "relay"
                     else {"kind": "folder", "name": crypto.link_folder(group)})
            invited = _Invited(crypto.Invite(group, os.urandom(8).hex(), os.urandom(32), identity.mac,
                                             identity.x25519_public, identity.ed25519_public, expires,
                                             (protocol.PV_MIN, protocol.PV_MAX), place), identity)
            try:
                carrier.add_member(invited.member, _sha256(crypto.invite_relay_token(invited.invite)), invite=True,
                                   ttl=protocol.INVITE_TTL + INVITE_GRACE)
            except CarrierError as error:
                raise _refusal(error, carrier.kind, conflict=OLD_INVITES) from None
            with self._lock:
                self._invited = invited
        _log("invite")
        service.engine.bump()
        return {"text": crypto.encode_invite(invited.invite), "expires_at": expires}

    def cancel_invite(self) -> None:
        """link-invite-cancel: forgets the open invite and deletes its relay member. On a new Mac it ends the join under
        way, or puts away what is left of one that ended, and the keys made for it go."""
        with self._acting:
            with self._lock:
                invited, self._invited = self._invited, None
                joining = self._joining
            if invited is not None:
                self._drop_member(invited)
            if joining is not None:
                if joining.ended is None and self._written(joining):
                    raise DeckError(IS_LINKED)      # P7 has begun: this is a link now, and ends by Unlink
                with self._lock:
                    self._joining = None
                if joining.ended is None:
                    self.service.connect(None)
                    # P7 may have put the group into the secrets item already: no link was written with it.
                    self._drop_keys(joining, group=joining.invite.group)
        _log("cancelled")
        self.service.engine.bump()

    def confirm(self, code: str) -> dict:
        """link-confirm on the Main Mac with the code typed: on a match the new Mac becomes a peer. Answers {"ok": bool,
        "tries_left": int}, the same whichever part of a code was wrong. Something that is no code at all uses no try.
        When the code was right but the keychain or the relay failed, this raises and the same code can be typed
        again."""
        service = self.service
        with self._acting:
            _identity, carrier = self._main()
            now, typed = service.engine.clock(), crypto.normalize_code(code)
            typed, secret = f"{typed[:4]}-{typed[4:]}", typed[4:]
            with self._lock:
                invited = self._invited
                state = None if invited is None else invited.state(now)
                if state == "code_needed":
                    if protocol.CODE.fullmatch(typed) is None:
                        raise DeckError(NOT_A_CODE)
                    right = hmac.compare_digest(typed, crypto.pairing_code(**invited.joiner.seen, secret=secret))
                    if not right:
                        invited.tries_left -= 1
                        invited.burned = invited.tries_left <= 0
            if state != "code_needed":
                raise DeckError(NO_INVITE if state is None else INVITE_TEXTS[state].format(main=service.name()))
            if right:
                self._link(invited, carrier, secret)
            elif invited.burned:
                self._drop_member(invited)
        _log("linked" if right else "burned" if invited.burned else "wrong_code", invited.joiner.mac,
             tries=invited.tries_left)
        service.engine.bump()
        return {"ok": right, "tries_left": invited.tries_left}

    def _link(self, invited, carrier, secret):
        """P6: the new Mac becomes a peer. Each step can run again, so a confirm cut short is simply typed again.
        Nothing is sent before the keychain knows of the peer (§0A A2): a data folder put back later still has it."""
        service, store, joiner = self.service, self.service.store, invited.joiner
        identity, prefs = invited.identity, service.engine.prefs
        welcome = {**joiner.base, "step": 2, "otk": service.moves.receive_key(),
                   "proof": _b64(crypto.pairing_proof(identity, joiner.x25519, **joiner.seen, secret=secret)),
                   "main": {"mac": identity.mac, "name": service.name(), "x25519": _b64(identity.x25519_public),
                            "ed25519": _b64(identity.ed25519_public), "pv_range": [protocol.PV_MIN, protocol.PV_MAX],
                            "app": __version__},
                   "settings": {key: value for key, value in prefs.public().items() if key not in LOCAL_SETTINGS},
                   "return_minutes": prefs.get("link_return_minutes")}
        # This Mac may have been here before under another id: added by us, but the welcome never got to it. A peer that
        # has sent no ctl cannot have been lent anything; all it does is take a place and look like a second Mac.
        peers = [peer for peer in store.peers() if peer["mac"] != joiner.mac]
        earlier = [peer["mac"] for peer in peers
                   if same_name(own_name(peer), joiner.name) and "ctl" not in peer["seq_in"]]
        # Two Macs of one name can't be told apart on any page: the one that comes last gets a number (§0A A18, S7).
        # One name is what reads as one, whatever letters it is written in (same_name, §0A A34 point 6).
        name = numbered(joiner.name, [service.name(), *(peer["name"] for peer in peers if peer["mac"] not in earlier)])
        try:
            self._let_in(joiner, carrier)
        except CarrierError as error:
            raise _refusal(error, carrier.kind) from None
        gone = {mac for mac in earlier if _try(lambda mac=mac: carrier.remove_member(mac), "link.pair_earlier")}
        since = service.next_seq()      # another Mac that echoes a higher number was there after this one joined (§7.4)
        with store.transaction():
            for mac in earlier:
                store.remove_peer(mac)
                if mac in gone:
                    self._note(mac, gone=service.engine.clock())
            store.add_peer(joiner.mac, name=name, role="linked", x25519=joiner.x25519, ed25519=joiner.ed25519,
                           pv_min=joiner.pv[0], pv_max=joiner.pv[1], app=joiner.app)
            self._note(joiner.mac, token_sha256=joiner.token_sha256, since=since, own_name=joiner.name)
            store.accept_seq(joiner.mac, "join", joiner.seq)
        if earlier:                     # now: should the next step fail, the next try finds no earlier entry any more
            service.engine.store.event("link", LINKED_ANEW.format(name=name))
        service.raise_ledger()
        service.send_soon()             # so that the others answer
        with self._lock:
            invited.owed, self._invited = welcome, None
            self._closing.append(invited)
        for mac in earlier:
            for one in self._take_closing(mac):
                self._drop_member(one)
        self._deliver(invited)
        service.engine.store.event("link", f"Linked {name}.")

    def _let_in(self, joiner, carrier):
        """The new Mac's relay member. The relay has room for a full link and no more, and a removed Mac keeps its
        place until it has heard that it was removed (§6.9 M4). When there is no place left, the one that was removed
        longest ago gives its up, as it has had the most time to hear it."""
        store = self.service.store
        removed = sorted((peer["removed"], peer["mac"]) for peer in store.peers(removed=True)
                         if peer["removed"] is not None and "gone" not in peer["info"])
        while True:
            try:
                carrier.add_member(joiner.mac, joiner.token_sha256, invite=False, ttl=None)
                return
            except CarrierError as error:
                if error.status != 409 or not removed:
                    raise
            _when, mac = removed.pop(0)
            carrier.remove_member(mac)
            self._note(mac, gone=self.service.engine.clock())

    def relay_again(self, setup_token: str) -> dict:
        """link-relay-again (§0A A4): makes the same link again at a relay that lost it, from what the keychain holds:
        the group, this Mac's relay token and every Linked Mac's token hash. The Linked Macs need nothing new. Answers
        {"missing": [names]}: Macs whose hash is not known, which must be linked again."""
        service, setup_token = self.service, str(setup_token or "").strip()
        with self._acting:
            identity, _carrier = self._main(connected=False)
            doc, ledger = service.keyring.load(), service.keyring.load_ledger()
            if doc.carrier["kind"] != "relay":
                raise DeckError(ONLY_A_RELAY, "unsupported")
            if not setup_token:
                raise DeckError(NO_TOKEN)
            peers, refused = ledger.peers if ledger is not None else {}, BAD_TOKEN
            link = service.open_carrier(doc.carrier, group=doc.group, member=identity.mac, token=doc.relay_token)
            try:
                try:
                    link.create_group(setup_token)
                    with self._lock:
                        self._invited, self._closing = None, []     # this relay never heard of their members
                except CarrierError as error:
                    if error.status != 409:
                        raise
                    # The token was right, and the relay has this link, perhaps not every Mac of it, or had it. A call
                    # only its Main Mac may make, about nobody, tells which, also when there is no Mac to let in.
                    refused = CARRIER_ODD
                    link.remove_member(f"invite-{os.urandom(8).hex()}")
                for mac, peer in peers.items():
                    if peer.token_sha256:
                        link.add_member(mac, peer.token_sha256, invite=False, ttl=None)
            except BaseException as error:
                _try(link.close, "link.relay_again_undo")
                if isinstance(error, CarrierError):
                    raise _refusal(error, "relay", auth=RELAY_DELETED if error.kind == "gone" else refused) from None
                raise
            service.connect(link)
        missing = [peer.name for peer in peers.values() if not peer.token_sha256]
        service.send_soon()
        _log("relay_again", macs=len(peers), missing=len(missing))
        service.engine.bump()
        return {"missing": missing}

    # ---- the new Mac's action ----
    def join(self, text: str, *, folder: str | None = None) -> dict:
        """link-join on the new Mac with the pasted invite: checks it, makes this Mac's identity and relay token, sends
        join step 1. Answers {"state": "waiting"}; the code follows in the state's `link.join`. `folder` is where the
        shared folder is on this Mac: an invite for the folder carrier holds only its name, so it is refused (code
        "not_found") without it, and when the folder given is not the one the invite means. The same invite again, while
        its join is under way, changes nothing: the Main Mac takes one join, so a second one would never get a code."""
        service = self.service
        with self._acting:
            self._may_link(joining=True)
            invite = crypto.decode_invite(text, now=service.engine.clock())
            with self._lock:
                if self._joining is not None and self._joining.ended is None and self._joining.invite == invite:
                    return {"state": "waiting"}
            if protocol.common_version((protocol.PV_MIN, protocol.PV_MAX), invite.pv) is None:
                raise DeckError(UPDATE_THIS if invite.pv[0] > protocol.PV_MAX else UPDATE_MAIN, "unsupported")
            settings = dict(invite.carrier) if invite.carrier["kind"] == "relay" else _joined_folder(invite, folder)
            # New keys every time, also after a join that came to nothing: the Main Mac may have added the Mac id of
            # that one and removed it since, and a removed id stays removed.
            identity = crypto.new_identity()
            joining = _Joining(invite, identity, self._base(identity, invite.pv), settings=settings,
                               relay_token=os.urandom(crypto.KEY_SIZE) if settings["kind"] == "relay" else None)
            joining.copied_from = self._copied_from()
            with self._lock:
                old, self._joining = self._joining, None
            if old is not None and old.ended is None:
                service.connect(None)
            service.keyring.save(KeyringDoc.of(identity, relay_token=joining.relay_token))
            try:
                joining.carrier = service.open_carrier(
                    settings, group=invite.group, member=f"invite-{invite.invite_id}",
                    token=crypto.invite_relay_token(invite) if settings["kind"] == "relay" else None)
                payload = {**joining.base, "step": 1, "x25519": _b64(identity.x25519_public),
                           "ed25519": _b64(identity.ed25519_public), "commit": joining.commit,
                           # A folder has no tokens, but the note always names a hash: one of nothing anybody holds.
                           "token_sha256": _sha256(joining.relay_token or os.urandom(crypto.KEY_SIZE)),
                           "pv_range": [protocol.PV_MIN, protocol.PV_MAX]}
                joining.carrier.put(invite.main_mac, "join", joining.note(service.next_seq(), payload))
            except BaseException as error:
                if joining.carrier is not None:
                    _try(joining.carrier.close, "link.join_undo")
                self._drop_keys(joining)
                if isinstance(error, CarrierError):
                    raise _refusal(error, settings["kind"], auth=CLOSED.format(main=_capital(THE_MAIN))) from None
                raise
            with self._lock:
                self._joining = joining
            service.connect(joining.carrier)
        _log("join1", identity.mac)
        service.engine.bump()
        return {"state": "waiting"}

    @contextmanager
    def no_join(self):
        """`with pairing.no_join():` around Use Them Here on a copied Mac (§6.11): refused while this Mac is joining
        another one, and no join begins meanwhile."""
        with self._acting:
            self._no_join()
            yield

    def _no_join(self):
        with self._lock:
            if self._joining is not None and self._joining.ended is None:
                raise DeckError(JOINING, "busy")

    # ---- the state ----
    def view(self, now: float) -> dict:
        """{"invite": ..., "join": ...}: the state's `link.invite` (Main Mac) and `link.join` (new Mac), each in the
        shape of §8.1 or None. Never the invite itself."""
        invite, join, role = None, None, self.service.role
        with self._lock:
            invited, joining = self._invited, self._joining
            if invited is not None and role == "main":
                invite = {"state": invited.state(now), "text": None, "expires_at": invited.invite.expires,
                          "tries_left": invited.tries_left, "joiner": invited.joiner and invited.joiner.name}
            if joining is not None and (joining.state != "done" or role == "linked"):       # "done" ends with an Unlink
                code = joining.code if joining.shown and joining.state == "waiting" and joining.text is None and (
                    now < joining.invite.expires) else None
                join = {"state": "show_code" if code else joining.state, "code": code, "main": joining.main,
                        "text": joining.text or (ENTER_CODE if code else WAITING).format(main=joining.main or THE_MAIN)}
        if invite is not None and INVITE_TEXTS[invite["state"]] is not None:
            invite["text"] = INVITE_TEXTS[invite["state"]].format(main=self.service.name())
        return {"invite": invite, "join": join}

    # ---- the link thread ----
    def receive(self, header, note: bytes) -> bool:
        """A fetched join or welcome note with this crypto.NoteHeader: opened with `keys`, its signature and payload
        checked, then acted on (`on_note`). False when nothing here waits for it. LinkCryptoError or ProtocolError when
        it does not open or check: the caller logs the reason and drops it. The carrier's own sender of a join note is
        "invite-<id>", not the new Mac's id, which only the note's header has."""
        found = self.keys(header)
        if found is None:
            return False
        key, verify_key = found
        header, payload = crypto.open_note(note, key=key, verify_key=verify_key)
        protocol.check(protocol.SLOT_NAMES[header.slot], payload)
        if verify_key is None:              # join step 1: signed with the key it brings
            if payload["step"] != 1:
                return False
            crypto.open_note(note, key=key, verify_key=_unb64(payload["ed25519"]))
        self.on_note(header, payload)
        return True

    def keys(self, header) -> tuple[bytes, bytes | None] | None:
        """(key, verify_key) for crypto.open_note on a join or welcome note with this crypto.NoteHeader, or None when
        no pairing here expects it (the note is dropped). `verify_key` is None only for join step 1, whose signing key
        is in its payload."""
        slot, now = protocol.SLOT_NAMES.get(header.slot), self.service.engine.clock()
        with self._lock:
            invited, joining = self._invited, self._joining
            if slot == "join" and invited is not None and invited.state(now) == "waiting" and (
                    (header.group, header.recipient) == (invited.invite.group, invited.invite.main_mac)):
                if invited.joiner is None:
                    return crypto.join_key(invited.invite, header.sender), None
                if header.sender == invited.joiner.mac:
                    return invited.joiner.join_key, invited.joiner.ed25519
            if slot == "welcome" and joining is not None and joining.ended is None and (
                    (header.group, header.sender, header.recipient) == (joining.invite.group, joining.invite.main_mac,
                                                                        joining.identity.mac)):
                return joining.welcome_key, joining.invite.main_ed25519
        return None

    def on_note(self, header, payload: dict) -> None:
        """A join (Main Mac) or welcome (new Mac) note, opened and checked against protocol.JOIN or protocol.WELCOME;
        `header` is the crypto.NoteHeader. The Main Mac's service hands it every accepted ctl too: the first from a Mac
        just linked ends its invite's relay member (P8)."""
        slot = protocol.SLOT_NAMES[header.slot]
        if slot == "join":
            self._on_join(header, payload)
        elif slot == "welcome":
            self._on_welcome(header, payload)
        elif slot == "ctl":
            for invited in self._take_closing(header.sender):
                self._drop_member(invited)

    def _on_join(self, header, payload):
        """P3 and P5 on the Main Mac."""
        now = self.service.engine.clock()
        if payload["step"] == 1:
            joiner = self._joiner(header, payload)
            with self._lock:
                invited = self._invited
                if joiner is None or invited is None or invited.joiner is not None or invited.state(now) != "waiting":
                    return                  # the first one binds the invite, for good
                invited.joiner = joiner
                invited.owed = {**joiner.base, "step": 1, "nonce": _b64(joiner.nonce_main)}
            self._deliver(invited)
        else:
            nonce = _unb64(payload["nonce"])
            with self._lock:
                invited = self._invited
                joiner = None if invited is None else invited.joiner
                if joiner is None or invited.state(now) != "waiting" or header.sender != joiner.mac or (
                        header.seq <= joiner.seq):
                    return
                joiner.seq, invited.owed = header.seq, None     # it has our nonce, whatever the carrier said of it
                if hmac.compare_digest(crypto.commitment(nonce), joiner.commit):
                    joiner.seen = _seen(invited.invite, joiner.mac, joiner.x25519, joiner.ed25519, joiner.commit,
                                        nonce_new=nonce, nonce_main=joiner.nonce_main)
                else:                       # not what it committed to: this invite proves nothing any more
                    invited.burned = True
            if invited.burned:
                self._drop_member(invited)
        _log("burned" if invited.burned else f"join{payload['step']}", header.sender)
        self.service.engine.bump()

    def _joiner(self, header, payload):
        """The Mac behind a join step 1, or None when it can't be linked: then the invite stays open for the right one.
        Each join comes with a new Mac id, so a known one, removed or not, is somebody else's."""
        with self._lock:
            invited = self._invited
        if invited is None or payload["mac"] != header.sender or header.sender == invited.invite.main_mac or (
                protocol.common_version((protocol.PV_MIN, protocol.PV_MAX), payload["pv_range"]) is None) or (
                self.service.store.peer(header.sender) is not None):
            return None
        try:
            welcome_key = crypto.direction_key(invited.identity, _unb64(payload["x25519"]), group=invited.invite.group,
                                               sender=invited.invite.main_mac, recipient=header.sender)
        except crypto.LinkCryptoError:
            return None
        return _Joiner(header, payload, self._base(invited.identity, payload["pv_range"]), welcome_key=welcome_key,
                       join_key=crypto.join_key(invited.invite, header.sender))

    def _on_welcome(self, header, payload):
        """P4 and, with step 2, P7 on the new Mac."""
        with self._lock:
            joining = self._joining
            if joining is None or joining.ended is not None or header.seq <= joining.seq or (
                    payload["mac"] != joining.invite.main_mac):
                return
            if payload["step"] == 1:
                if joining.nonce_main is not None:
                    return                  # the first one counts, for good
                identity = joining.identity
                joining.seq, joining.main = header.seq, clean_name(payload["name"])
                joining.nonce_main = _unb64(payload["nonce"])
                seen = _seen(joining.invite, identity.mac, identity.x25519_public, identity.ed25519_public,
                             joining.commit, nonce_new=joining.nonce, nonce_main=joining.nonce_main)
                secret = crypto.new_code_secret()       # never sent, and from here on only inside these two
                joining.code = crypto.pairing_code(**seen, secret=secret)
                joining.proof = crypto.pairing_proof(identity, joining.invite.main_x25519, **seen, secret=secret)
                joining.owed = {**joining.base, "step": 2, "nonce": _b64(joining.nonce)}
            else:
                proof, joining.proof = joining.proof, None
                if proof is None:
                    return                  # there is no code yet, or the one answer has been looked at
                joining.seq = header.seq
                main, invite = payload["main"], joining.invite
                proven = _proves(payload, proof)        # before anything else in the answer counts
                fits = (main["mac"], _unb64(main["x25519"]), _unb64(main["ed25519"])) == (
                    invite.main_mac, invite.main_x25519, invite.main_ed25519)
                if proven and fits:
                    joining.welcome = payload
        if payload["step"] == 1:
            self._deliver(joining)
            _log("join2", joining.identity.mac)
        elif not proven:
            self._end(joining, NOT_PROVEN, "not_proven")
        elif not fits:
            self._end(joining, MISMATCH)
        else:
            self._finish(joining)
        self.service.engine.bump()

    def tick(self, now: float) -> None:
        """The link thread calls this on each of its turns, also after a failed fetch: sends what a carrier or keychain
        error held back, ends what has expired, finishes a join that could not be finished yet. It may wait for the
        carrier, so the engine's own tick must not call it."""
        with self._lock:
            invited, joining = self._invited, self._joining
            closing = list(self._closing)
        if invited is not None:
            if invited.state(now) in ("expired", "burned"):
                self._drop_member(invited)
            else:
                self._deliver(invited)
            if now >= invited.invite.expires + SHOWN_FOR:
                with self._lock:
                    if self._invited is invited:
                        self._invited = None
        for linked in closing:
            self._deliver(linked)
            if now >= linked.invite.expires + INVITE_GRACE:         # its relay member has ended by itself
                self._take_closing(linked.joiner.mac)
        if joining is None:
            return
        if joining.ended is not None:
            if now >= joining.ended + SHOWN_FOR:
                with self._lock:
                    if self._joining is joining:
                        self._joining = None
        elif joining.welcome is not None:
            self._finish(joining)
        elif now >= joining.invite.expires + INVITE_GRACE:
            self._end(joining, EXPIRED)
        else:
            self._deliver(joining)

    def carrier_failed(self, error: CarrierError) -> bool:
        """The link thread's fetch failed. True when that ended a join: the relay no longer knows the invite's member,
        so the Main Mac closed the invite (cancelled, or burned by wrong codes). A join is not a link yet; a Mac that is
        linked keeps everything on such an error (§0A A4)."""
        with self._lock:
            joining = self._joining
            if joining is None or joining.ended is not None or joining.welcome is not None or (
                    error.kind not in ("auth", "gone")):
                return False
        self._end(joining, EXPIRED if self.service.engine.clock() >= joining.invite.expires else CLOSED)
        return True

    # ---- P7 ----
    def _finish(self, joining):
        """P7: this Mac is linked. The Main Mac has added it, so this must end well: what fails now (a locked keychain,
        a full disk) shows its reason and is tried again by `tick`. The order is one that a crash never makes look like
        a data folder put back (keyring.py): the secrets, the database, the ledger item. The database's step runs once:
        a second time it would take the new link for an earlier one. On a copied Mac what came along goes into
        `link-retired` records before the database says so, and out of the accounts after the ledger item does (§6.11,
        J1 to J3); a start does the last step if it was cut short."""
        if not self._acting.acquire(blocking=False):
            return                          # an action runs: the next tick
        service, store, invite, identity = self.service, self.service.store, joining.invite, joining.identity
        try:
            with self._lock:
                if self._joining is not joining or joining.ended is not None:
                    return                  # cancelled meanwhile
            main = joining.welcome["main"]
            name = clean_name(main["name"])
            try:
                service.keyring.save(KeyringDoc.of(identity, relay_token=joining.relay_token, group=invite.group,
                                                   role="linked", carrier=joining.settings))
                copied = joining.copied_from is not None
                if not self._written(joining):
                    joining.put_away = copied and any(map(came_along, service.engine.store.accounts()))
                    before, epochs = self._before_link(copied=copied)
                    away = service.moves.copy_away() if copied else None
                    with store.transaction():
                        joining.stale = self._start_link(before, epochs, away, group=invite.group, role="linked",
                                                         identity=identity, main=invite.main_mac,
                                                         carrier=joining.settings)
                        store.add_peer(invite.main_mac, name=name, role="main", app=clean_name(main["app"], "?"),
                                       x25519=invite.main_x25519, ed25519=invite.main_ed25519,
                                       pv_min=main["pv_range"][0], pv_max=main["pv_range"][1])
                        store.update_peer(invite.main_mac, otk=joining.welcome["otk"], heard=service.engine.clock())
                        store.accept_seq(invite.main_mac, "welcome", joining.seq)
                if not copied:                  # J3 deletes what the copied link left, all of it
                    service.moves.after_forget()
                service.raise_ledger()
                self._clear(joining.stale)
                if copied:
                    service.moves.copy_gone()
                carrier = service.open_carrier(joining.settings, group=invite.group, member=identity.mac,
                                               token=joining.relay_token)
            except (DeckError, CarrierError, OSError, sqlite3.Error) as error:
                diagnostics.log_exception("link.pair_unfinished", error)
                with self._lock:
                    joining.text = str(error) if isinstance(error, DeckError) else UNFINISHED
                return
            self.welcomed = {key: joining.welcome[key] for key in ("settings", "return_minutes")}
            service.connect(carrier)        # this Mac is itself now, no longer the invite's member
            with self._lock:
                joining.state, joining.text = "done", DONE.format(main=name)
                joining.ended = service.engine.clock()
        finally:
            self._acting.release()
        service.send_soon()                 # the first ctl, which ends the invite's relay member (P8)
        service.engine.store.event("link", f"Linked to {name}.")
        if joining.put_away:
            service.engine.store.event("link", PUT_AWAY.format(mac=joining.copied_from))
        _log("done", identity.mac)
        service.engine.bump()

    def _written(self, joining):
        """True once the database holds the link this join makes."""
        store = self.service.store
        return (store.meta("group"), store.meta("mac")) == (joining.invite.group, joining.identity.mac)

    def _before_link(self, *, copied=False):
        """What `_start_link` needs and can't do inside its transaction, because it writes into the vault: what this Mac
        remembers of its links (Keyring.ended), and {account id: its epoch in the new link} for each account of an
        earlier one that is usable here. The epoch stands beside the sign-in before the database has it (§6.1), so that
        in a folder put back later this sign-in is told from an older one. On a copied Mac everything came from a link,
        or may be in one by now. And a new sign-in that waited to be sent to the old Main Mac is saved here first."""
        service, store = self.service, self.service.store
        if not copied and any(move["kind"] == "deliver" and move["state"] == "freezing"
                              for move in store.moves(open_only=True)):
            service.moves.keep_deliveries()
        before, epochs = service.keyring.ended(store) or LedgerDoc(""), {}
        store.raise_epoch_floor(before.epoch_floor)
        known = {**before.out, **before.held}
        for row in service.engine.store.accounts():
            if row["provider"] in protocol.LINK_PROVIDERS and not is_frozen(row) and (
                    copied or protocol.account_ref(row["provider"], row["identity"]) in known):
                epochs[row["id"]] = store.next_epoch()
                service.moves.set_epoch(row, epochs[row["id"]])
        return before, epochs

    def _start_link(self, before, epochs, away=None, *, group, role, identity, main, carrier):
        """Writes this link's meta rows and its first link rows, inside the caller's transaction. `before` and `epochs`
        are `_before_link`'s. A link still in the database is one whose keys are gone: it ends here, as Unlink or Stop
        Linking would leave the accounts. Or it is the one that a copied Mac came with. Then `away` is what
        Moves.copy_away has put away: known from now on as such, should a session write it back, and the accounts that
        came along are nobody's here. Answers the accounts whose old sign-in has to go afterwards (`_clear`).

        Nothing starts at 0 again, so that a data folder put back later never has a number this link uses (§6.11). The
        counters go on from the higher one of the item and the database (the item's `seq_block` is never the lower one,
        and `_before_link` has raised the floor), and `ledger` one further, so that the item is behind until it is
        written. An account `before` names has its row from the start: at a new epoch when it is usable here, else as
        nobody's, at the epoch it had.

        A new Linked Mac gets its merge plan here, `waiting`, with the role (§7.4 K1): the owner sees and confirms it
        also when this Mac has no account of its own, and until then this Mac takes no account from the Main Mac. From
        the first ctl on, that says `review`.

        Right after the transaction the caller lets Moves.after_forget() delete the put-away Codex sign-in of each
        delivery that forget_link() has closed here, as Forget This Move does (§6.11; N60, §0A A19): the Main Mac may
        have taken that very one, and an Unlink before the next start would bring it back. It writes into the vault, so
        not in here; and not on a copied Mac, where J3 deletes every such record of the copied link. It finds nothing
        to do where no link was ended, and the next pass of `_finish` does it again, should it fail."""
        service, store = self.service, self.service.store
        names = {protocol.account_ref(row["provider"], row["identity"]): row for row in store.accounts()}
        if away is None:
            self._check_moves(every=True)
        if store.role() != "standalone":
            service.moves.end_rows(copied=away is not None)
        store.forget_link()
        store.set_meta(group=group, role=role, mac=identity.mac, name=service.name(), main=main, carrier=carrier,
                       status="active", created=service.engine.clock(), seq_block=before.seq_block or None,
                       ledger=max(before.ledger, store.ledger()) + 1,
                       merge={"state": "waiting", "outcomes": {}} if role == "linked" else None)
        marks, retired, stale = {**before.out, **before.held}, {}, []
        for item in away or ():
            account = item["provider"], item["identity"]
            retired[account] = store.next_epoch()
            store.add_move(item["move"], kind="retire", provider=account[0], identity=account[1], giver=identity.mac,
                           receiver=identity.mac, epoch=retired[account], side="giver", state="freezing",
                           fingerprint=item["fingerprint"], spent=item["spent"])
            store.set_move(item["move"], "retired")
        for row in service.engine.store.accounts():
            if row["provider"] not in protocol.LINK_PROVIDERS or row["owner"] == "on_pc":
                continue                        # on a PC: no business of the link, its sign-in may be on its way here
            account = row["provider"], row["identity"]
            mark = marks.pop(protocol.account_ref(*account), None)
            if came_along(row):
                store.set_account(*account, status="retired", epoch=retired.get(account) or store.next_epoch())
            elif is_frozen(row):                # without a link row it would stay so for good
                store.set_account(*account, status="signin", epoch=mark and mark.epoch or store.next_epoch())
                stale.append(row)
            else:
                epoch = epochs.get(row["id"])
                if epoch is None and (mark is not None or away is not None):
                    # Usable only since `_before_link`. Nothing is written beside its sign-in, which then goes by this
                    # row: whoever has that account's lock just now may be waiting for the database.
                    epoch = store.next_epoch()
                if role == "linked":            # each one of its own is in the merge plan (§7.4)
                    store.set_account(*account, holder=identity.mac, status="unmerged", epoch=epoch or 0)
                elif epoch is not None:
                    store.set_account(*account, main_id=row["id"], holder=identity.mac, status="held", epoch=epoch)
        for ref, mark in marks.items():
            if ref in names:                    # removed here while the old link was still there
                store.set_account(names[ref]["provider"], names[ref]["identity"], status="signin", epoch=mark.epoch)
        return stale

    def _clear(self, rows):
        """Deletes what the vault still has of accounts that ask for a new sign-in: an old one, which another Mac may
        have. Nothing uses it while the account is frozen, so a failure here is no reason to stop."""
        for row in rows:
            stash = ("cli-stash-" if row["provider"] == "claude_cli" else "codex-stash-") + row["id"]
            for key in (row["id"], stash, "link-epoch-" + row["id"]):
                _try(lambda key=key: self.service.engine.vault.remove(key), "link.pair_clear")

    def _note(self, mac, **info):
        """Adds to what is kept about peer `mac` (link_peers.info)."""
        store = self.service.store
        store.update_peer(mac, info={**store.peer(mac)["info"], **info})

    def _end(self, joining, text, step="failed"):
        """A join that came to nothing: this Mac stays as it was, and the keys made for it go. It never had a welcome
        that counts, so P7 has written nothing."""
        with self._lock:
            if self._joining is not joining or joining.ended is not None:
                return
            joining.state, joining.ended = "failed", self.service.engine.clock()
            joining.text = _capital(text.format(main=joining.main or THE_MAIN))
        self.service.connect(None)
        self._drop_keys(joining)
        _log(step, joining.identity.mac)
        self.service.engine.bump()

    def _drop_keys(self, joining, *, group=None):
        """The keys that `join` made for `joining`, which came to nothing, leave the secrets item at once (§4.7, §0A
        A18): nobody will use them, as the next join makes new ones. Never those of a link written with them, nor the
        newer ones of a join begun since. `group`: also when P7 has put that group in, which only a cancel before the
        database's step may undo. A keychain that fails leaves them to the next start (§6.11, `none`)."""
        _try(lambda: self.service.keyring.delete_unused(joining.identity.mac, group=group), "link.join_keys")

    # ---- helpers ----
    def _may_link(self, *, joining):
        """Refuses when this Mac is linked. A link whose keys are gone can't be used again, so its Mac may start over: a
        Linked Mac either way, a Main Mac only by setting linking up again. A copied Mac may join, whatever link it came
        with and however old its folder is, once Claude Code and Codex are signed out there (Moves; §6.11). Later
        nobody would take the copied login out of them, and two Macs would use it."""
        if not self.service.engine.owns_login:
            raise DeckError(OTHER_OWNER, "read_only")
        copied_from = self._copied_from()
        if copied_from is not None:
            if not joining:
                raise DeckError(IS_A_COPY.format(mac=copied_from))
            state, procs = self.service.store.meta("copied") or {}, self.service.engine.procs
            for app in protocol.LINK_PROVIDERS:
                if state.get("hw") != self.service.keyring.hw or app not in state["live"]:      # still signed in there
                    runs = app == "codex" and (procs.codex_consumers() or procs.codex_daemon())
                    raise DeckError((QUIT_CODEX if runs else SIGNING_OUT).format(mac=copied_from, app=APP_NAMES[app]),
                                    "busy")
            return
        role = self.service.store.role()
        if role == "main" and joining:
            raise DeckError(IS_MAIN)
        if role != "standalone" and self._identity() is not None:
            raise DeckError(IS_SET_UP if role == "main" else IS_LINKED)
        if self.service.keyring.check(self.service.store).data == "restored":
            raise DeckError(RESTORED, "recovery")       # the keychain knows of a link: its keys are not written over
        self._check_moves()

    def _check_moves(self, *, every=False):
        """Refuses a new link while a move of the old one, whose keys are gone, is between two steps here: its sign-in
        is in no account just then, and would go with the old link. A start finishes such a move without a link (§6.11).
        A delivery that waits is saved here before the new link is written; `every`: it should have been by now."""
        vault = self.service.engine.vault
        for move in self.service.store.moves(open_only=True):
            if move["state"] == "freezing" and (every or move["kind"] != "deliver") or (
                    move["state"] == "taking" and vault.path("link-in-" + move["id"]).exists()):
                raise DeckError(MOVING, "busy")

    def _copied_from(self):
        """The name of the Mac this one was copied from, while its owner has not decided (§6.11); None on any other."""
        if not self.service.keyring.copied(self.service.store):
            return None
        return (self.service.store.meta("copied") or {}).get("mac") or ANOTHER_MAC

    def _identity(self):
        """The identity this Mac's link was made with, or None when its keys are gone (a join since then may have made
        others)."""
        identity = self.service.identity()
        return identity if identity is not None and identity.mac == self.service.store.meta("mac") else None

    def _main(self, *, connected=True):
        """(identity, carrier) of this Main Mac, or why it can't link another."""
        if not self.service.engine.owns_login:
            raise DeckError(OTHER_OWNER, "read_only")
        if self.service.store.role() != "main" or self.service.keyring.copied(self.service.store):
            raise DeckError(NOT_MAIN)                   # a copy of the Main Mac has its keys, and must not use them
        identity, carrier = self._identity(), self.service.carrier
        if identity is None:
            raise DeckError(KEYS_GONE, "vault")
        if connected and carrier is None:
            raise DeckError(UNREACHABLE[self.service.store.meta("carrier")["kind"]], "network")
        return identity, carrier

    def _base(self, identity, theirs):
        """How a payload to a Mac that speaks the protocol versions `theirs` starts: in the common one (§4.8)."""
        return protocol.base(mac=identity.mac, name=self.service.name(), app=__version__,
                             pv=protocol.common_version((protocol.PV_MIN, protocol.PV_MAX), theirs))

    def _deliver(self, side):
        """Seals and puts the note `side` (an _Invited or _Joining) still owes. When the carrier or the keychain does
        not work just now it stays owed, and `tick` tries again."""
        with self._lock:
            payload = side.owed
        if payload is None:
            return
        try:
            note = side.note(self.service.next_seq(), payload)
            if isinstance(side, _Joining):
                side.carrier.put(side.invite.main_mac, "join", note)
            elif self.service.carrier is not None:
                self.service.carrier.put(side.member, "welcome", note)
            else:
                return
        except (CarrierError, DeckError) as error:
            diagnostics.log_exception("link.pair_owed", error, step=payload["step"])
            return
        with self._lock:
            if side.owed is payload:
                side.owed = None
            if isinstance(side, _Joining) and payload["step"] == 2:
                side.shown = True           # the Main Mac can check the code now, so it may be typed
        self.service.engine.bump()

    def _take_closing(self, mac):
        """The closing invites of Mac `mac`, which are then no longer waited for."""
        with self._lock:
            taken = [invited for invited in self._closing if invited.joiner.mac == mac]
            self._closing = [invited for invited in self._closing if invited.joiner.mac != mac]
        return taken

    def _drop_member(self, invited):
        """Takes the invite's relay member away, once; if the relay can't be reached it ends by itself soon."""
        with self._lock:
            gone, invited.member_gone = invited.member_gone, True
        if not gone and self.service.carrier is not None:
            _try(lambda: self.service.carrier.remove_member(invited.member), "link.invite_member")


def clean_name(text, otherwise="Another Mac") -> str:
    """A Mac's name (or version) from a note, safe to show: one line of printable characters, at most NAME_MAX. One
    that draws nothing, once what _ALIKE reads as a blank or as nothing is left out, is no name: `otherwise`, as for an
    empty one (§0A A37 point 3)."""
    text = " ".join("".join(char if char.isprintable() else " " for char in str(text)).split())[:NAME_MAX].strip()
    return text if text.translate(_ALIKE).strip() else otherwise


# The app's own words for the Mac you sit at and for the Main Mac are no Mac's name: one that reads as one of them gets
# a number, as a taken one does (§0A A38 point 6). "Another Mac", clean_name's stand-in for no name, stays a name.
_APP_WORDS = ("This Mac", THE_MAIN, "Main Mac")


def numbered(name, taken) -> str:
    """`name`, cleaned, or with the first number from 2 that sets it apart from every name in `taken`: "MacBook Pro 2"
    (§4.7, §0A A18). Names are compared as `same_name` does: as they are shown, and two that read as one are one. The
    app's own words for a Mac are taken too (_APP_WORDS): "This Mac" is "This Mac 2". It stays within NAME_MAX. The
    Main Mac names a Mac that joins with it, and LinkService a Mac that renames itself."""
    name = clean_name(name)
    known, found, number = {_name_key(other) for other in (*taken, *_APP_WORDS)}, name, 1
    while _name_key(found) in known:
        number += 1
        found = f"{name[:NAME_MAX - len(str(number)) - 1].rstrip()} {number}"
    return found


def same_name(one, other) -> bool:
    """Whether two Macs' names read as one, so that one Mac would pass for the other in every history line (§0A A34
    point 6, REVIEW-SECURITY-2 V5): the same as they are shown (clean_name) after NFKC, with case and spaces folded,
    what _ALIKE names taken as one, the marks of _MARKS left out (§0A A38 point 6), and capital I and small l as one
    letter (_AS_I, §0A A37 point 2). Neither name is changed by it: what the owner typed is what is shown and kept.
    `numbered` and the pairing ask it; LinkService may too."""
    return _name_key(one) == _name_key(other)


# What a reader of a history line can't tell apart, for `same_name` only (§0A A34 point 6): each character is taken as
# the one it is filed under. Letters of Cyrillic and Greek, and a few of Latin, that draw as a Latin letter does, in
# either case; dashes that draw like a hyphen and marks that draw like an apostrophe; fillers that draw a blank, and
# marks that draw nothing (clean_name has already made controls, joiners and the other spaces a space). Capital I and
# small l are one as well, once case is folded (_AS_I). Left out on purpose: look-alikes in other scripts (not in 2.4,
# §0A A37 point 1), what looks alike only in pairs (rn and m) and digits.
_ALIKE = str.maketrans({char: plain for plain, chars in {
    "A": "\u0391\u0410",                        # Greek Alpha, Cyrillic A
    "B": "\u0392\u0412",                        # Greek Beta, Cyrillic Ve
    "C": "\u03f9\u0421",                        # Greek lunate Sigma, Cyrillic Es
    "E": "\u0395\u0415",                        # Greek Epsilon, Cyrillic Ie
    "F": "\u03dc",                              # Greek Digamma
    "H": "\u0397\u041d",                        # Greek Eta, Cyrillic En
    "I": "\u0399\u0406\u04c0",                  # Greek Iota, Cyrillic I and Palochka
    "J": "\u037f\u0408",                        # Greek Yot, Cyrillic Je
    "K": "\u039a\u041a",                        # Greek Kappa, Cyrillic Ka
    "M": "\u039c\u041c",                        # Greek Mu, Cyrillic Em
    "N": "\u039d",                              # Greek Nu
    "O": "\u039f\u041e",                        # Greek Omicron, Cyrillic O
    "P": "\u03a1\u0420",                        # Greek Rho, Cyrillic Er
    "Q": "\u051a",                              # Cyrillic Qa
    "S": "\u0405",                              # Cyrillic Dze
    "T": "\u03a4\u0422",                        # Greek Tau, Cyrillic Te
    "V": "\u0474",                              # Cyrillic Izhitsa
    "W": "\u051c",                              # Cyrillic We
    "X": "\u03a7\u0425",                        # Greek Chi, Cyrillic Ha
    "Y": "\u03a5\u04ae",                        # Greek Upsilon, Cyrillic straight U
    "Z": "\u0396",                              # Greek Zeta
    "a": "\u0430\u0251",                        # Cyrillic a, Latin alpha
    "b": "\u042c",                              # Cyrillic capital soft sign
    "c": "\u0441\u03f2\u1d04",                  # Cyrillic es, Greek lunate sigma, Latin small capital C
    "d": "\u0501",                              # Cyrillic komi de
    "e": "\u0435",                              # Cyrillic ie
    "g": "\u0261",                              # Latin script g
    "h": "\u04bb",                              # Cyrillic shha
    "i": "\u0456\u0131",                        # Cyrillic i, Latin dotless i
    "j": "\u0458\u03f3\u0237",                  # Cyrillic je, Greek yot, Latin dotless j
    "l": "\u04cf",                              # Cyrillic small palochka
    "o": "\u043e\u03bf\u1d0f",                  # Cyrillic o, Greek omicron, Latin small capital O
    "p": "\u0440\u03c1",                        # Cyrillic er, Greek rho
    "q": "\u051b",                              # Cyrillic qa
    "s": "\u0455\ua731",                        # Cyrillic dze, Latin small capital S
    "u": "\u03c5\u1d1c",                        # Greek upsilon, Latin small capital U
    "v": "\u03bd\u0475\u1d20",                  # Greek nu, Cyrillic izhitsa, Latin small capital V
    "w": "\u051d\u1d21",                        # Cyrillic we, Latin small capital W
    "x": "\u0445",                              # Cyrillic ha
    "y": "\u0443\u04af\u03b3",                  # Cyrillic u and straight u, Greek gamma
    "z": "\u1d22",                              # Latin small capital Z
    "-": "\u2010\u2011\u2012\u2013\u2043\u2212\u02d7\u058a\ufe63\uff0d",        # hyphens, figure and en dash, minus
    "'": "\u2018\u2019\u201b\u02bb\u02bc\u02bd\u2032"  # single quotes, modifier commas, prime
         "\u00b4\u0060\ua78c\uff07\u0315",  # two accents, saltillo, fullwidth; the comma above right, a mark
    " ": "\u115f\u1160\u3164\uffa0\u2800",      # Hangul fillers, the blank Braille cell
    "": "\u034f\u17b4\u17b5\u180b\u180c\u180d\u180f"    # grapheme joiner, Khmer inherent vowels, variation selectors
        + "".join(map(chr, [*range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)])),
}.items() for char in chars})


# Once case is folded, small l, the vertical bar and the Latin letter dental click (drawn as a bar) are i, so that i,
# I, l and L are one letter to `same_name`. The price, a number after a name that differs from another only in those,
# is accepted (§0A A37 point 2).
_AS_I = str.maketrans(dict.fromkeys("l|\u01c0", "i"))

# The combining marks of the blocks that Latin, Cyrillic and Greek take theirs from are left out once NFKD has taken
# them off their letters: an i with a second dot is an i, and José is Jose, which costs a number (§0A A38 point 6).
# Other scripts' marks stay: those scripts are not in 2.4 (A37 point 1), and their marks make letters that people tell
# apart, as か and が.
_MARKS = dict.fromkeys([*range(0x0300, 0x0370), *range(0x0483, 0x048A), *range(0x1AB0, 0x1B00), *range(0x1DC0, 0x1E00),
                        *range(0x20D0, 0x2100), *range(0xFE20, 0xFE30)])


def _name_key(name):
    """What `same_name` compares. _ALIKE goes before NFKD as well: NFKD makes both lunate sigmas and the acute accent
    into a sigma and a combining accent, which no longer draw like c, C and an apostrophe. _MARKS goes after NFKD and
    before case is folded, which would make the Greek ypogegrammeni a letter; _AS_I goes after."""
    text = unicodedata.normalize("NFKD", clean_name(name).translate(_ALIKE)).translate(_ALIKE).translate(_MARKS)
    return " ".join(unicodedata.normalize("NFKC", text.casefold().translate(_AS_I)).split())


def own_name(peer):
    """The name a Mac of the link gave itself, before `numbered` set it apart (link_peers.info's `own_name`). The moves
    ask it too (`Moves._here_again`)."""
    return peer["info"].get("own_name") or peer["name"]


def _seen(invite, new_mac, new_x25519, new_ed25519, commit, *, nonce_new, nonce_main):
    """All that this Mac saw of a join, as crypto.pairing_code and crypto.pairing_proof take it. Only the secret is
    missing: the new Mac picks it, the Main Mac is given it with the code."""
    return {"nonce_new": nonce_new, "nonce_main": nonce_main, "invite_token": invite.invite_token,
            "transcript": crypto.pair_transcript(invite, new_mac=new_mac, new_x25519=new_x25519,
                                                 new_ed25519=new_ed25519, commit=commit)}


def _proves(welcome, proof):
    """True when this welcome step 2 carries `proof`. None at all, or something that is no proof, is a wrong one: it
    ends the join as well, so the owner is told at once instead of waiting for the invite to expire."""
    try:
        return hmac.compare_digest(_unb64(welcome.get("proof") or ""), proof)
    except (TypeError, ValueError):
        return False


def _chosen_carrier(carrier):
    """link_meta's `carrier` from what the owner chose in Set Up Linking."""
    carrier = carrier if isinstance(carrier, dict) else {}
    if carrier.get("kind") == "relay":
        url = crypto.relay_url(carrier.get("url"))
        if url is None:
            raise DeckError(BAD_RELAY)
        return {"kind": "relay", "url": url}
    if carrier.get("kind") == "folder":
        path = _folder(carrier.get("path"))
        if path is None:
            raise DeckError(BAD_FOLDER, "not_found")
        return {"kind": "folder", "path": str(path)}
    raise DeckError(BAD_CARRIER)


def _joined_folder(invite, folder):
    """The same for a join: the shared folder on this Mac. The link's own folder inside it, easily chosen instead, means
    the folder around it."""
    path, name = _folder(folder), invite.carrier["name"]
    if not folder:
        raise DeckError(NEED_FOLDER.format(name=name), "not_found")
    if path is not None and path.name == name:
        path = path.parent
    if path is None or not (path / name).is_dir():
        raise DeckError(WRONG_FOLDER.format(name=name), "not_found")
    return {"kind": "folder", "path": str(path)}


def _folder(path):
    try:
        path = Path(path).expanduser() if isinstance(path, str) and path else None
    except RuntimeError:                # "~somebody" who isn't there
        return None
    return path if path is not None and path.is_absolute() and path.is_dir() else None


def _refusal(error, kind, *, auth=RELAY_FORGOT, conflict=CARRIER_ODD):
    """What a carrier error says to the owner who waits for the action's answer."""
    if error.kind == "unreachable" or kind == "folder":
        return DeckError(UNREACHABLE.get(kind, UNREACHABLE["relay"]), "network")
    if error.kind == "rate_limited":
        return DeckError(CARRIER_BUSY, "rate_limited", retry_after=error.retry_after)
    if error.kind in ("auth", "gone"):
        return DeckError(auth, "network")
    return DeckError(conflict if error.status == 409 else CARRIER_ODD, "network")


def _try(step, event):
    """Runs a clean-up step whose failure must not hide what came before it. True when it worked."""
    try:
        step()
        return True
    except Exception as error:
        diagnostics.log_exception(event, error)
        return False


def _log(step, mac=None, **fields):
    """link.pair: which step, never whose name, a code, a key or the invite (§4.9)."""
    diagnostics.log("link.pair", step=step, **({"mac": protocol.short_ref("mac", mac)} if mac else {}), **fields)


def _capital(text):
    return text[:1].upper() + text[1:]


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _b64(data):
    return base64.b64encode(data).decode("ascii")


def _unb64(text):
    return base64.b64decode(text, validate=True)
