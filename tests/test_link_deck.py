"""The deck the Main Mac builds (SPEC §5.1), on the real LinkService in the rig of made-up Macs (tests/link_rig.py)."""
from tests.link_rig import RigTestCase        # first: it turns safe mode on

import copy
import unittest

from accountdeck.link import deck, protocol
from accountdeck.link.service import LinkService
from tests.test_link_rig import CODEX, SmallMoves


class RefusedMoves(SmallMoves):
    """A Linked Mac whose look at the Codex sign-in in its own auth.json the provider refused, while its access token had
    more than an hour left: its holdings say `refused` (§0A A29 point 1)."""

    def holdings(self):
        return [{**one, "health": "refused"} if one["provider"] == "codex" else one for one in super().holdings()]


class DeckTests(RigTestCase):
    service = LinkService

    def test_a_refused_look_is_not_dead(self):
        """§0A A29 point 1: the Main Mac never counts it as `dead`, goes on naming the Mac that has the account, and its
        deck says `refused`, with a health of `ok`: the page shows it as any reading that failed. The Linked Mac's
        moves read `link.refused` (T1, P3)."""
        rig = self.rig(moves=RefusedMoves)
        main, laptop = rig.mac("Main"), rig.mac("Laptop")
        rig.link(main, laptop)
        codex = main.add("codex", CODEX)
        rig.lend(codex, laptop)
        laptop.link.send_soon()
        rig.run()
        ref = protocol.account_ref(*codex.account)
        self.assertEqual((main.link.dead(ref), main.link.refused(ref)), (False, True))
        main.engine.snapshot()                  # Engine.raw is the newest state's (§5.1), as _new_deck reads it
        made = deck.build_deck(main.engine, main.engine.raw, laptop.link.store.meta("mac"))
        row, = (one for one in made["accounts"] if one["provider"] == "codex")
        self.assertEqual((row["health"], row["link"]["dead"], row["link"]["holder"]),
                         ("ok", False, laptop.link.store.meta("mac")))
        self.assertIs(row["link"]["refused"], True)
        sent = copy.deepcopy({**made, **protocol.base(mac=main.link.store.meta("mac"), name="Main", app="2.4.0")})
        taken = protocol.check("deck", sent)            # a receiver takes the key, also before its schema names it
        self.assertEqual([one["link"]["refused"] for one in taken["accounts"] if one["provider"] == "codex"], [True])


if __name__ == "__main__":
    unittest.main()
