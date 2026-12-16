"""The rig of made-up Macs (tests/link_rig.py), proven against itself: each thing it is there to catch is planted,
caught and named, and a run in which nothing is wrong stays quiet. The plants go past AccountDeck's own guards."""
from tests.link_rig import (        # first: it turns safe mode on
    CARRIERS, COPY_OUT_TICKS, KEYRING_KNOWS_THE_HARDWARE, Mac, NoMoves, Rig, RigLink, RigTestCase, crash_everywhere)

import base64
import contextlib
import dataclasses
import json
import sqlite3
import unittest
from unittest import mock
import uuid

from accountdeck import core
from accountdeck.core import DeckError, FileTransaction, is_frozen, json_bytes, read_json
from accountdeck.link import crypto, protocol, service
from accountdeck.link.moves import _Queue
from accountdeck.link.store import LinkStore
from accountdeck.platform import credstore, keychain
from accountdeck.providers import claude_cli, codex
from accountdeck.providers.fake import AuthorityFault, TokenAuthority

WORK, HOME, CODEX = "work@example.test", "home@example.test", "codex@example.test"
ITEM = credstore.SERVICE


class SmallMoves(NoMoves):
    """Lend and give back in the order of SPEC §6.3 and §6.4, for accounts no terminal uses, and rule 3 of §6.1: enough
    to show that the rig stays quiet while the rules are kept, and what it says when one is left out (`without`)."""
    without = None

    def __init__(self, service):
        self.service, self.store, self.engine, self.vault = service, service.store, service.engine, service.engine.vault
        self.mac = Rig._open.mac_at(self.engine.paths.data_dir)        # the made-up Mac: the rig's, not the service's
        self.listed = {}                            # peer -> the ids its newest ctl offered
        self.queue = _Queue(self.engine)            # the real one: a merge plan's turn runs on it (link/merge.py)

    def receive_key(self):
        path = next(self.vault.root.glob("link-otk-*"), None)
        if path is None:
            name, private, public = crypto.new_otk()
            self.vault.put("link-otk-" + name, {"id": name, "pub": b64(public), "private": b64(private)})
            path = self.vault.path("link-otk-" + name)
        key = self.vault.get(path.name.removesuffix(core.VAULT_SUFFIX))
        return {"id": key["id"], "pub": key["pub"]}

    # ---- the giver ----
    def lend(self, peer, request):
        return self._give("lend", self.engine.store.account(request["account"]), peer)

    def give_back(self, provider, identity, *, reason):
        return self._give("return", self.engine.store.find(provider, identity), self.store.meta("main"))

    def _give(self, kind, row, peer):
        key, me, move = row["id"], self.store.meta("mac"), uuid.uuid4().hex
        who = {"provider": row["provider"], "identity": row["identity"]}
        with self.store.transaction():
            known = self.store.account(**who) or self.store.set_account(**who, main_id=key, holder=me, status="held")
            self.store.add_move(move, kind=kind, **who, main_id=known["main_id"], giver=me, receiver=peer, side="giver",
                                state="freezing", epoch=self.store.next_epoch())
        if row["provider"] == "claude_cli" and self.without != "seal fresh":
            self.store.note_move(move, spent=fingerprint(self.vault.get(key)))
            self._seal(key)
        self.vault.put("link-out-" + move, {"record": self.vault.get(key)})
        if self.without != "freeze":
            self.engine.store.update(key, owner="moved")
            self.vault.remove(key)
        self._close(move, "sent")
        return {"move": move}

    def _seal(self, key):
        self.engine.cli.renew_now(key)

    def offered(self, peer):
        otk, offers = self.store.peer(peer)["otk"], []
        for move in self.store.moves(open_only=True, peer=peer):
            if move["state"] == "sent":
                record = self.vault.get("link-out-" + move["id"])["record"]
                sealed = crypto.seal_signin({"record": record}, otk_id=otk["id"], otk_pub=base64.b64decode(otk["pub"]),
                                            move_id=move["id"], giver=move["giver"], receiver=peer, epoch=move["epoch"])
                same = ("id", "kind", "provider", "identity", "main_id", "epoch", "swap_for")
                offers.append({**{name: move[name] for name in same}, "fingerprint": fingerprint(record),
                               "otk": otk["id"], "sealed": b64(sealed)})
        return offers

    def on_answers(self, peer, answers):
        for answer in answers:
            move = self.store.move(answer["id"])
            if move is not None and move["side"] == "giver" and move["state"] == "sent":
                if answer["outcome"] == "took":
                    self._close(move["id"], "took", holder=peer, status="lent" if move["kind"] == "lend" else "held")
                    self.vault.remove("link-out-" + move["id"])
                elif self.without == "put back what comes back":
                    self._close(move["id"], "returned", reason=answer["reason"])
                    self.vault.remove("link-out-" + move["id"])
                else:
                    self._put_back(move, "returned", answer["reason"])

    def _put_back(self, move, state, reason=None):
        key, out = self.engine.store.find(move["provider"], move["identity"])["id"], "link-out-" + move["id"]
        if not self.vault.path(key).exists():
            self.vault.put(key, self.vault.get(out)["record"])
        self._close(move["id"], state, reason=reason, owner=key)
        self.vault.remove(out)

    # ---- the receiver ----
    def on_moves(self, peer, moves):
        self.listed[peer] = {move["id"] for move in moves}
        for offer in moves:
            who = {"provider": offer["provider"], "identity": offer["identity"]}
            if self.store.move(offer["id"]) is None:
                known = self.store.account(**who)
                late = known is not None and offer["epoch"] <= known["epoch"]
                with self.store.transaction():
                    self.store.raise_epoch_floor(offer["epoch"])
                    self.store.add_move(offer["id"], kind=offer["kind"], **who, main_id=offer["main_id"], giver=peer,
                                        receiver=self.store.meta("mac"), epoch=offer["epoch"], side="receiver",
                                        state="declined" if late else "taking", reason="stale_epoch" if late else None)
            if self.store.move(offer["id"])["state"] == "taking" or self.without == "decide once":
                key = self.vault.get("link-otk-" + offer["otk"])
                signin = crypto.open_signin(
                    base64.b64decode(offer["sealed"]), otk_id=key["id"], otk_private=base64.b64decode(key["private"]),
                    move_id=offer["id"], giver=peer, receiver=self.store.meta("mac"), epoch=offer["epoch"])
                self.vault.put("link-in-" + offer["id"], {"record": signin["record"], "proof": None})
                self._take(offer)
            self.service.send_soon()

    def _take(self, move):
        """R4b and R5 from `link-in`, also after a crash in the middle of them."""
        name, who = "link-in-" + move["id"], {"provider": move["provider"], "identity": move["identity"]}
        record, proof = (self.vault.get(name)[one] for one in ("record", "proof"))
        if proof is None and move["provider"] == "claude_cli":
            self.vault.put(name, {"record": record, "proof": "sent"})
            try:
                credentials = self.engine.cli.adapter.refresh(record["credentials"])
            except DeckError as error:
                if not error.meta.get("unsent") and error.meta.get("class") == "timeout":
                    credentials = record["credentials"]             # perhaps used up: it stays here and asks
                else:
                    self._close(move["id"], "declined", reason="unverified")
                    self.vault.remove(name)
                    return
            record = {**record, "credentials": credentials, "fingerprint": claude_cli.fingerprint(credentials)}
            self.vault.put(name, {"record": record, "proof": "renewed"})
        row = self.engine.store.find(**who)
        email = record.get("email") or codex.jwt_claims(record["tokens"]["id_token"])["email"]
        key = row["id"] if row else self.engine.store.save_account(**who, label=email.partition("@")[0], email=email,
                                                                   owner="moved")
        self.vault.put(key, record)
        self._close(move["id"], "took", owner=key, holder=self.store.meta("mac"), status="held")
        self.vault.remove(name)

    def answers(self, peer):
        return [{"id": move["id"], "outcome": "took" if move["state"] == "took" else "declined",
                 "reason": move["reason"], "epoch": move["epoch"]} for move in self.store.moves(peer=peer)
                if move["side"] == "receiver" and move["closed"] and move["id"] in self.listed.get(peer, ())]

    def holdings(self):
        """What this Mac has borrowed; in the last note of a Mac that leaves, what it keeps of that."""
        rows = {(row["provider"], row["identity"]): row for row in self.engine.store.accounts() if not is_frozen(row)}
        return [{"provider": known["provider"], "identity": known["identity"], "main_id": known["main_id"],
                 "epoch": known["epoch"], "status": "kept" if self.service.unlinked else "held", "keep": False,
                 "idle_s": 0, "login_ends_at": None, "health": row["flags"].get("health", "ok")}
                for known in self.store.accounts() if known["status"] == "held"
                and (row := rows.get((known["provider"], known["identity"])))]

    # ---- the Main Mac, when a Linked Mac has left (§6.8) ----
    def left(self, mac, holdings, answers):
        self.on_answers(mac, answers)
        kept = {(one["provider"], one["identity"]): one["epoch"] for one in holdings}
        for move in self.store.moves(open_only=True, peer=mac):
            if kept.get((move["provider"], move["identity"])) == move["epoch"] or self.without == "kept with its epoch":
                self._close(move["id"], "took", holder=mac, status="kept")
                self.vault.remove("link-out-" + move["id"])
            else:
                self._put_back(move, "returned", "not_linked")
        for who, epoch in kept.items():
            row, known = self.engine.store.find(*who), self.store.account(*who) or {"epoch": 0}
            if row and not is_frozen(row) and epoch > known["epoch"] and self.without != "its own goes by the epoch":
                put_away(self.mac, row, epoch)
        self.store.remove_peer(mac)

    # ---- both ----
    def _close(self, move_id, state, *, reason=None, owner=None, **account):
        """One step of a move: the state, and what goes with it, in one commit; then the ledger item, then the note."""
        with self.store.transaction():
            move = self.store.move(move_id)
            if move["state"] != state:              # only `without` decides a move twice
                self.store.set_move(move_id, state, reason=reason)
            if owner is not None:
                self.store.update_account(owner, owner="v2")
            if state == "sent":
                self.store.note_move(move_id, fingerprint=fingerprint(self.vault.get("link-out-" + move_id)["record"]))
            if account:
                self.store.set_account(move["provider"], move["identity"], main_id=move["main_id"], epoch=move["epoch"],
                                       **account)
            self.store.bump_ledger()
        self.service.raise_ledger()
        self.service.send_soon()

    def tick(self, now, machine):
        """Rule 3: a login in Claude Code that this Mac gave away makes way for that of an account it has."""
        live, path = self.mac.live_login(), self.engine.paths.claude_user_config
        if live is None:
            return
        config, rows = read_json(path), [row for row in self.engine.store.accounts() if row["provider"] == "claude_cli"]
        ghosts = [row for row in rows if is_frozen(row)
                  and claude_cli.fingerprint(live) in self.store.given("claude_cli", row["identity"])]
        if self.without == "known by its fingerprint":          # but by the name beside it
            ghosts = [row for row in ghosts if row["identity"] == config["oauthAccount"]["accountUuid"]]
        if ghosts:
            held = self.vault.get(next(row["id"] for row in rows if not is_frozen(row)))
            keychain.set(ITEM, "casey", credstore.encode(held["credentials"]), keychain=self.mac.keychain)
            core.atomic_write(path, json_bytes({**config, "oauthAccount": held["oauthAccount"]}))

    def recover(self):
        for move in self.store.moves(open_only=True):
            if move["state"] == "freezing":
                self._put_back(move, "aborted")
            elif move["state"] == "sent" and self.without == "wait for the answer":
                self._put_back(move, "returned")
            elif move["state"] == "taking" and self.vault.path("link-in-" + move["id"]).exists():
                self._take(move)


class HastyMoves(SmallMoves):
    """They seal as a switch renews its target: the answer is waited for 5 s, and a new access token is enough."""

    def _seal(self, key):
        self.mac.rig.pass_time(120)                 # a switch leaves one alone that was renewed just now
        self.engine.cli.refresh(key, for_switch=True)


def put_away(mac, row, epoch=1):
    """The account's saved sign-in lies in `link-retired` from now on (SPEC §6.14). Answers the move's id."""
    store, vault, move, record = mac.link.store, mac.engine.vault, uuid.uuid4().hex, mac.engine.vault.get(row["id"])
    store.add_move(move, kind="retire", provider=row["provider"], identity=row["identity"], giver=mac.id,
                   receiver=mac.id, epoch=epoch, side="giver", state="freezing", fingerprint=fingerprint(record))
    vault.put("link-retired-" + move, {"record": record})
    mac.engine.store.update(row["id"], owner="moved")
    vault.remove(row["id"])
    store.set_move(move, "retired")
    return move


def fingerprint(record):
    return claude_cli.fingerprint(record["credentials"]) if "credentials" in record else codex.fingerprint(record)


def b64(data):
    return base64.b64encode(data).decode()


class AuthorityTests(RigTestCase):
    """The provider every Mac shares."""

    def test_a_login_works_once(self):
        for reuse, works in (("refuse", True), ("end", False)):
            with self.subTest(reuse=reuse):                         # what a used-up login that is tried again does
                rig = self.rig(reuse=reuse)
                main = rig.mac("Main")
                work, home = main.add("claude_cli", WORK), main.add("claude_cli", HOME)
                main.use(work)
                session = main.session()
                main.use(home)
                main.renew(work)
                self.assertEqual(session.renew(), "refused")        # it still remembers the login that is used up
                if not works:
                    with self.assertRaisesRegex(AssertionError, r"work's Claude Code sign-in 1 died on Main, because a "
                                                                r"terminal session \(pid \d+\) on Main used login \d "
                                                                "again"):
                        rig.check()
                rig.check()                                         # told once; and else it is nobody's fault
                self.assertEqual(rig.where(work), {"on": ["Main"] if works else [], "under way": [], "put away": [],
                                                   "lost": not works})

    def test_a_login_used_while_another_mac_holds_it(self):
        """A read finds the fault, and the scheduler swallows every exception of a read: the check still knows."""
        rig = self.rig()
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        work = main.add("claude_cli", WORK)
        laptop.plant("ab" * 16, main.record(work))
        rig.pass_time(9 * 3600)                                     # its access token has run out: the next read renews
        with self.assertRaises(AssertionError) as caught:
            main.tick()
        self.assertIsInstance(rig.authority.faults[0], AuthorityFault)
        for words in ("AccountDeck on Main used login 1 of work's Claude Code sign-in 1, which another Mac holds too",
                      "Laptop: a saved record without an account", "the last steps:", "Main: provider:ask"):
            self.assertIn(words, str(caught.exception))
        (laptop.paths.data_dir / "vault" / ("ab" * 16 + ".dpapi")).unlink()

    def test_an_old_login_used_though_a_newer_one_is_kept(self):
        rig = self.rig()
        main = rig.mac("Main")
        for provider, email in (("claude_cli", WORK), ("codex", CODEX)):
            with self.subTest(provider=provider):
                sign_in = main.add(provider, email)
                old, key = main.record(sign_in), main.account(sign_in)["id"]
                main.renew(sign_in)
                main.plant("link-out-" + "cd" * 16, main.record(sign_in))
                main.plant(key, old)
                with self.assertRaises((AssertionError, DeckError)):
                    main.renew(sign_in)
                with self.assertRaisesRegex(AssertionError, "login 1 of .*, though a newer one is kept: .*login 2"):
                    rig.check()

    def test_an_older_login_stored_over_a_newer_one(self):
        rig = self.rig()
        main = rig.mac("Main")
        work, codex = main.add("claude_cli", WORK, live=True), main.add("codex", CODEX, live=True)
        old = {one: main.record(one) for one in (work, codex)}
        live, auth = main.item(), main.live_login("codex")
        auth_path = main.paths.codex_home / "auth.json"
        main.session().renew()
        main.session("codex").renew()
        main.tick()                                                 # and AccountDeck saves what they renewed
        stores = {
            "vault:": lambda: main.engine.vault.put(main.account(work)["id"], old[work]),
            "vault:link-out-": lambda: [main.engine.vault.put("link-out-" + "cd" * 16, {"record": record})
                                        for record in (main.record(work), old[work])],
            "keychain:Claude Code-credentials": lambda: keychain.set(ITEM, "casey", credstore.encode(live),
                                                                     keychain=main.keychain),
            "file:home/.codex/auth.json": lambda: core.atomic_write(auth_path, json_bytes(auth)),
        }
        for place, store in stores.items():
            with self.subTest(place=place):
                with self.assertRaisesRegex(AssertionError, f"login 1 of .* stored over login 2: {place}.* on Main"):
                    store()
                with self.assertRaisesRegex(AssertionError, "was stored over login 2"):
                    rig.check()                                     # also when the code swallows it
                rig.check()                                         # told once

    def test_what_the_provider_can_be_told_to_do(self):
        for provider, email in (("claude_cli", WORK), ("codex", CODEX)):
            for step in TokenAuthority.STEPS:
                with self.subTest(provider=provider, step=step):
                    rig = self.rig()
                    main, laptop = rig.mac("Main"), rig.mac("Laptop")
                    sign_in, other = main.add(provider, email), laptop.add(provider, HOME)
                    rig.authority.next(step, mac="Main")
                    laptop.renew(other)                             # not the Mac it was said for
                    try:
                        main.renew(sign_in)
                    except DeckError:
                        pass
                    self.assertEqual([use["result"] for use in rig.authority.uses], ["renewed", step])
                    # A login that was used up, and the new one reached nobody: lost, and not by AccountDeck.
                    wasted = step in TokenAuthority.WASTED
                    newest = 2 if wasted or step == "slow" else 1
                    self.assertEqual((sign_in.newest, rig.where(sign_in)["lost"]), (newest, wasted))
                    rig.check()

    def test_a_busy_provider(self):
        """A 5xx says nothing about the login: to throw it away loses it, unless it was used up all the same."""
        def played(step):
            rig = self.rig()
            main = rig.mac("Main")
            work = main.add("claude_cli", WORK)
            rig.authority.next(step)
            try:
                main.renew(work)
            except DeckError as error:
                self.assertEqual(error.http_class, "5xx")
                main.engine.vault.remove(main.account(work)["id"])          # a rule that takes it for the end
            rig.check()
        for status in ("503", "529"):
            with self.subTest(status=status):
                self.caught("work's Claude Code sign-in 1 is lost", played, status)
                played(status + " used up")

    def test_one_account_refused_on_one_mac(self):
        rig = self.rig()
        main = rig.mac("Main")
        work, home = main.add("claude_cli", WORK), main.add("claude_cli", HOME)
        rig.authority.refuse(work.identity, "Main")
        main.renew(home)
        with self.assertRaises(DeckError):
            main.renew(work)
        rig.authority.accept(work.identity, "Main")
        self.assertFalse(rig.where(work)["lost"])

    def test_an_answer_after_a_crash(self):
        rig = self.rig()
        main = rig.mac("Main")
        work = main.add("claude_cli", WORK)
        with main.crash(after="provider:answer"):
            main.renew(work)
        self.assertTrue(rig.where(work)["lost"])                    # the new login reached nobody
        main.start()                                                # and that is nobody's fault
        main.tick()

    def test_a_renewal_cut_short_before_its_answer(self):
        """AccountDeck ends between the note that it renews a login and the provider's answer. It can't tell whether the
        login was used up, and asks for a new sign-in rather than try it again (the rule since 2.2). The login still
        works: the check takes it for given up on that Mac, so the end of a walk lets that Mac ask. A Mac that asks for
        a sign-in that works without such a crash is caught as before.

        And the excuse is no wider than that asking (RECHECK-REPLACED R2): it is over once the Mac no longer asks, a
        record that is gone before the Mac asks is lost, and a note of another login marks nothing."""
        for step in ("the note", "provider:ask", None):
            with self.subTest(step=step):
                rig = self.rig()
                main = rig.mac("Main")
                work = main.add("claude_cli", WORK)
                key = main.account(work)["id"]
                if step is None:
                    main.engine.store.update(key, credential_state="reauth_required")
                else:
                    with main.crash(after="vault:cli-stash-" + key if step == "the note" else step):
                        main.renew(work)
                    main.start()
                    main.tick()
                rig.check()
                self.assertEqual((main.asks(), rig.where(work)["on"]), ({work.account}, ["Main"]))
                self.assertEqual(work in rig._kept, step is None)
                if step is None:
                    with self.assertRaisesRegex(AssertionError, "Main asks for a new sign-in of work"):
                        rig.nothing_lost()
                    continue
                rig.nothing_lost(work)
                with self.assertRaisesRegex(AssertionError, "no login of work's Claude Code sign-in 1 works"):
                    rig.nothing_lost()
                again = main.add("claude_cli", WORK)                # the owner signs in again: nothing asks any more
                rig.check()
                self.assertEqual((main.asks(), rig._cut), (set(), {}))
                main.plant("cli-stash-" + key, {"before": "0" * 64, "result": None})
                main._cut_short()                                   # a note of a login that the record no longer is
                self.assertEqual(rig._cut, {})
                main.engine.vault.remove("cli-stash-" + key)
                with main.crash(after="vault:cli-stash-" + key):
                    main.renew(again)
                self.assertEqual(rig._cut, {again: ("Main", 1)})
                (main.paths.data_dir / "vault" / (key + core.VAULT_SUFFIX)).unlink()    # before Main ever asks
                with self.assertRaisesRegex(AssertionError, f"{again} is lost"):
                    rig.check()


class CheckTests(RigTestCase):
    """Every place of SPEC §6.12's table, planted on a second Mac while Main holds the account."""

    def setUp(self):
        self.two = self.rig()
        self.main, self.laptop = self.two.mac("Main"), self.two.mac("Laptop")
        self.work, self.codex = self.main.add("claude_cli", WORK), self.main.add("codex", CODEX)
        self.login = {"claudeAiOauth": self.main.record(self.work)["credentials"]["claudeAiOauth"]}
        self.auth = self.main.record(self.codex)
        self.two.check()

    def caught(self, *words):
        with self.assertRaises(AssertionError) as caught:
            self.two.check()
        for one in ("can be used on two Macs", "Main: ", "Laptop: ", *words):
            self.assertIn(one, str(caught.exception))
        return str(caught.exception)

    def test_a_saved_record_and_its_older_copies(self):
        record = self.main.record(self.work)
        key = self.laptop.engine.store.save_account("claude_cli", self.work.identity, "work")
        for name in (key, key + ".g1", key + ".g2", key + ".prev", "ee" * 16, "a-record-nobody-knows"):
            with self.subTest(record=name):
                self.laptop.plant(name, record)
                told = self.caught("work's Claude Code sign-in 1", "login 1")
                self.assertNotIn(record["credentials"]["claudeAiOauth"]["refreshToken"], told)
                (self.laptop.paths.data_dir / "vault" / (name + ".dpapi")).unlink()
        self.laptop.plant(key, record)
        self.laptop.engine.store.update(key, owner="moved")
        self.two.check()                                            # a frozen row's record is never used

    def test_the_live_logins(self):
        self.laptop.store_login("claude_cli", self.login)
        self.caught("Claude Code's keychain item")
        self.two.keychains.replace(self.laptop.keychain, {})
        self.laptop.paths.claude_cli_credentials.write_bytes(json_bytes(self.login))
        self.caught("Claude Code's .credentials.json")
        self.laptop.paths.claude_cli_credentials.unlink()
        self.laptop.store_login("codex", self.auth)
        self.caught("codex's Codex sign-in 2", "Codex's auth.json")

    def test_the_memory_of_a_session(self):
        self.laptop.store_login("claude_cli", self.login)
        session = self.laptop.session()
        self.two.keychains.replace(self.laptop.keychain, {})
        self.caught("the memory of a terminal session")
        session.end()
        self.two.check()

    def test_the_record_of_a_switch(self):
        doc = {"changes": [], "keychain_changes": [{"before": json.dumps(self.login)}]}
        for status, usable in (("prepared", True), ("conflict", True), ("verifying", True), ("complete", False),
                               ("rolled_back", False), ("kept", False)):
            with self.subTest(status=status):
                self.laptop.plant("transaction-" + "cd" * 16, {**doc, "status": status})
                self.caught(f"the record of a switch ({status})") if usable else self.two.check()

    def test_a_file_a_switch_replaced_is_found_inside_its_record(self):
        auth = self.laptop.paths.codex_home / "auth.json"
        self.laptop.store_login("codex", self.auth)
        FileTransaction(self.laptop.engine.vault, [auth.parent]).write(auth, None)
        self.assertFalse(auth.exists())
        self.caught("the record of a switch (prepared)")            # its bytes are in there as base64

    def test_sign_in_folders_and_stashes(self):
        data = self.laptop.paths.data_dir
        for path, words in (("work/login-ab/auth.json", "a Codex sign-in folder"),
                            ("work/probe-ab/auth.json", "a Codex helper's folder"),
                            ("cli-enroll/ab/.credentials.json", "a sign-in folder")):
            with self.subTest(path=path):
                (data / path).parent.mkdir(parents=True)
                (data / path).write_bytes(json_bytes(self.login if "cli" in path else self.auth))
                self.caught(words)
                (data / path).unlink()
        self.two.keychains.put_item(self.laptop.keychain, credstore.service_name(data / "cli-enroll" / "ab"), "casey",
                                    json_bytes(self.login))
        self.caught("a sign-in's own keychain item")
        self.two.keychains.replace(self.laptop.keychain, {})

    def test_stashes(self):
        for name in ("cli-stash-" + "ab" * 16, "codex-stash-" + "ab" * 16):
            with self.subTest(name=name):
                self.laptop.plant(name, {"before": None, "result": self.login if "cli" in name else self.auth})
                self.caught("Laptop: the record " + name[:20])
                (self.laptop.paths.data_dir / "vault" / (name + ".dpapi")).unlink()

    def test_what_is_under_way_or_put_away_is_not_usable(self):
        for name in ("link-out-", "link-in-", "link-retired-", "quarantine-"):
            self.laptop.plant(name + "cd" * 16, {"record": self.main.record(self.work)})
        self.two.check()

    def test_used_up_logins_do_not_count(self):
        self.laptop.store_login("claude_cli", self.login)
        (line, login), = self.two.authority.found(self.login)
        line.newest = line.stray = login + 1
        self.two.check()

    def test_a_login_filed_under_another_account(self):
        home = self.main.add("claude_cli", HOME)
        self.main.plant(self.main.account(home)["id"], self.main.record(self.work))
        self.two.may_lose(home)
        with self.assertRaisesRegex(AssertionError, "a login of work's Claude Code sign-in 1 is filed under another "
                                                    "account(?s:.*)Main: home's saved record"):
            self.two.check()

    def test_a_lost_sign_in(self):
        """SPEC's second promise: nothing AccountDeck does by itself loses the only login that works."""
        key = self.main.account(self.work)["id"]
        record, lost = self.main.record(self.work), "work's Claude Code sign-in 1 is lost. It was still in: "
        self.main.engine.vault.remove(key)
        with self.assertRaisesRegex(AssertionError, lost + "Main: work's saved record, v2 .login 1."):
            self.two.check()
        for place, kept in (("link-out-", True), ("link-in-", True), ("link-retired-", True), ("quarantine-", False),
                            (key + ".g1", False)):                  # AccountDeck reads no older generation by itself
            with self.subTest(place=place):
                self.main.plant(key, record)
                self.two.check()
                self.main.plant(place if key in place else place + "cd" * 16, {"record": record})
                (self.main.paths.data_dir / "vault" / (key + ".dpapi")).unlink()
                if kept:
                    self.two.check()
                else:
                    with self.assertRaisesRegex(AssertionError, lost):
                        self.two.check()
                self.main.engine.vault.remove(key)
                for path in (self.main.paths.data_dir / "vault").glob("*cdcd.dpapi"):
                    path.unlink()
                if kept:
                    with self.assertRaisesRegex(AssertionError, lost + "Main: the record " + place):
                        self.two.check()
        self.main.plant(key, record)
        self.two.check()
        self.two.may_lose(self.work)
        self.main.engine.vault.remove(key)
        self.two.check()

    def test_a_login_that_a_new_sign_in_replaced_is_not_kept(self):
        """§0A A56 point 1: the login that a new sign-in took the place of lies put away with `replaced`. Nothing
        brings it back, sends it or saves it again, also not out of Codex while Codex has that very login. So an
        account that has only it left has lost its sign-in. The rig took it for kept once, and the loss of the new
        sign-in passed (RECHECK-REPLACED R1)."""
        key, again = self.main.account(self.codex)["id"], self.main.add("codex", CODEX)
        record, auth = self.main.record(again), self.main.paths.codex_home / "auth.json"
        self.main.plant("link-retired-" + "cd" * 16, {"record": self.auth, "replaced": True})
        for codex_has_it in (False, True):
            with self.subTest(codex_has_it=codex_has_it):
                if codex_has_it:
                    auth.parent.mkdir(parents=True, exist_ok=True)
                    auth.write_bytes(json_bytes(self.auth))
                self.two.check()
                (away,) = self.two.where(self.codex)["put away"]
                self.assertIn("replaced by a new sign-in", away)
                self.main.engine.vault.remove(key)
                with self.assertRaisesRegex(AssertionError, f"{again} is lost. It was still in: Main: codex's saved"):
                    self.two.check()
                self.main.plant(key, record)
                self.two.check()
        self.main.plant("link-retired-" + "cd" * 16, {"record": self.auth})    # without the mark it may come back
        self.main.engine.vault.remove(key)
        self.two.check()

    def test_what_is_not_lost(self):
        """A newer sign-in of the account took its place; a session keeps the newest login to itself; a person signed in
        to something else over it; the provider ended it."""
        again = self.main.add("claude_cli", WORK)
        (self.main.paths.data_dir / "vault" / (self.main.account(self.work)["id"] + ".g1.dpapi")).unlink()
        self.two.check()
        self.main.use(again)
        session = self.main.session()
        self.main.use(self.main.add("claude_cli", HOME))
        self.assertEqual(session.renew(), "kept")
        self.two.check()
        self.laptop.type_login("claude_cli", "one@example.test")
        self.laptop.type_login("claude_cli", "two@example.test")
        self.two.check()
        self.codex.ended = "by its owner"
        self.two.check()
        session.write_back()                                        # and now AccountDeck can lose it
        self.two.keychains.replace(self.main.keychain, {})
        with self.assertRaisesRegex(AssertionError, f"{again} is lost"):
            self.two.check()

    def test_an_account_in_use_with_a_used_up_login(self):
        record = self.main.record(self.work)
        self.main.renew(self.work)
        self.laptop.plant(self.laptop.engine.store.save_account("claude_cli", self.work.identity, "work"), record)
        with self.assertRaisesRegex(AssertionError, "Laptop goes on with a used-up login of work's .* Main has now"):
            self.two.check()
        self.two.excused.add(self.work)                             # known to be on both before they were linked
        self.two.check()

    def test_an_account_that_ends_at_sign_in_again(self):
        self.two.nothing_lost()
        self.two.authority.next("lost")                             # AccountDeck can't know that the login still works
        with self.assertRaises(DeckError):
            self.main.renew(self.work)
        self.main.restart()
        self.two.check()
        with self.assertRaisesRegex(AssertionError, "Main asks for a new sign-in of work's Claude Code sign-in 1"):
            self.two.nothing_lost()
        self.work.ended = "by its owner"
        with self.assertRaisesRegex(AssertionError, "no login of work's Claude Code sign-in 1 works any more"):
            self.two.nothing_lost()
        self.two.nothing_lost(self.work)
        self.main.plant("link-retired-" + "cd" * 16, {"record": self.auth})
        self.main.engine.vault.remove(self.main.account(self.codex)["id"])
        self.two.check()                                            # not lost: but a dead end, when it stays like that
        with self.assertRaisesRegex(AssertionError, "codex's Codex sign-in 2 works, and no Mac can use it"):
            self.two.nothing_lost(self.work)


class MacTests(RigTestCase):
    """Crashes, restarts, the keychain, time, and folders put back."""

    def setUp(self):
        self.one = self.rig()
        self.main = self.one.mac("Main")
        self.work, self.home = self.main.add("claude_cli", WORK, live=True), self.main.add("claude_cli", HOME)
        self.main.tick()

    def test_a_crash_leaves_what_was_on_the_disk_at_that_step(self):
        with self.main.crash(after="keychain:" + ITEM) as crash:
            self.main.use(self.home)
        self.assertEqual((crash.fired, self.main.engine), ("keychain:" + ITEM, None))
        self.assertEqual(self.main.live(), self.home.identity)      # written, and its record says it is not finished
        self.assertIn("the record of a switch (prepared)", " ".join(map(str, self.main.copies())))
        self.main.start()
        self.assertEqual(len(self.main.engine.recovery), 1)
        self.main.tick()                                            # the real recovery puts the first account back
        self.assertEqual((self.main.live(), self.main.engine.recovery), (self.work.identity, []))

    def test_a_step_that_never_comes(self):
        with self.assertRaisesRegex(AssertionError, "never came to that step(?s:.*)Main: provider:ask"):
            with self.main.crash(after="vault:link-out-*"):
                self.main.renew(self.home)

    def test_before_a_step_and_a_condition(self):
        with self.main.crash(before="keychain:" + ITEM):
            self.main.use(self.home)
        self.assertEqual(self.main.live(), self.work.identity)
        self.main.start()
        self.main.tick()
        with self.main.crash(when=lambda: self.main.live() == self.home.identity) as crash:
            self.main.use(self.home)
        self.assertEqual(crash.fired, "keychain:" + ITEM)

    def test_something_else_happens_at_a_step(self):
        session = self.main.session()
        answers = []
        self.main.at(after="provider:answer", do=lambda: answers.append(session.renew()))
        self.one.pass_time(120)                                     # a switch leaves a login alone that is brand-new
        self.main.use(self.home)
        self.assertEqual(answers, ["busy"])                         # AccountDeck held Claude Code's locks just then

    def test_a_locked_keychain(self):
        self.main.lock()
        self.assertIsNotNone(self.main.record(self.work))           # the vault key is already read
        with self.assertRaises(DeckError):
            self.main.engine.cli.adapter.current()
        self.main.restart()
        with self.assertRaises(DeckError):
            self.main.record(self.work)
        self.main.unlock()
        self.assertIsNotNone(self.main.record(self.work))

    def test_folders_put_back(self):
        self.main.engine.store.backup()
        before = self.main.copy()
        self.main.renew(self.home)
        self.main.session().renew()
        self.main.tick()
        item = self.main.item()
        self.main.stop()
        after = self.main.copy()
        self.main.put_back(before, "data")
        self.main.start()
        self.assertEqual(self.numbers(self.home), [1])
        self.assertEqual(self.main.item(), item)                    # the keychain and Claude Code's login stay
        self.main.stop()
        self.main.put_back(after, "whole")
        self.main.put_back(before, "database")
        self.main.start()
        self.assertEqual(self.numbers(self.home), [1, 2])
        self.main.stop()
        self.main.put_back(before, "whole")
        self.main.start()
        self.assertNotEqual(self.main.item(), item)
        self.main.stop()
        self.main.damage_database()
        self.main.start()                                           # AccountDeck's own code puts its backup back
        self.assertEqual(self.main.account(self.home)["label"], "home")
        self.assertTrue(list((self.main.paths.data_dir / "backups").glob("damaged-*")))

    def test_what_a_power_cut_takes_away(self):
        key = self.main.account(self.home)["id"]

        def rename(flush):
            self.main.engine.store.update(key, label="renamed")
            if flush:
                core.atomic_write(self.main.paths.data_dir / "anything", b"")
            core.atomic_write(self.main.paths.home / "the end", b"")
        for flush, label in ((False, "home"), (True, "renamed")):
            with self.subTest(flush=flush):
                with self.main.crash(before="file:home/the end", power=True):
                    rename(flush)
                self.main.start()
                self.assertEqual(self.main.account(self.home)["label"], label)
        with self.main.crash(before="file:home/the end"):           # AccountDeck's own crash takes nothing away
            rename(False)
            self.main.engine.store.update(key, label="again")

    def test_a_power_cut_that_takes_the_database_along(self):
        def make():
            rig = self.rig()
            rig.mac("Main").add("claude_cli", WORK)
            rig["Main"].engine.store.backup()
            return rig

        def back(rig, _last):                                       # Home's record is one that the backup doesn't know
            self.assertTrue(list((rig["Main"].paths.data_dir / "backups").glob("damaged-*")))
            self.assertEqual({row["label"] for row in rig["Main"].engine.store.accounts()} - {"home"}, {"work"})
            rig["Main"].renew(WORK)
        self.assertGreater(crash_everywhere(make, lambda rig: rig["Main"].add("claude_cli", HOME), back, power=True,
                                            meanwhile=(False,), between=Mac.damage_database), 2)

    def test_a_sweep_crashes_at_one_moment_in_four_and_at_each_of_a_short_scene(self):
        """`crash_everywhere` crashes the Mac at a scene's first moment and from there at one in 4, unless
        ACCOUNTDECK_RIG_EVERY gives another number (1: every one), and answers as many moments as when it crashes it at
        every one. A scene that leaves it three crashes or fewer so has every moment played. A failure names the
        switch."""
        def make():
            rig = self.rig()
            rig.mac("Main").add("claude_cli", WORK)
            return rig

        def sweep(every, act, then=lambda rig, last: crashed.append(last)):
            crashed.clear()
            with mock.patch("tests.link_rig.RIG_EVERY", every):
                return crash_everywhere(make, act, then, meanwhile=(False,)), list(crashed)

        def add(*names):                                            # five moments an account
            return lambda rig: [rig["Main"].add("claude_cli", name) for name in names]

        def second(rig, last):
            crashed.append(last)
            self.assertEqual(len(crashed), 1)
        crashed, four = [], add(HOME, "a@example.test", "b@example.test", "c@example.test")
        (moments, every_one), (strided, some) = sweep("1", four), sweep(None, four)
        self.assertEqual((strided, some), (moments, every_one[::4]))
        self.assertGreater(moments, 12)
        (moments, every_one), (strided, some) = sweep("1", add(HOME)), sweep(None, add(HOME))   # 1 and 5, then the rest
        self.assertEqual((strided, sorted(some)), (moments, sorted(every_one)))
        self.assertEqual(len(some), moments)
        with self.assertRaises(AssertionError) as caught:
            sweep(None, four, second)
        self.assertRegex(" ".join(caught.exception.__notes__),
                         r"after the step .* It was moment 5: .* ACCOUNTDECK_RIG_EVERY=1 crashes it at every one")

    def test_steps_that_fail(self):
        key, item = self.main.account(self.home)["id"], self.main.item()
        self.main.fail("vault:" + key)
        with self.assertRaises(OSError):
            self.main.engine.vault.put(key, {"not": "the same"})
        self.main.fail("db:accounts")
        with self.assertRaises(sqlite3.OperationalError):
            self.main.engine.store.update(key, label="renamed")
        self.main.engine.store.db.rollback()
        self.main.fail("keychain:" + ITEM)
        with self.assertRaises(DeckError):
            keychain.set(ITEM, "casey", "{}", keychain=self.main.keychain)
        for label in ("vault:" + key, "db:accounts", "keychain:" + ITEM):
            self.main.fail(label, on=False)
        self.main.renew(self.home)
        self.assertEqual((self.main.item(), self.numbers(self.home)), (item, [1, 2]))

    def test_the_whole_add(self):
        for email, restart in (("new@example.test", False), ("newer@example.test", True)):
            new = self.main.sign_in(email)
            if restart:                                             # ... and the window is known again
                self.main.restart()
            for place in ("a sign-in's own keychain item", f"{email.partition('@')[0]}'s saved record, v2"):
                self.assertEqual([one.place for one in self.main.copies() if one.sign_in is new], [place])
                self.main.tick()

    def test_the_whole_add_of_codex(self):
        """Also when AccountDeck ends after the person has signed in: before it saves the login, or right after that."""
        def signed_in():
            return any(self.main.paths.data_dir.glob("work/login-*/auth.json"))
        for name, step in (("one", None), ("two", {"before": "db:accounts"}), ("three", {"after": "vault:*"})):
            with self.subTest(step=step):
                if step is None:
                    self.main.sign_in(f"{name}@example.test", provider="codex")
                else:
                    with self.main.crash(**step, when=signed_in):
                        self.main.sign_in(f"{name}@example.test", provider="codex")
                    self.assertTrue(signed_in())
                    self.main.start()                               # and finds it in its folder
                self.assertEqual([one.place for one in self.main.copies()
                                  if one.sign_in is self.one.authority.sign_ins[-1]], [f"{name}'s saved record, v2"])

    def test_the_provider_takes_its_time(self):
        for seconds, took, lost in ((3, 3, False), (60, 5, True)):      # _refresh waits 5 s for an account not in use
            with self.subTest(seconds=seconds):
                before = self.one.clock()
                self.one.authority.next("slow", seconds=seconds)
                try:
                    self.main.renew(self.home)
                except DeckError:
                    pass
                self.assertEqual((self.one.clock() - before, self.one.where(self.home)["lost"]), (took, lost))
        self.one.check()                                            # SPEC §6.13 allows for it, outside a move
        with self.assertRaisesRegex(AssertionError, "no login of home's Claude Code sign-in 2 works any more"):
            self.one.nothing_lost()

    def numbers(self, who):
        return sorted({one.login for one in self.main.copies()
                       if one.sign_in is who and one.kind in ("record", "older")})

    def test_a_tick_is_over_when_its_jobs_are(self):
        """A switch and a repair run on a thread of their own. The same seed is the same run only if they are waited
        for, and a test has not to know of it."""
        again, session = self.main.sign_in(WORK), self.main.session()
        self.main.engine.cli.poll_enrollment()                      # the new sign-in of the account in use is saved ...
        session.clear()
        self.main.tick()                                            # ... and goes into Claude Code, which has none now
        self.assertEqual((self.main.live(), self.main.engine.runner.busy), (again.identity, False))
        self.assertEqual(self.main.live_login()["claudeAiOauth"],
                         self.main.record(again)["credentials"]["claudeAiOauth"])
        codex, other = self.main.add("codex", CODEX, live=True), self.main.add("codex", HOME)
        session = self.main.session("codex")
        self.main.confirm("switch", consent="idle", id=self.main.account(other)["id"])
        self.main.tick()                                            # a job that waits for a session holds up nothing
        self.assertEqual((self.main.live("codex"), self.main.engine.runner.busy), (codex.identity, True))
        session.end()
        self.main.tick()
        self.assertEqual((self.main.live("codex"), self.main.engine.runner.busy), (other.identity, False))

    def test_time_is_the_tests(self):
        laptop = self.one.mac("Laptop")
        laptop.sleep()
        laptop.skew = 30.0
        before = self.main.clock(), self.main.monotonic(), laptop.monotonic()
        self.one.pass_time(600)
        self.assertEqual((self.main.clock() - before[0], self.main.monotonic() - before[1]), (600, 600))
        self.assertEqual((laptop.monotonic() - before[2], laptop.clock() - self.main.clock()), (0, 30))
        self.assertFalse(laptop.tick())
        laptop.wake()
        self.assertTrue(laptop.tick())

    def test_claude_code_stamps_its_own_ends_by_its_mac_s_clock(self):
        """SPEC §0A A44 point 1: a login Claude Code gets itself (a sign-in typed in a terminal, the Add window, a
        session's renewal) ends by that Mac's own clock, as AccountDeck's renewals do: a day ahead, a day late. The
        provider's own end is by the true clock."""
        def ends(credentials):
            fields = credentials["claudeAiOauth"]
            return round(fields["expiresAt"] / 1000, 3), round(fields["refreshTokenExpiresAt"] / 1000, 3)

        access = self.one.authority.access["claude_cli"]
        for name, skew in (("Laptop", 86400.0), ("Air", 0.0)):
            with self.subTest(skew=skew):
                mac = self.one.mac(name)
                mac.skew = skew
                typed = mac.type_login("claude_cli", WORK)
                self.assertEqual(ends(mac.live_login()), (mac.clock() + access, typed.ends + skew))
                self.one.pass_time(600)
                self.assertEqual(mac.session().renew(), "saved")
                self.assertEqual(ends(mac.live_login()), (mac.clock() + access, typed.ends + skew))
                added = mac.sign_in(f"added-{name.lower()}@example.test")
                mac.tick()
                self.assertEqual(ends(mac.record(added)["credentials"]), (mac.clock() + access, added.ends + skew))

    def test_accounts_are_read_while_time_passes(self):
        """AccountDeck reads and renews by itself, however far apart a test's ticks are; and a sleep stays a sleep."""
        engine, uses = self.main.engine, self.one.authority.uses
        for step in (600, 3600):
            with self.subTest(step=step):
                before = len(uses)
                self.one.live(9 * 3600, step=step)                  # longer than an access token lasts
                self.assertGreater(len(uses), before)
        self.assertIsNone(engine.woke_at)
        self.main.sleep()
        self.one.pass_time(3600)
        self.main.wake()
        self.main.tick()
        self.assertEqual((engine.woke_at, engine.scheduler.planned(self.main.account(self.home)["id"])),
                         (self.main.clock(), self.main.clock() + 30))


class SessionTests(RigTestCase):
    """Running programs: what AccountDeck sees of them, and what they do with a login they remember."""

    def setUp(self):
        self.one = self.rig()
        self.main = self.one.mac("Main")
        self.work, self.home = self.main.add("claude_cli", WORK, live=True), self.main.add("claude_cli", HOME)

    def test_what_accountdeck_sees_of_each_kind(self):
        seen = {"terminal": "claude_foreign", "vscode": "claude_foreign", "unknown": "claude_unknown",
                "desktop": "claude_code", "codex": "codex_tui", "codex-daemon": "codex_daemon",
                "codex-server": "codex_app_server_child", "codex-app": "codex_desktop", "npm": "claude_script",
                "sdk": "claude_script"}
        for kind, shown in seen.items():
            with self.subTest(kind=kind):
                session = self.main.session(kind)
                rows = [row.kind for row in self.main.processes.snapshot() if row.pid == session.process.pid]
                self.assertEqual(rows, [shown])
                register = self.main.paths.claude_sessions / f"{session.process.pid}.json"
                self.assertEqual(register.exists(), kind in ("terminal", "npm", "sdk", "vscode", "desktop"))
                self.assertEqual(session.login is None, kind == "desktop" or session.provider == "codex")
                session.end()
                self.assertFalse(register.exists())
                self.assertEqual([row for row in self.main.processes.snapshot() if row.pid == session.process.pid], [])
        others = [self.main.processes.add_row(name, cmdline=f"{name} /srv/{script}").pid
                  for name, script in (("node", "server.js"), ("bun", "cli.js"), ("vim", "claude-code/cli.js"))]
        self.assertFalse([row for row in self.main.processes.snapshot() if row.pid in others])
        session = self.main.session("npm")
        session.end(clean=False)
        self.assertTrue((self.main.paths.claude_sessions / f"{session.process.pid}.json").exists())

    def test_a_session_renews_with_what_it_remembers(self):
        session = self.main.session()
        self.assertEqual(session.renew(), "saved")
        self.main.tick()
        self.main.use(self.home)
        self.assertEqual(session.renew(), "kept")                   # another login is stored by now
        self.assertEqual(self.main.live(), self.home.identity)
        self.assertEqual([str(one) for one in self.main.copies() if one.sign_in is self.work and one.works],
                         [f"Main: the memory of {session} (login {self.work.newest})"])
        for name, beside_it in ((False, self.home.email), (True, self.work.email)):
            session.write_back(name=name)
            account = read_json(self.main.paths.claude_user_config)["oauthAccount"]
            self.assertEqual((self.main.live(), account["emailAddress"]), (self.work.identity, beside_it))
        session.look()
        session.end()

    def test_a_session_whose_login_is_gone(self):
        """A move took the login out of Claude Code (SPEC §6.4 B3), or Claude Code cleared it itself, as it does with
        one whose renewal was refused. Another account's login stays, unless the test says otherwise."""
        session, other = self.main.session(), self.main.session()
        before = self.main.item()
        keychain.set(ITEM, "casey", credstore.encode({"mcpOAuth": {"a": "server"}}), keychain=self.main.keychain)
        self.assertEqual((self.main.live_login(), self.main.session().renew()), (None, "signed out"))
        self.assertEqual(session.renew(), "kept")                   # it goes on with what it remembers
        session.look()
        self.assertEqual(session.renew(), "signed out")
        with self.assertRaisesRegex(AssertionError, "has no login to write back"):
            session.write_back()
        keychain.set(ITEM, "casey", credstore.encode(before), keychain=self.main.keychain)
        self.assertEqual((self.main.session().renew(), self.main.live_login()), ("refused", None))      # used up by now
        self.assertEqual(self.main.item()["claudeAiOauth"], {"accessToken": "", "refreshToken": ""})
        self.main.store_login("claude_cli", self.main.record(self.home)["credentials"])
        self.assertEqual((other.renew(), self.main.live()), ("refused", self.home.identity))
        other.clear()
        self.assertIsNone(self.main.live())

    def test_a_session_that_writes_back_a_login_that_was_given_away(self):
        """The first review's way to two copies: Main gave the account away, and a session there still remembers it."""
        laptop = self.one.mac("Laptop")
        session = self.main.session()
        self.main.use(self.home)
        record, key = self.main.record(self.work), self.main.account(self.work)["id"]
        session_login, session.login = session.login, None          # passed over, as a check that can't see it would
        self.main.engine.store.update(key, owner="moved")
        self.main.engine.vault.remove(key)
        laptop.engine.cli.save(record, source="enrollment")
        self.one.check()
        session.login = session_login
        with self.assertRaisesRegex(AssertionError, "can be used on two Macs(?s:.*)the memory of a terminal session"):
            self.one.check()
        for name in (True, False):
            session.write_back(name=name)
            with self.assertRaisesRegex(AssertionError, "Main: Claude Code's keychain item"):
                self.one.check()
        with self.assertRaisesRegex(AssertionError, r"a terminal session \(pid \d+\) on Main used login \d of work's"):
            session.renew()
        self.one.authority.faults.clear()


@unittest.skipUnless(hasattr(LinkStore, "next_epoch"), "the short task for the link's foundation has not landed")
class LinkTests(RigTestCase):
    """The Macs linked, and sign-ins that move between them: quiet while the rules are kept, and what is said of each
    rule left out."""

    def linked(self, carrier="memory", *, moves=SmallMoves, **options):
        rig = self.rig(moves=moves, **options)
        rig.link(rig.mac("Main"), rig.mac("Laptop"), carrier=carrier)
        return rig, rig["Main"], rig["Laptop"]

    def assertDropped(self, mac, *reasons):
        """Why notes were dropped there. Only the stand-in keeps that; the real service logs it."""
        if self.service is RigLink:
            self.assertEqual(set(mac.link.dropped), set(reasons))

    def test_what_a_service_makes_for_itself(self):
        """The real one makes its keyring and its moves by the names that link/service.py has for them."""
        rig, main, _laptop = self.linked()
        ring = service.Keyring(main.paths.data_dir)
        self.assertEqual((ring.load(), service.Moves), (main.link.keyring.load(), SmallMoves))
        self.assertIsNotNone(ring.load())
        with self.subTest("the same tests on another service"):
            other = type("Other", (RigLink,), {})
            self.assertTrue(issubclass(type("OnOther", (LinkTests,), {"service": other})().rig().service, other))

    def test_there_and_back_over_each_carrier(self):
        for carrier in CARRIERS:
            with self.subTest(carrier=carrier):
                rig, main, laptop = self.linked(carrier)
                for provider, email in (("claude_cli", WORK), ("codex", CODEX)):
                    who = main.add(provider, email)
                    rig.lend(who, laptop)
                    self.assertEqual((rig.where(who)["on"], len(rig.where(who)["under way"])), ([], 1))
                    rig.run()
                    self.assertEqual(rig.where(who)["on"], ["Laptop"])
                    laptop.renew(who)
                    rig.give_back(who)
                    rig.run()
                    self.assertEqual((rig.where(who)["on"], main.move_state(who), laptop.move_state(who)),
                                     (["Main"], "took", "took"))
                rig.nothing_lost()

    def test_the_same_seed_is_the_same_run(self):
        def played(seed):
            rig, main, laptop = self.linked(seed=seed)
            accounts = main.add("claude_cli", WORK), main.add("codex", CODEX)
            rig.hub.drop(0.3)
            rig.hub.duplicate(0.3)
            rig.hub.reorder(2)
            for _ in range(5):
                who = rig.random.choice(accounts)
                on = rig.where(who)["on"]
                if on:
                    rig.lend(who, laptop) if on == ["Main"] else rig.give_back(who)
                rig.live(900, step=300)
            rig.hub.drop(0)
            rig.live(700, step=300)
            rig.nothing_lost()
            self.assertEqual([len(rig.where(who)["on"]) for who in accounts], [1, 1])
            return list(rig.steps), [(note.at, note.mac, note.data[:core_header]) for note in rig.notes]
        core_header = 64                                            # group, Macs and number; the rest is sealed anew
        first = played(5)
        self.assertEqual(played(5), first)
        self.assertNotEqual(played(6), first)

    def test_a_crash_at_every_step(self):
        def scene(provider):
            rig, main, laptop = self.linked()
            main.add(provider, WORK)
            return rig

        def lent(rig):
            rig.lend(rig.authority.sign_ins[0], rig["Laptop"])
            rig.run()

        def settled(rig, last):
            where = rig.where(rig.authority.sign_ins[0])
            # Only the moment between the provider's answer and the next write may cost the sign-in (SPEC §6.13).
            self.assertEqual((len(where["on"]), where["lost"]), (0, True) if last == "provider:answer" else (1, False))
        # The giver starts again when the others have gone on, the receiver at once.
        for provider, on, meanwhile in (("claude_cli", "Main", True), ("codex", "Laptop", False)):
            with self.subTest(provider=provider, on=on):
                crashes = crash_everywhere(lambda: scene(provider), lent, settled, on=on, meanwhile=(meanwhile,))
                self.assertGreaterEqual(crashes, 8)

    def test_rules_left_out(self):
        """SPEC §6.1's rules, each missing once. The first is the first review's F1, with a session that remembers."""
        def remembered(moves, **answer):
            rig, main, laptop = self.linked(moves=moves)
            work, home = main.add("claude_cli", WORK, live=True), main.add("claude_cli", HOME)
            session = main.session()
            main.tick()
            main.use(home)
            if answer:
                rig.authority.next(**answer)
            rig.lend(work, laptop)
            rig.run()
            self.assertEqual((rig.where(work)["on"], session.renew()), (["Laptop"], "refused"))

        def lent(moves):
            rig, main, laptop = self.linked(moves=moves)
            rig.lend(main.add("claude_cli", WORK), laptop)
            rig.run()

        def answer_lost(moves):
            rig, main, laptop = self.linked(moves=moves)
            work = main.add("claude_cli", WORK)
            rig.lend(work, laptop)
            main.turn()
            rig.hub.drop(1)
            laptop.turn()
            laptop.turn()
            rig.hub.drop(0)
            main.link.send_soon()
            rig.run()
            self.assertEqual(rig.where(work)["on"], ["Laptop"])

        def crashed(moves):
            rig, main, laptop = self.linked(moves=moves)
            codex = main.add("codex", CODEX)
            with main.crash(after="note:ctl"):
                rig.lend(codex, laptop)
                rig.run()
            rig.run()
            main.start()
            rig.run()
            self.assertEqual(rig.where(codex)["on"], ["Laptop"])

        def refused(moves):
            rig, main, laptop = self.linked(moves=moves)
            work = main.add("claude_cli", WORK)
            rig.authority.refuse(work.identity, "Laptop")           # SPEC §12's check 1, failing
            rig.lend(work, laptop)
            rig.run()
            self.assertEqual((rig.where(work)["on"], laptop.move_state(work)), (["Main"], "declined"))
        for rule, play, words in (
                ("put back what comes back", refused, "work's Claude Code sign-in 1 is lost. It was still in: "
                                                      "Main: the record link-out-"),
                ("seal fresh", remembered, r"Main gave work's .* away \(its move is sent\) and can still use it(?s:.*)"
                                           "the memory of a terminal session"),
                ("freeze", lent, r"Main gave work's .* and can still use it(?s:.*)work's saved record, v2"),
                ("decide once", answer_lost, "Laptop used login 2 of work's .*, though a newer one is kept"),
                ("wait for the answer", crashed, "codex's Codex sign-in 1 can be used on two Macs")):
            with self.subTest(rule=rule):
                play(SmallMoves)
                self.caught(words, play, type("Broken", (SmallMoves,), {"without": rule}))
        with self.subTest("a renewal that leaves the old login valid"):         # the second review's N10
            self.caught("can still use it(?s:.*)the memory of", remembered, HastyMoves, step="kept", mac="Main")

    def test_a_session_writes_back_what_was_given_away(self):
        """SPEC §6.1's rule 3, both ways: with the account's name beside the login a rule that asks whose name it is
        looks as good as one that knows the login."""
        def played(moves, name):
            rig, main, laptop = self.linked(moves=moves)
            work, home = main.add("claude_cli", WORK, live=True), main.add("claude_cli", HOME)
            session = main.session()
            main.tick()
            main.use(home)
            rig.lend(work, laptop)
            rig.run()
            session.write_back(name=name)
            self.assertEqual(main.live(), work.identity)
            rig.live(60)
            self.assertEqual((main.live(), rig.where(work)["on"]), (home.identity, ["Laptop"]))
        by_name = type("ByName", (SmallMoves,), {"without": "known by its fingerprint"})
        for moves, name in ((SmallMoves, True), (SmallMoves, False), (by_name, True)):
            with self.subTest(moves=moves.__name__, name=name):
                played(moves, name)
        self.caught("Claude Code on Main has login 1 of work's Claude Code sign-in 1, which Main gave away, and "
                    "AccountDeck left it there", played, by_name, False)

    def test_a_session_writes_back_what_was_put_away(self):
        """A put-away login was never used up (SPEC §6.14), so this one works. It is a ghost all the same; and it may
        come back into use, though its move stays `retired`."""
        def played(moves):
            rig, main, laptop = self.linked(moves=moves)
            own, home = laptop.add("claude_cli", WORK, live=True), laptop.add("claude_cli", HOME)
            session = laptop.session()
            laptop.tick()
            laptop.use(home)
            row, record = laptop.account(own), laptop.record(own)
            move = put_away(laptop, row)
            rig.live(60)                                            # the session knows it, and that is no fault
            session.write_back(name=False)
            rig.live(60)
            self.assertEqual(laptop.live(), home.identity)
            laptop.engine.vault.put(row["id"], record)
            laptop.engine.store.update(row["id"], owner="v2")
            laptop.engine.vault.remove("link-retired-" + move)
            rig.live(60)
            self.assertEqual(rig.where(own), {"on": ["Laptop"], "under way": [], "put away": [], "lost": False})
        played(SmallMoves)
        self.caught("Claude Code on Laptop has login 1 of work's Claude Code sign-in 1, which Laptop put away, and",
                    played, type("ByName", (SmallMoves,), {"without": "known by its fingerprint"}))

    def test_a_sign_in_that_ends_on_the_mac_that_has_it(self):
        """What it costs if Claude takes a used-up login for a theft (SPEC §6.13, and check 9 of §12): Work is on the
        Laptop, and a session on Main renews with what it remembers."""
        def played(*gone):
            rig, main, laptop = self.linked(reuse="end")
            work, home = main.add("claude_cli", WORK, live=True), main.add("claude_cli", HOME)
            session = main.session()
            main.tick()
            main.use(home)
            rig.lend(work, laptop)
            rig.run()
            rig.may_lose(*(one for one in (work, home) if one.email in gone))
            self.assertEqual(session.renew(), "refused")
            rig.run()
            return rig, work
        self.caught(r"work's Claude Code sign-in 1 died on Laptop, because a terminal session \(pid \d+\) on Main "
                    r"used login 1 again(?s:.*)Laptop: work's saved record, v2 \(login 3, over\)", played)
        rig, work = played(WORK)                                    # and to count what it costs
        self.assertEqual([(one.sign_in, one.mac, one.on) for one in rig.deaths], [(work, "Main", ["Laptop"])])
        with self.assertRaisesRegex(AssertionError, "no login of work's .* works any more: login 1 was used twice"):
            rig.nothing_lost()

    def test_a_move_that_does_not_wait_for_the_provider(self):
        """SPEC §6.1: in a move a renewal waits 30 s. Giving up after 5 loses a sign-in that need not be lost."""
        def played(moves):
            rig, main, laptop = self.linked(moves=moves)
            work = main.add("claude_cli", WORK)
            rig.authority.next("slow", seconds=20)
            try:
                rig.lend(work, laptop)
            except DeckError:
                pass
            rig.check()
            self.assertEqual(main.move_state(work), "sent")
        played(SmallMoves)
        self.caught("work's Claude Code sign-in 1 is lost. It was still in: Main: work's saved", played, HastyMoves)

    def test_the_last_note_of_a_mac_that_left(self):
        """SPEC §6.8, and the second review's N51. A lend it never read comes back; the account alone doesn't tell, as
        the Laptop has a sign-in of it too. And a Main Mac that was put back whole hears nothing else from it."""
        def leaves(rig, laptop):
            laptop.link.unlinked = True
            laptop.link.send_soon()
            laptop.turn()
            laptop.stop()

        def unread(moves):
            rig, main, laptop = self.linked(moves=moves)
            work = main.add("claude_cli", WORK)
            laptop.add("claude_cli", WORK)
            rig.partition(main, laptop)
            rig.lend(work, laptop)
            leaves(rig, laptop)
            rig.partition(main, laptop, on=False)
            rig.run()
            self.assertEqual((rig.where(work)["on"], main.move_state(work)), (["Main"], "returned"))

        def put_back(moves):
            rig, main, laptop = self.linked(moves=moves)
            codex, saved = main.add("codex", CODEX), main.copy()
            rig.lend(codex, laptop)
            rig.run()
            main.stop()
            main.put_back(saved, "whole")
            leaves(rig, laptop)
            main.start()
            rig.run()
            self.assertEqual((rig.where(codex)["on"], len(rig.where(codex)["put away"])), (["Laptop"], 1))
        for play, rule, words in (
                (unread, "kept with its epoch", "Main takes work's Claude Code sign-in 1 for taken, and Laptop never"),
                (put_back, "its own goes by the epoch", "codex's Codex sign-in 1 can be used on two Macs")):
            with self.subTest(rule=rule):
                play(SmallMoves)
                self.caught(words, play, type("Broken", (SmallMoves,), {"without": rule}))

    def test_what_a_linked_mac_knows(self):
        """The deck, as far as the moves read it (SPEC §5.1, §6.11, §6.14), and whether the other Macs are there: at any
        step of `live`, and when notes get lost. Moves that ask for the current deck each tick get it."""
        asked = []

        class Asking(SmallMoves):
            def tick(self, now, machine):
                super().tick(now, machine)
                link = self.service
                asked.append((self.mac.name, link.role == "main" or link.deck_is_current(),
                              *(link.there(peer["mac"]) for peer in self.store.peers())))
        rig, main, laptop = self.linked(moves=Asking)
        air = rig.mac("Air")
        rig.link(main, air)
        work, codex = main.add("claude_cli", WORK), main.add("codex", CODEX)
        rig.lend(work, laptop)

        def live(seconds, step):
            asked.clear()
            rig.live(seconds, step=step)
            self.assertNotIn(False, [there for _name, _current, *others in asked for there in others])
            return {name for name, current, *_others in asked if current}

        def told(mac, who):
            names = {one["mac"]: one["name"] for one in mac.link.deck["macs"]}
            account, = (one for one in mac.link.deck["accounts"] if one["provider"] == who.provider)
            link = account["link"]
            return (names.get(link["holder"]), link["status"], link["dead"], link["sure"], account["health"],
                    account["credential"]["expires_at"])
        for step in (10, 60, 3600, 86400):
            with self.subTest(step=step):
                self.assertEqual(live(max(step, 60), step), {"Main", "Laptop", "Air"})
                for mac in (laptop, air):
                    self.assertEqual(told(mac, work), ("Laptop", "lent", False, True, "ok",
                                                       laptop.account(work)["expires_at"]))
                    self.assertEqual(told(mac, codex), ("Main", "held", False, True, "ok",
                                                        main.account(codex)["expires_at"]))
        work.ended = "by its owner"
        live(9 * 3600, 3600)                                        # an access token lasts 8 hours: now it shows
        self.assertEqual(told(air, work)[:5], ("Laptop", "lent", True, True, "needs_signin"))
        self.assertTrue(main.link.dead(protocol.account_ref(*work.account)))
        rig.lend(codex, laptop)
        rig.hub.drop(1)
        live(60, 10)                                                # so long the last answer counts as recent
        self.assertEqual((live(60, 10), told(air, codex)[0]), ({"Main"}, "Main"))
        rig.hub.drop(0)
        self.assertEqual((live(400, 10), told(air, codex)[:2]), ({"Main", "Laptop", "Air"}, ("Laptop", "lent")))

    def test_a_note_that_does_not_follow_its_shape(self):
        """A real Mac drops it without a word, and then nothing of that Mac gets through any more."""
        def played(email):
            rig, _main, laptop = self.linked()
            holding = {"provider": "codex", "identity": "1", "main_id": None, "epoch": 1, "status": "adopted",
                       "keep": False, "idle_s": 0, "login_ends_at": None, "health": "ok", "email": email}
            laptop.link.moves.holdings = lambda: [holding]
            laptop.link.send_soon()
            rig.run()
        played(None)
        self.caught(r"Main got a ctl that doesn't follow its shape \(payload.holdings\[0\].email", played, "")

    def test_a_power_cut_right_after_a_note(self):
        """The second review's N11: the note is out, and the commit before it is not on the disk yet."""
        class Hasty(RigLink):
            def barrier(self):
                pass

        def play(service):
            rig, main, laptop = self.linked(service=service)
            codex = main.add("codex", CODEX)
            with main.crash(after="note:ctl", power=True):
                rig.lend(codex, laptop)
                rig.run()
            rig.run()                                               # the Laptop takes it meanwhile
            main.start()
            rig.run()
            self.assertEqual(rig.where(codex)["on"], ["Laptop"])
        play(RigLink)
        self.caught("codex's Codex sign-in 1 can be used on two Macs", play, Hasty)

        def everywhere(service):                                    # the same, wherever the power goes
            def make():
                self.linked(service=service)[1].add("codex", CODEX)
                return Rig._open

            def lent(rig):
                rig.lend(rig.authority.sign_ins[0], rig["Laptop"])
                rig.run()
            return crash_everywhere(make, lent, lambda rig, _last: rig.nothing_lost(), meanwhile=(True,), power=True)
        self.assertGreater(everywhere(RigLink), 6)
        self.caught("codex's Codex sign-in 1 can be used on two Macs", everywhere, Hasty)

    def test_folders_and_macs_put_back(self):
        """Moves that put nothing right: what has to be noticed is there to be noticed, and when."""
        class Forgetful(SmallMoves):
            def restore(self, standing):
                self.standing = standing

        def play(provider, what, on):
            rig, main, laptop = self.linked(moves=Forgetful)
            who, mac = main.add(provider, WORK), rig[on]
            if on == "Laptop":
                rig.lend(who, laptop)
                rig.run()
            saved = mac.copy()
            rig.lend(who, laptop) if on == "Main" else rig.give_back(who)
            rig.run()
            mac.stop()
            mac.put_back(saved, what)
            mac.start()                                             # a data folder is judged from here on ...
            self.assertEqual(what, "whole")
            mac.renew(who)
            self.assertFalse(mac.link.fresh(rig["Laptop" if on == "Main" else "Main"].id))
            rig.run()                                               # ... a whole Mac once it has heard from the other
        self.caught("work's Codex sign-in 1 can be used on two Macs", play, "codex", "data", "Main")
        self.caught("Main goes on with a used-up login of work's", play, "claude_cli", "data", "Main")
        self.caught("work's Codex sign-in 1 can be used on two Macs", play, "codex", "data", "Laptop")
        self.caught("Main goes on with a used-up login of work's", play, "codex", "whole", "Laptop")

    def test_a_restore_that_throws_the_only_copy_away(self):
        """The second review's N9: the folder is from when Work was on its way out, and its record is only in link-out.
        Since then it came back, and Main's newer folder is gone."""
        class Careful(SmallMoves):
            def restore(self, standing):
                for move in self.store.moves(open_only=True):
                    row, out = self.engine.store.find(move["provider"], move["identity"]), "link-out-" + move["id"]
                    if self.without != "keep the only copy":
                        self.vault.put(row["id"], self.vault.get(out)["record"])
                    with self.store.transaction():
                        self.store.set_move(move["id"], "returned")
                        self.store.update_account(row["id"], owner="v2")
                    self.vault.remove(out)
                known = self.service.keyring.load_ledger()          # and nothing is sent before the two are in line
                self.store.raise_seq_block(known.seq_block)
                self.store.set_meta(ledger=known.ledger)

        def put_back(moves):
            rig, main, laptop = self.linked(moves=moves)
            work = main.add("claude_cli", WORK)
            rig.authority.refuse(work.identity, "Laptop")
            rig.lend(work, laptop)
            saved = main.copy()
            rig.run()
            self.assertEqual(rig.where(work)["on"], ["Main"])
            main.stop()
            main.put_back(saved)
            self.assertEqual((rig.where(work)["on"], len(rig.where(work)["under way"])), ([], 1))
            return rig

        def back(rig, _last=None):
            self.assertEqual(rig.where(rig.authority.sign_ins[0])["on"], ["Main"])

        def play(moves):
            rig = put_back(moves)
            rig["Main"].start()
            back(rig)
        play(Careful)
        self.caught("is lost. It was still in: Main: the record link-out-", play,
                    type("Careless", (Careful,), {"without": "keep the only copy"}))
        # ... and when that start is cut short itself, anywhere.
        self.assertGreater(crash_everywhere(lambda: put_back(Careful), lambda rig: rig["Main"].start(), back,
                                            meanwhile=(False,)), 2)

    def test_a_folder_from_before_the_end_of_its_link(self):
        """What was on its way then, of an account the folder has no row for, is lost as SPEC §6.13 tells. In a link it
        is a fault, and so it is with a row."""
        class Moves(SmallMoves):
            def restore(self, standing):                            # every open move of the folder ends
                for move in self.store.moves(open_only=True):
                    self.vault.remove("link-out-" + move["id"])
                    self.store.set_move(move["id"], "forgotten")
                if standing.keys == "none":
                    self.service.keyring.forget(self.store)

        def play(*, ended=True, row=False):
            rig, _main, laptop = self.linked(moves=Moves)
            codex = laptop.add("codex", CODEX)
            rig.give_back(codex)                                    # and the Main Mac never hears of it
            if not row:
                laptop.engine.store.remove(laptop.account(codex)["id"])
            saved = laptop.copy()
            laptop.link.raise_ledger()
            if ended:
                laptop.link.keyring.forget(laptop.link.store)
            laptop.stop()
            laptop.put_back(saved)
            laptop.start()
            self.assertTrue(rig.where(codex)["lost"])
            self.assertEqual(laptop.link.role, "standalone")
        play()
        for how in ({"ended": False}, {"row": True}):
            with self.subTest(**how):
                self.caught("codex's Codex sign-in 1 is lost. It was still in: Laptop: the record link-out-", play,
                            **how)

    def copied(self, **options):
        """A Laptop with two accounts in use, and an Air set up from it, on which AccountDeck has not started yet."""
        rig, main, laptop = self.linked(**options)
        work, codex = main.add("claude_cli", WORK), main.add("codex", CODEX)
        for who in (work, codex):
            rig.lend(who, laptop)
        rig.run()
        laptop.use(work)
        laptop.use(codex)
        laptop.session().renew()                                    # and Claude Code moves its login to the keychain
        laptop.tick()
        return rig, laptop, rig.mac("Air", copy_of=laptop.copy(), start=False), work, codex

    @staticmethod
    def freeze(mac, *accounts):
        for who in accounts:
            row = mac.account(who)
            mac.engine.store.update(row["id"], owner="moved", flags={**row["flags"], "copied": "Laptop"})

    def test_a_copied_mac(self):
        """The second review's N1 and N20: one Mac's disk and keychain on other hardware, and both Macs run."""
        rig, laptop, air, work, codex = self.copied()
        rig.check()                                                 # nothing of AccountDeck's has run there yet
        with self.assertRaisesRegex(AssertionError, "can be used on two Macs(?s:.*)Air: (work|codex)'s saved record"):
            air.start()
        self.assertEqual((air.id, air.record(work)), (laptop.id, laptop.record(work)))
        self.assertNotEqual(air.hardware, laptop.hardware)
        self.freeze(air, work, codex)                               # what AccountDeck's first start there has to do ...
        program = air.session("codex")
        for who, app in ((work, "Claude Code"), (codex, "Codex")):
            for _ in range(2):
                air.tick()                                          # ... and within two ticks
            with self.assertRaisesRegex(AssertionError, f"{app} on Air has login .* of {who}, which came with a copy"):
                air.tick()
            if who is work:
                keychain.delete(ITEM, "casey", keychain=air.keychain)
                program.end()                                       # until then Codex's login had to wait
        (air.paths.codex_home / "auth.json").unlink()
        rig.live(60)
        self.assertEqual([len(rig.where(who)["put away"]) for who in (work, codex)], [1, 1])
        laptop.stop()
        air.engine.store.update(air.account(codex)["id"], owner="v2")           # Use Them Here
        with self.assertRaisesRegex(AssertionError, "codex's Codex sign-in 2 can be used on two Macs"):
            rig.check()                                             # a Mac that is off still has what it has
        self.freeze(air, codex)
        laptop.gone()
        air.engine.store.update(air.account(codex)["id"], owner="v2")
        rig.live(60)
        self.assertEqual((rig.where(codex)["on"], rig.where(work)["on"]), (["Air"], []))
        air.engine.vault.remove(air.account(work)["id"])
        with self.assertRaisesRegex(AssertionError, "work's Claude Code sign-in 1 is lost. It was still in: Air: "):
            rig.check()                                             # the last one there is, though nobody used it

    def test_a_switch_record_on_a_copied_mac(self):
        """§0A A32 point 1 (worded anew at 16:58). F3 and F4 take the login that came with a copy out of its app in a
        switch, and until that is over the switch's record holds the login the app had; a start rolls it back. The rig
        passes over that record while the Mac is still a copied Mac (`link_meta.copied`) and the switch is not over:
        with the login still in the app, and right after the app was cleared, before the commit. Over, it is judged as
        any finished switch's record, which no Recover rolls back. Unfinished on a Mac that is no copy any more, it is a
        second copy like any other."""
        rig, laptop, air, work, codex = self.copied()
        with self.assertRaisesRegex(AssertionError, "can be used on two Macs"):
            air.start()
        self.freeze(air, work, codex)                               # what F1 does
        air.link.store.set_meta(copied={"mac": laptop.id, "at": 0, "hw": air.hardware, "cleaned": False,
                                        "live": {}, "decided": False})
        switch = {"status": "prepared", "kind": "cli_switch", "link_move": "copied", "before": air.item()}
        name = "transaction-copy-out-claude"                        # F3's own, link/copied.py TAKE_OUT

        def judged():
            return [(one.sign_in, one.usable, one.judged) for one in air.copies() if one.kind == "transaction"]
        air.plant(name, switch)
        rig.check()                                                 # the login is still in the app
        self.assertEqual(judged(), [(work, True, False)])
        keychain.delete(ITEM, "casey", keychain=air.keychain)       # F3 has cleared the app, and not committed yet
        rig.check()
        self.assertEqual(judged(), [(work, True, False)])
        air.plant(name, {**switch, "status": "complete"})           # the switch is over
        rig.check()
        self.assertEqual(judged(), [(work, False, True)])
        air.plant(name, switch)
        air.link.store.set_meta(copied=None)                        # unfinished, and the Mac is no copy any more
        with self.assertRaisesRegex(AssertionError, "work's Claude Code sign-in 1 can be used on two Macs(?s:.*)"
                                                    "Air: the record of a switch"):
            rig.check()

    def test_a_switch_record_on_a_copied_mac_that_is_never_over(self):
        """REVIEW-CODE-2 R2-2: F3's switch whose roll back fails at every pass would keep the copied login in Claude
        Code for good while its record holds up the look for a ghost. It holds it up for COPY_OUT_TICKS ticks; then the
        login still in the app fails the look, as it does without a record. Another switch that isn't over holds the
        look up as before."""
        rig, laptop, air, work, codex = self.copied()
        with self.assertRaisesRegex(AssertionError, "can be used on two Macs"):
            air.start()
        self.freeze(air, work, codex)                               # what F1 does
        air.link.store.set_meta(copied={"mac": laptop.id, "at": 0, "hw": air.hardware, "cleaned": False,
                                        "live": {}, "decided": False})
        (air.paths.codex_home / "auth.json").unlink()               # F4 is over: only Claude Code's look counts here
        switch = {"status": "prepared", "kind": "cli_switch", "link_move": "copied", "before": air.item()}
        air.plant("transaction-copy-out-claude", switch)           # F3 began, and its roll back never works
        for _ in range(COPY_OUT_TICKS + 2):
            air.tick()
        with self.assertRaisesRegex(AssertionError, "Claude Code on Air has login .* of work's Claude Code sign-in 1, "
                                                    "which came with a copy of Laptop"):
            air.tick()
        air.engine.vault.remove("transaction-copy-out-claude")
        own = air.add("claude_cli", HOME)                           # the Air's own, made there
        air.plant("transaction-of-another-switch", {**switch, "link_move": None, "before": air.record(own)})
        for _ in range(COPY_OUT_TICKS + 4):
            air.tick()                                              # not F3's: it holds the look up while it lasts

    def test_a_copied_mac_is_silent_in_the_link_it_came_with(self):
        """SPEC §6.11: its database names that link until a join is through, and a join opens a carrier before that."""
        class Frozen(SmallMoves):
            def freeze_copy(self, standing):
                mac = self.mac
                for row in self.engine.store.accounts():
                    self.engine.store.update(row["id"], owner="moved", flags={"copied": "Laptop"})
                keychain.delete(ITEM, "casey", keychain=mac.keychain)
                (mac.paths.codex_home / "auth.json").unlink()
                out = {app: {"state": "none", "account": None} for app in protocol.LINK_PROVIDERS}
                self.store.set_meta(copied={"mac": "Laptop", "at": 0, "hw": mac.hardware, "cleaned": True, "live": out,
                                            "decided": False})
        rig, laptop, air, work, codex = self.copied(moves=Frozen)
        check = RigLink.standing
        copied = mock.patch.object(RigLink, "standing", lambda link: dataclasses.replace(
            check(link), **({"keys": "copied"} if link.mac is air else {})))        # until the keyring can tell (P1)

        def spoken():
            return air.link.role, {note.slot for note in rig.notes if note.mac == "Air"}
        with contextlib.nullcontext() if KEYRING_KNOWS_THE_HARDWARE else copied:
            air.start()
            air.link.connect(rig.open_carrier(air, {"kind": "memory"}, group=laptop.link.store.meta("group"),
                                              member=laptop.id, token=None))
            air.link.send_soon()
            air.turn()
        self.assertEqual((air.link.store.role(), air.id, spoken()), ("linked", laptop.id, ("standalone", set())))
        if KEYRING_KNOWS_THE_HARDWARE:
            rig.link(rig["Main"], air)                              # and under an id of its own it speaks
            self.assertNotEqual(air.id, laptop.id)
            self.assertEqual(spoken(), ("linked", {"join", "ctl"}))
            self.assertEqual([rig.where(who)["on"] for who in (work, codex)], [["Laptop"], ["Laptop"]])

    def test_what_was_under_way_on_a_copied_mac(self):
        """SPEC §6.11, F2. AccountDeck keeps full paths of a sign-in window's folder and of the files a switch replaced.
        On real Macs they are the same; here the copy needs its own, or it would reach for the other Mac's."""
        rig, _main, laptop = self.linked()
        home = laptop.sign_in(HOME)                                 # the window is closed, its login not taken yet
        air = rig.mac("Air", copy_of=laptop.copy(), start=False)
        laptop.tick()
        with self.assertRaisesRegex(AssertionError, "home's Claude Code sign-in 1 can be used on two Macs"):
            air.start()
        rig.excused.add(home)
        air.tick()                                                  # today it takes the login as if it were its own
        self.assertEqual([one.place for mac in (laptop, air) for one in mac.copies()], ["home's saved record, v2"] * 2)

        rig, _main, laptop = self.linked()
        codex, two = laptop.add("codex", CODEX, live=True), laptop.add("codex", "two@example.test")
        rig.excused.update((codex, two))
        with laptop.crash(after="file:home/.codex/auth.json"):
            laptop.use(two)
        air = rig.mac("Air", copy_of=laptop.copy())
        air.confirm("recover", provider="codex")
        self.assertEqual((air.live("codex"), laptop.live("codex")), (codex.identity, two.identity))

    def test_another_macs_folder(self):
        """The second review's N48: the Air was once set up from the Laptop, so it has the same vault key, and somebody
        puts the Laptop's AccountDeck folder of today on it by hand."""
        rig = self.rig(moves=SmallMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        laptop.plant("anything", {})                                # its first record: that makes the key
        air = rig.mac("Air", copy_of=laptop.copy())
        rig.link(main, laptop, air)
        work = main.add("claude_cli", WORK)
        rig.lend(work, laptop)
        rig.run()
        air.stop()
        air.put_back(laptop.copy())
        rig.check()                                                 # AccountDeck's next start there has to notice
        with self.assertRaisesRegex(AssertionError, "can be used on two Macs(?s:.*)Air: work's saved record, v2"):
            air.start()
        self.freeze(air, work)
        rig.check()
        self.assertEqual((rig.where(work)["on"], len(rig.where(work)["put away"])), (["Laptop"], 1))

    def test_claude_code_goes_on_with_a_copied_login(self):
        """The second review's N41: on a copied Mac Claude Code renews the login that came along, before AccountDeck is
        opened there. Nobody can keep it from that, so it is nobody's fault, and the copy then has the only one. SPEC
        §6.11: that is the copied Mac's own sign-in now, saved, and it works."""
        def played(forgets=None):
            rig, laptop, air, work, codex = self.copied()
            session = air.session()
            self.assertEqual(session.renew(), "saved")
            with self.assertRaises(DeckError):
                laptop.renew(work)                                  # used up over there, and no fault of the Laptop's
            with self.assertRaisesRegex(AssertionError, "codex's Codex sign-in 2 can be used on two Macs"):
                air.start()
            self.freeze(air, work, codex)
            (air.paths.codex_home / "auth.json").unlink()
            if forgets == "to save it":                             # that start had put the live login into the record
                air.plant(air.account(work)["id"], laptop.record(work))
            keychain.delete(ITEM, "casey", keychain=air.keychain)
            rig.check()
            self.assertEqual(len(rig.where(work)["put away"]), 1)
            self.assertEqual(session.renew(), "kept")               # it still remembers it, and goes on
            session.write_back(name=False)
            if forgets != "that it may come back":
                row = air.account(work)
                air.engine.vault.put(row["id"], {**air.record(work), "credentials": air.item()})
                air.engine.store.update(row["id"], owner="v2", flags={})
            rig.live(60)
            self.assertEqual((rig.where(work)["on"], laptop.account(work)["owner"]), (["Air"], "v2"))
        played()
        self.caught(r"Claude Code on Air has login \d of work's Claude Code sign-in 1, which came with a copy of "
                    "Laptop", played, forgets="that it may come back")
        self.caught("work's Claude Code sign-in 1 is lost. It was still in: Air: ", played, forgets="to save it")

    def test_a_cut_is_lifted_also_once_one_of_the_two_has_left(self):
        """`partition(on=False)` lifts the cut that `partition` made also when one of the two Macs has left its link
        since: its `id` is None then, as after Unlink, and the ids the cut was made by count."""
        rig, main, laptop = self.linked()
        rig.partition(main, laptop)
        self.assertEqual(rig.hub._cut, {frozenset((main.id, laptop.id))})
        laptop.stop()
        laptop._id = None                       # as once Unlink has taken the link's tables there
        rig.partition(main, laptop, on=False)
        self.assertEqual(rig.hub._cut, set())

    def test_notes_held_back_refused_and_repeated(self):
        rig, main, laptop = self.linked()
        work = main.add("claude_cli", WORK)
        rig.partition(main, laptop)
        rig.lend(work, laptop)
        rig.run()
        self.assertEqual((main.move_state(work), laptop.move_state(work)), ("sent", None))
        laptop.speaks = (2, 2)                                      # an AccountDeck of another time
        rig.partition(main, laptop, on=False)
        rig.run()
        self.assertDropped(laptop, "version")
        self.assertIsNone(laptop.move_state(work))
        laptop.speaks = None
        main.link.send_soon()
        rig.hub.fail_next("unreachable", 2)
        rig.run()
        self.assertEqual((main.move_state(work), laptop.move_state(work)), ("took", "took"))
        rig.give_back(work)
        rig.run()
        laptop.restart()
        rig.run()
        laptop.link.dropped = []
        for note in [note for note in rig.notes if note.slot in ("ctl", "deck")]:
            rig.replay(note)
            rig.run()
        self.assertDropped(laptop, "seq")
        self.assertEqual(rig.where(work)["on"], ["Main"])

    def test_a_locked_keychain_and_a_full_disk_in_a_move(self):
        rig, main, laptop = self.linked()
        work = main.add("claude_cli", WORK)
        main.at(after="vault:link-out-*", do=main.lock)
        sent = len(rig.notes)
        with self.assertRaises(DeckError):
            rig.lend(work, laptop)
        rig.run()
        self.assertEqual((main.move_state(work), len(rig.notes)), ("sent", sent))   # no note before the ledger item
        main.unlock()                                               # and then it goes on by itself
        laptop.fail("vault:link-in-*")
        with self.assertRaises(OSError):
            rig.run()
        self.assertEqual((laptop.move_state(work), rig.where(work)["on"]), ("taking", []))
        laptop.fail("vault:link-in-*", on=False)
        main.link.send_soon()
        rig.run()
        self.assertEqual(rig.where(work)["on"], ["Laptop"])

    def test_a_start_with_a_locked_keychain(self):
        rig, main, laptop = self.linked()
        main.stop()
        main.lock()
        main.start()
        rig.run()
        self.assertEqual((main.link.role, main.link.fresh(laptop.id)), ("standalone", False))
        main.unlock()
        main.tick()
        rig.run()
        self.assertEqual((main.link.role, main.link.fresh(laptop.id)), ("main", True))

    def test_three_macs(self):
        rig, main, laptop = self.linked()
        air = rig.mac("Air")
        rig.link(main, air)
        work = main.add("claude_cli", WORK)
        for mac in (laptop, air, laptop):
            rig.lend(work, mac)
            rig.run()
            self.assertEqual(rig.where(work)["on"], [mac.name])
            rig.give_back(work)
            rig.run()
        rig.nothing_lost()


if __name__ == "__main__":
    unittest.main()
