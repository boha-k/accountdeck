"""The carriers without a relay (SPEC §4.10, §4.12): a shared folder, where a note is there whole or not at all and
nothing but this link's own files counts, and the hub in memory, whose faults come again with the same seed."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
import unittest
from unittest import mock

from tests import helpers  # noqa: F401  (turns safe mode on)

from accountdeck.link.carrier import CarrierError, FolderCarrier, MemoryCarrier, MemoryHub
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
            self.main.put(AIR, "ctl", b"for the Air")
            self.main.put(PRO, "deck", b"deck")
            self.assertEqual(waiting.result(), [(MAIN, "deck", b"deck")])
            waiting = pool.submit(notes, self.pro, 20)
            self.pro.close()
            self.assertEqual(waiting.result(), [])
            self.assertLess(time.monotonic() - started, 5)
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
