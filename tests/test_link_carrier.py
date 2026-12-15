"""The carriers without a relay (SPEC §4.10, §4.12): a shared folder, where a note is there whole or not at all and
nothing but this link's own files counts, and the hub in memory, whose faults come again with the same seed."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import helpers  # noqa: F401  (turns safe mode on)

from accountdeck.link import carrier as carrier_module
from accountdeck.link.carrier import (FOLDER_FETCH_BYTES, FOLDER_FETCH_MAX, LINK_JSON_MAX, CarrierError,
                                      FolderCarrier, MemoryCarrier, MemoryHub)
from accountdeck.link.protocol import NOTE_MAX

GROUP, MAIN, PRO, AIR = "ab" * 16, "a1" * 16, "b2" * 16, "c3" * 16


def notes(carrier, wait=0):
    return [(item.sender, item.slot, item.note) for item in carrier.fetch(wait)]


def in_memory(hub):
    """The carriers of two new Macs on `hub`."""
    return [MemoryCarrier(hub, GROUP, secrets.token_hex(16)) for _ in range(2)]


def fate(seed, carriers=in_memory):
    """What two Macs are given of 40 notes each way, when a third of them go wrong. Who puts first is left to chance."""
    hub = MemoryHub(seed=seed)
    hub.drop(0.3)
    hub.duplicate(0.3)
    hub.reorder(3)
    main, pro = carriers(hub)
    given = ([], [])
    for n in range(40):
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda pair: pair[0].put(pair[1].mac, "ctl", bytes([n])), ((main, pro), (pro, main))))
        for carrier, got in zip((main, pro), given):
            got.append([item.note[0] for _ in range(2) for item in carrier.fetch(0)])
    return given


class CarrierTestCase(unittest.TestCase):
    def refused(self, call, *args):
        with self.assertRaises(CarrierError) as caught:
            call(*args)
        return caught.exception.kind


class FolderCarrierTests(CarrierTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="ad2-folder-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.main, self.pro = (FolderCarrier(self.root, GROUP, mac) for mac in (MAIN, PRO))
        self.main.create_group("")
        self.link = self.root / "AccountDeck2 Link abababab"
        self.slots = self.link / "slots"

    def test_the_latest_note_wins_and_is_given_once(self):
        self.assertEqual(json.loads((self.link / "link.json").read_text()), {"api": 1, "group": GROUP})
        self.assertEqual(notes(self.pro), [])
        for slot, note in (("ctl", b"one"), ("deck", b"deck"), ("ctl", b"two")):
            self.main.put(PRO, slot, note)
            time.sleep(0.002)                                # so their order shows in the files' times
        self.assertEqual(sorted(path.name for path in self.slots.iterdir()),
                         [f"{MAIN}~{PRO}~ctl.note", f"{MAIN}~{PRO}~deck.note"])
        first = self.pro.fetch(25)
        self.assertEqual([(item.sender, item.slot, item.note) for item in first],
                         [(MAIN, "deck", b"deck"), (MAIN, "ctl", b"two")])
        self.assertEqual(notes(self.pro), [])
        self.main.put(PRO, "ctl", b"two")                    # the same bytes are a new note all the same
        [again] = self.pro.fetch(0)
        self.assertGreater(again.version, first[-1].version)
        self.assertEqual(len(notes(FolderCarrier(self.root, GROUP, PRO))), 2)        # all there is, after a restart
        self.pro.put(MAIN, "ctl", b"back")
        self.assertEqual(notes(self.main), [(PRO, "ctl", b"back")])

    def test_a_write_that_dies_leaves_the_note_before_it(self):
        self.main.put(PRO, "ctl", b"whole")
        with mock.patch("os.replace", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(self.refused(self.main.put, PRO, "ctl", b"never seen"), "unreachable")
        self.assertEqual([path.name for path in self.slots.iterdir()], [f"{MAIN}~{PRO}~ctl.note"])
        left, fresh = self.slots / (".tmp-" + "0" * 16), self.slots / (".tmp-" + "1" * 16)
        for path in (left, fresh):                           # this Mac or another one was killed while it wrote
            path.write_bytes(b"hal")
        os.utime(left, (time.time() - 3700,) * 2)
        self.assertEqual(notes(self.pro), [(MAIN, "ctl", b"whole")])
        self.assertEqual((left.exists(), fresh.exists()), (False, True))

    def test_only_whole_files_with_exactly_this_macs_names_are_read(self):
        name = f"{MAIN}~{PRO}~ctl"
        for other in (f"{name} 2.note", f"{name} (conflicted copy).note", f".{name}.note.icloud", f"{name}.note.tmp",
                      f"{MAIN}~{AIR}~ctl.note", f"{MAIN}~{PRO}~other.note", f"x{name}.note", f"{name}.note\n"):
            (self.slots / other).write_bytes(b"not for the Pro")
        (self.slots / f"{AIR}~{PRO}~ctl.note").symlink_to(self.link / "link.json")
        os.mkfifo(self.slots / f"{AIR}~{PRO}~deck.note")
        (self.slots / f"{AIR}~{PRO}~join.note").mkdir()
        (self.slots / f"{MAIN}~{PRO}~deck.note").write_bytes(bytes(NOTE_MAX + 1))
        (self.slots / f"{MAIN}~{PRO}~welcome.note").write_bytes(b"")
        self.assertEqual(notes(self.pro), [])
        invite = "invite-" + "0" * 16
        FolderCarrier(self.root, GROUP, invite).put(PRO, "join", b"let me in")
        self.assertEqual(notes(self.pro), [(invite, "join", b"let me in")])
        for recipient, slot, note in (("../x", "ctl", b"x"), (PRO, "../x", b"x"), (PRO, "ctl", b"")):
            self.assertRaises(ValueError, self.main.put, recipient, slot, note)
        self.assertEqual(self.refused(self.main.put, PRO, "ctl", bytes(NOTE_MAX + 1)), "too_large")

    def test_the_folder_must_be_there_and_be_this_links(self):
        for root in (self.root / "not mounted", self.root):  # no such folder, and one without this link in it
            stray = FolderCarrier(root, "cd" * 16, PRO)
            for call in ((stray.fetch, 0), (stray.put, MAIN, "ctl", b"x")):
                self.assertEqual(self.refused(*call), "unreachable")
            self.assertEqual((stray.health()["ok"], stray.health()["detail"]), (False, "unreachable"))
        self.assertEqual(self.refused(FolderCarrier(self.root / "not mounted", GROUP, MAIN).create_group, ""),
                         "unreachable")
        self.assertEqual([path.name for path in self.root.iterdir()], [self.link.name])      # nothing was made up
        self.assertTrue(self.pro.health()["ok"])
        self.main.put(PRO, "ctl", b"x")
        note = self.slots / f"{MAIN}~{PRO}~ctl.note"
        note.chmod(0)                                        # another Mac's account keeps it to itself
        self.assertEqual(self.refused(self.pro.fetch, 0), "unreachable")
        note.chmod(0o644)
        self.assertEqual(len(notes(self.pro)), 1)
        for text in ('{"api": 1, "group": "%s"}' % AIR, '{"api": 2, "group": "%s"}' % GROUP, "[]", "{"):
            (self.link / "link.json").write_text(text)
            self.assertEqual(self.refused(self.pro.fetch, 0), "protocol")
            self.assertEqual(self.refused(self.main.create_group, ""), "protocol")
        self.pro.close()
        self.assertEqual((self.pro.fetch(0), self.refused(self.pro.put, MAIN, "ctl", b"x")), ([], "unreachable"))

    # Whoever can write to the shared folder (SECURITY-1 S6): none of it may hang AccountDeck, fill its memory, or
    # reach outside the link's folder.
    def test_link_json_is_read_as_a_note_is(self):
        made, elsewhere = self.link / "link.json", self.root / "elsewhere.json"
        elsewhere.write_bytes(made.read_bytes())                 # what a link would lead to passes as this link's
        self.addCleanup(unblock, made)
        calls = ((self.pro.fetch, 0), (self.main.put, PRO, "ctl", b"x"), (self.main.create_group, ""))
        for kind in ("a pipe", "a link", "too long", "nested 100,000 deep"):
            made.unlink()
            if kind == "a pipe":
                os.mkfifo(made)
            elif kind == "a link":
                made.symlink_to(elsewhere)
            elif kind == "too long":
                made.write_text(json.dumps({"api": 1, "group": GROUP, "more": "x" * LINK_JSON_MAX}))
            else:
                made.write_text("[" * 100_000 + "]" * 100_000)
            for call in calls:
                self.assertEqual(soon(self, *call), "protocol", (kind, call[0].__name__))
            self.assertEqual(soon(self, self.pro.health)["detail"], "protocol", kind)
        made.unlink()
        made.write_bytes(elsewhere.read_bytes())
        self.assertEqual(notes(self.pro), [])
        # Nesting deeper than Python goes: no link.json within the limit does here, on a smaller stack one might.
        with mock.patch.object(carrier_module, "json", SimpleNamespace(loads=mock.Mock(side_effect=RecursionError),
                                                                dumps=json.dumps)):
            for call in calls:
                self.assertEqual(self.refused(*call), "protocol", call[0].__name__)
            self.assertEqual(self.pro.health()["detail"], "protocol")

    def test_no_folder_of_the_link_is_followed(self):
        other = self.root / "another folder of this Mac's"
        other.mkdir()
        old = other / (".tmp-" + "0" * 16)
        old.write_bytes(b"its owner's own file")
        os.utime(old, (time.time() - 7200,) * 2)
        (other / f"{MAIN}~{PRO}~ctl.note").write_bytes(b"not the link's")
        there = sorted(other.iterdir())
        self.slots.rmdir()
        self.slots.symlink_to(other)
        for call in ((self.main.put, PRO, "deck", b"x"), (self.pro.fetch, 0), (self.main.create_group, "")):
            self.assertEqual(self.refused(*call), "protocol", call[0].__name__)
        self.assertEqual(self.pro.health()["detail"], "protocol")
        self.assertEqual(sorted(other.iterdir()), there)          # nothing written there, nothing deleted
        self.slots.unlink()
        self.slots.write_bytes(b"")                              # a file where the folder was
        self.assertEqual(self.refused(self.pro.fetch, 0), "protocol")
        self.slots.unlink()
        self.link.rename(self.root / "moved")
        self.link.symlink_to(self.root / "moved")                # the link's own folder
        self.assertEqual(self.refused(self.main.put, PRO, "ctl", b"x"), "protocol")
        self.link.unlink()
        (self.root / "moved").rename(self.link)
        self.main.put(PRO, "ctl", b"through the chosen folder")
        chosen = Path(tempfile.mkdtemp(prefix="ad2-chosen-"))
        self.addCleanup(os.rmdir, chosen)
        (chosen / "Shared").symlink_to(self.root)                # the folder the owner chose may be a link
        self.addCleanup((chosen / "Shared").unlink)
        through = FolderCarrier(chosen / "Shared", GROUP, PRO)
        self.assertEqual(notes(through), [(MAIN, "ctl", b"through the chosen folder")])

    def test_one_fetch_reads_so_much_and_strangers_are_forgotten(self):
        made_up = [self.slots / f"{secrets.token_hex(16)}~{PRO}~ctl.note" for _ in range(FOLDER_FETCH_MAX + 6)]
        for path in made_up:
            path.write_bytes(b"made up")
        self.main.put(PRO, "deck", b"the real one")
        # Told whom it may hear from, it reads nobody else's file: however many there are, they delay no note.
        self.assertEqual(notes(FolderCarrier(self.root, GROUP, PRO, senders=lambda: {MAIN})),
                         [(MAIN, "deck", b"the real one")])
        given = [notes(self.pro) for _ in range(3)]
        self.assertEqual([len(some) for some in given], [FOLDER_FETCH_MAX, 7, 0])
        self.assertEqual(sum(some.count((MAIN, "deck", b"the real one")) for some in given), 1)
        many = FOLDER_FETCH_BYTES // NOTE_MAX
        large = [self.slots / f"{secrets.token_hex(16)}~{PRO}~deck.note" for _ in range(many + 2)]
        for path in large:
            path.write_bytes(bytes(NOTE_MAX))
        self.assertEqual([len(notes(self.pro)) for _ in range(3)], [many, 2, 0])
        self.assertEqual(len(self.pro._seen), len(made_up) + len(large) + 1)
        for path in made_up + large:
            path.unlink()
        self.assertEqual(notes(self.pro), [])
        self.assertEqual(list(self.pro._seen), [f"{MAIN}~{PRO}~deck.note"])      # forgotten with their files
        # And it keeps nothing of one.
        invite = "invite-" + "0" * 16
        for sender in (AIR, invite, *(secrets.token_hex(16) for _ in range(20))):
            (self.slots / f"{sender}~{PRO}~join.note").write_bytes(b"knock")
        told = FolderCarrier(self.root, GROUP, PRO, senders=lambda: {MAIN, invite})
        self.assertEqual(notes(told), [(MAIN, "deck", b"the real one"), (invite, "join", b"knock")])
        self.assertEqual(sorted(told._seen), sorted([f"{MAIN}~{PRO}~deck.note", f"{invite}~{PRO}~join.note"]))
        with mock.patch.object(carrier_module, "FOLDER_LOOK_MAX", 5):    # however many files a folder has
            self.assertLessEqual(len(notes(FolderCarrier(self.root, GROUP, PRO))), 5)


def soon(test, call, *args):
    """What `call` answers, or the kind of its CarrierError, within 5 s; one that waits longer fails `test`."""
    answered = []

    def run():
        try:
            answered.append(call(*args))
        except CarrierError as exc:
            answered.append(exc.kind)
    thread = threading.Thread(target=run, name="ad2-test-soon", daemon=True)
    thread.start()
    thread.join(5)
    test.assertFalse(thread.is_alive(), f"{call.__name__} still waits")
    return answered[0]


def unblock(path):
    """Ends a read that waits on the pipe at `path`, if one does: it finds the end of it."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
    except OSError:
        pass


class MemoryHubTests(CarrierTestCase):
    def setUp(self):
        self.hub = MemoryHub(seed=7)
        self.main, self.pro, self.air = (MemoryCarrier(self.hub, GROUP, mac) for mac in (MAIN, PRO, AIR))

    def test_a_fetch_waits_for_a_note_or_for_close(self):
        self.main.put(PRO, "ctl", b"one")
        self.main.put(PRO, "ctl", b"two")
        self.assertEqual(notes(self.pro), [(MAIN, "ctl", b"two")])
        with ThreadPoolExecutor(1) as pool:
            started = time.monotonic()
            waiting = pool.submit(notes, self.pro, 20)
            time.sleep(0.1)                                 # it is waiting by then: the note has to wake it
            self.main.put(AIR, "ctl", b"for the Air")
            self.main.put(PRO, "deck", b"deck")
            self.assertEqual(waiting.result(), [(MAIN, "deck", b"deck")])
            waiting = pool.submit(notes, self.pro, 20)
            time.sleep(0.1)                                 # and here close has to
            self.pro.close()
            self.assertEqual(waiting.result(), [])
            self.assertLess(time.monotonic() - started, 10)     # neither fetch waits out its 20 s
        self.assertEqual(self.refused(self.pro.put, MAIN, "ctl", b"x"), "unreachable")

    def test_the_faults(self):
        self.hub.drop(1)
        self.main.put(PRO, "ctl", b"lost")
        self.hub.drop(0)
        self.assertEqual(notes(self.pro), [])

        self.hub.duplicate(1)
        self.main.put(PRO, "ctl", b"twice")
        given = [notes(self.pro) for _ in range(3)]
        self.assertEqual(given, [[(MAIN, "ctl", b"twice")]] * 2 + [[]])
        self.hub.duplicate(0)

        self.hub.reorder(2)
        seen = []
        for n in range(30):
            self.main.put(PRO, "ctl", bytes([n]))
            first, then = notes(self.pro), notes(self.pro)
            self.assertEqual(first, [(MAIN, "ctl", bytes([n]))])
            seen += [n - note[0] for _sender, _slot, note in then]
        self.assertEqual(set(seen), {1, 2})                  # how much older: never more than the window
        self.hub.reorder(0)

        self.hub.partition(MAIN, PRO)
        for note in (b"first", b"last"):
            self.main.put(PRO, "ctl", note)
            self.pro.put(MAIN, "ctl", note)
            self.air.put(PRO, "ctl", note)                   # the Pro's count goes on without the Main Mac
            self.assertEqual(notes(self.pro), [(AIR, "ctl", note)])
        self.assertEqual(notes(self.main), [])
        self.hub.partition(MAIN, PRO, on=False)
        self.assertEqual((notes(self.pro), notes(self.main)), ([(MAIN, "ctl", b"last")], [(PRO, "ctl", b"last")]))

        self.hub.fail_next("gone", 2)
        self.assertEqual(self.refused(self.pro.put, MAIN, "ctl", b"x"), "gone")
        self.assertEqual(self.main.health()["detail"], "gone (410)")
        self.assertEqual(notes(self.main), [])

    def test_a_seed_brings_the_same_faults_again(self):
        once = fate(1)
        self.assertEqual(fate(1), once)                      # with other ids and other threads
        self.assertNotEqual(fate(2), once)
        self.assertNotEqual(once[0], once[1])                # each direction has a fate of its own


if __name__ == "__main__":
    unittest.main()
