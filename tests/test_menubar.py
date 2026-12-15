"""The menu bar's commands go to the Mac whose section they stand in (DESIGN §6.3, SPEC §8.4). A menu line that switched
the Mac you sit at when it said the Main Mac, or the other way round, would switch the wrong account: these tests press
the lines of the made-up states every Mac shows, through a fake engine and a fake menu bar, and read what was asked.
"""
import os
import unittest

os.environ["ACCOUNTDECK_SAFE_MODE"] = "1"

from accountdeck import fixtures  # noqa: E402
from accountdeck.core import DeckError  # noqa: E402
from accountdeck.platform import menubar  # noqa: E402

NOW = fixtures.BASE_NOW


def states(scenario):
    """(this Mac's state, the Main Mac's view or None), as `engine.snapshot` and `snapshot(main=True)` give them."""
    own = fixtures.example_state(scenario, NOW)
    if own["link"]["role"] != "linked":
        return own, None
    main = next(mac["ref"] for mac in own["link"]["macs"] if mac["role"] == "main")
    return own, fixtures.example_state(scenario, NOW, mac=main)


def lines(items):
    """Every line of the menu, submenus included, as (text, item)."""
    for item in items:
        yield item.text, item
        yield from lines(item.submenu)


class FakeBar:
    """The StatusBar seam: an alert is answered by `answer` (the index of the pressed button), and what it showed is kept."""

    hours24 = True

    def __init__(self, answer=0):
        self.answer, self.prompts = answer, []

    def alert(self, prompt):
        self.prompts.append(prompt)
        return self.answer

    def dark(self):
        return False

    def __getattr__(self, name):       # set_title, set_tooltip, set_image, set_menu, remove
        return lambda *args, **kwargs: None


class FakeEngine:
    """Plans every switch and records each action with its body."""

    def __init__(self, own, main):
        self.own, self.main, self.asked, self.pending = own, main, [], None
        self.clock = lambda: NOW

    def snapshot(self, rev=None, *, main=False):
        return self.main if main else self.own

    def action(self, name, body):
        self.asked.append((name, dict(body)))
        if name == "switch-plan":
            view = self.main if body.get("mac") else self.own
            row = next(a for a in view["accounts"] if a["id"] == body["id"])
            current = next((a for a in view["accounts"] if a["provider"] == row["provider"] and a.get("active")), None)
            return {"plan": {"plan_id": "pl_1", "provider": row["provider"], "target": {"id": row["id"], "label": row["label"]},
                             "current": current and {"id": current["id"], "label": current["label"]},
                             "running": {}, "blockers": [], "warnings": []}}
        if name in ("switch", "link-borrow", "link-accept"):
            return {}
        raise DeckError("Not in this test.", "invalid")


def bar_on(scenario, answer=0, change=None):
    own, main = states(scenario)
    if change:
        change(own)
    engine, bar = FakeEngine(own, main), FakeBar(answer)
    menu = menubar.MenuBar(engine, bar, sink=None, open_url=lambda url: None, quit=lambda: None)
    menu._read_state()
    items, targets = menubar.menu_model(menu.state, NOW, main=menu.main)
    return menu, engine, bar, items, targets


def press(menu, targets, item):
    menu._command(item.command, targets)


class WhichMac(unittest.TestCase):
    def test_a_switch_in_the_main_macs_section_goes_to_the_main_mac_and_names_it(self):
        menu, engine, bar, items, targets = bar_on("link-linked")
        main = next(mac for mac in menu.state["link"]["macs"] if mac["role"] == "main")
        studio = next(item for _, item in lines(items) if item.text.startswith(f"Switch {main['name']}’s Terminals To"))
        start = items.index(next(i for i in items if i.header and i.text.startswith(main["name"])))
        ours = next(i for i in items[start:] if i.submenu and i.text.startswith("Claude Code"))
        entry = next(e for e in ours.submenu if e.command and not e.checked)
        self.assertIn(studio, ours.submenu)
        press(menu, targets, entry)
        asked = [(name, body.get("mac")) for name, body in engine.asked]
        self.assertEqual(asked, [("switch-plan", main["ref"]), ("switch", main["ref"])])
        self.assertTrue(bar.prompts[0].title.startswith(f"Switch {main['name']}’s terminals to "), bar.prompts[0].title)
        self.assertEqual(bar.prompts[0].buttons[0], ("now", f"Switch on {main['name']}"))

    def test_a_switch_in_this_macs_section_borrows_here_and_never_switches_the_main_mac(self):
        menu, engine, bar, items, targets = bar_on("link-linked")
        me = menu.state["link"]["this_mac"]["name"]
        start = items.index(next(i for i in items if i.header and i.text.startswith(f"{me} · This Mac")))
        ours = next(i for i in items[start:] if i.submenu and i.text.startswith("Claude Code"))
        entry = next(e for e in ours.submenu if e.command and not e.checked and not e.text.startswith(("Give Back", "Keep")))
        press(menu, targets, entry)
        self.assertEqual([name for name, _ in engine.asked], ["link-borrow"])
        self.assertNotIn("mac", engine.asked[0][1])
        self.assertTrue(bar.prompts[0].title.startswith(f"Switch {me}’s terminals to "), bar.prompts[0].title)

    def test_cancel_asks_nothing(self):
        menu, engine, bar, items, targets = bar_on("link-linked", answer=1)      # the second button: Cancel
        start = next(n for n, i in enumerate(items) if i.header)
        ours = next(i for i in items[start:] if i.submenu and i.text.startswith("Claude Code"))
        press(menu, targets, next(e for e in ours.submenu if e.command and not e.checked))
        self.assertEqual([name for name, _ in engine.asked], ["switch-plan"])

    def test_nothing_of_the_main_mac_is_offered_while_requests_cant_go(self):
        for scenario in ("link-offline", "link-update-linked"):
            with self.subTest(scenario):
                _menu, _engine, _bar, items, targets = bar_on(scenario)
                remote = [args for kind, args in targets.values() if args.get("mac")]
                self.assertEqual([args for args in remote if args.get("name") or args.get("id")], [])

    def test_the_update_is_offered_once_and_checks_first_when_none_is_known(self):
        """A Mac that must update says so in its own section, as its own list does now, and the menu's own update line
        gives way (DESIGN §0 point 25). Pressed before this Mac has heard of the release, it checks first, as the window's
        Update… does."""
        def runs_update(item, targets):
            return item.command in (menubar.UPDATE, menubar.CHECK_UPDATES) or targets.get(item.command, ("",))[0] == "update"

        for scenario, said in (("link-update-linked", "Update AccountDeck on MacBook Pro…"), ("link-update", "Check for Updates…")):
            with self.subTest(scenario):
                menu, _engine, _bar, items, targets = bar_on(scenario)
                self.assertEqual([text for text, item in lines(items) if runs_update(item, targets)], [said])
                # One thing needs the owner, said in both lists: counted once.
                self.assertTrue(menubar.tooltip(menu.state, NOW, menu.main).startswith("1 thing needs you."))
        menu, engine, bar, items, targets = bar_on("link-update-linked", answer=1)          # Cancel
        press(menu, targets, next(item for _, item in lines(items) if runs_update(item, targets)))
        self.assertEqual((engine.asked, [prompt.title for prompt in bar.prompts]), ([], ["Update to AccountDeck 2.5.0?"]))
        unheard = lambda own: own["update"].update(available=False, latest="2.4.0", status="current")    # noqa: E731
        menu, engine, bar, items, targets = bar_on("link-update-linked", change=unheard)
        press(menu, targets, next(item for _, item in lines(items) if runs_update(item, targets)))
        self.assertEqual(engine.asked, [("check-update", {})])

    def test_a_copied_mac_offers_both_ways_out_or_neither(self):
        _menu, _engine, _bar, items, _targets = bar_on("link-copied")
        texts = [text for text, _ in lines(items)]
        both = [text for text in texts if text.startswith(("Use ", "Link to a Main Mac"))]
        self.assertEqual(len(both), 2, texts)


    def test_an_account_another_mac_added_is_offered_by_its_email_with_its_remove_or_not_at_all(self):
        def waiting(email, apps=("codex",)):
            def change(own):
                for app in apps:
                    account = next(a for a in own["accounts"] if a["provider"] == app)
                    where = "there"
                    own["needs"]["items"].insert(0, {
                        "key": f"added:{app}:{account['id']}", "kind": "added", "level": "warn", "provider": app, "account": account["id"],
                        "args": {"mac": "MacBook Pro", "email": email, "label": account["label"], "main": "Mac Studio", "at": None},
                        "actions": [{"id": "accept", "type": "action", "name": "link-accept", "args": {"provider": app, "ids": [account["id"]]},
                                     "where": where, "primary": False},
                                    {"id": "remove", "type": "sheet", "name": "remove", "args": {"provider": app, "id": account["id"]},
                                     "where": where, "primary": False}]})
                    own["needs"]["count"] += 1
            return change

        def offered(items):
            return {text: item for text, item in lines(items) if "delta@example.test" in text}

        menu, engine, _bar, items, targets = bar_on("link-main", change=waiting("delta@example.test"))
        self.assertEqual(sorted(offered(items)), ["Remove delta@example.test…", "Use delta@example.test Here"])
        press(menu, targets, offered(items)["Use delta@example.test Here"])
        account = next(a for a in menu.state["accounts"] if a["provider"] == "codex")
        self.assertEqual(engine.asked, [("link-accept", {"provider": "codex", "ids": [account["id"]]})])
        # The same e-mail for a Claude and a ChatGPT login: each pair says its app, and each accepts its own account.
        menu, engine, _bar, items, targets = bar_on("link-main", change=waiting("delta@example.test", ("codex", "claude_cli")))
        both = offered(items)
        self.assertEqual(sorted(both), ["Remove delta@example.test (Claude Code)…", "Remove delta@example.test (Codex)…",
                                        "Use delta@example.test Here (Claude Code)", "Use delta@example.test Here (Codex)"])
        press(menu, targets, both["Use delta@example.test Here (Claude Code)"])
        account = next(a for a in menu.state["accounts"] if a["provider"] == "claude_cli")
        self.assertEqual(engine.asked, [("link-accept", {"provider": "claude_cli", "ids": [account["id"]]})])
        _menu, _engine, _bar, items, _targets = bar_on("link-main", change=waiting(None))
        self.assertEqual([text for text, _ in lines(items) if text.startswith(("Use ", "Remove "))], [])


class WhatTheMenuSays(unittest.TestCase):
    """The menu follows the window (DESIGN §0 point 24): a line is off only where the window's button is, and says why in
    the window's words."""

    def test_a_line_that_is_off_says_why(self):
        # While a Claude Desktop switch waits, the server takes no other action (operations.py): once, in each header.
        _menu, _engine, _bar, items, _targets = bar_on("attention")
        for app in ("Claude Code:", "Codex:", "Antigravity:"):
            submenu = next(item for text, item in lines(items) if text.startswith(app)).submenu
            self.assertEqual(submenu[0].text, "Switching waits for the Claude Desktop switch to finish")
            self.assertEqual([item.text for item in submenu[1:] if item.enabled and not item.checked], [])
        # One line off, for its own reason, in its row's words.
        _menu, _engine, _bar, items, _targets = bar_on("link-main")
        texts = [text for text, _ in lines(items)]
        self.assertIn("Kappa · held by MacBook Air", texts)
        self.assertIn("Codex spare · moving to MacBook Pro…", texts)
        _menu, _engine, _bar, items, _targets = bar_on("link-added")
        self.assertIn("Lambda · added on MacBook Pro", [text for text, _ in lines(items)])

    def test_a_reason_that_covers_the_list_is_said_once(self):
        # As the window says it over the list (DESIGN §0 point 28): in the header and on no line, which keeps only what
        # sets it apart. A copy that only the account in use came with covers nothing.
        def submenu(scenario, line):
            _menu, _engine, _bar, items, _targets = bar_on(scenario)
            return [item.text for item in next(item for text, item in lines(items) if text.startswith(line)).submenu]

        said = submenu("link-restored", "Claude Code: Gamma")             # This Mac's; the Main Mac's has Alpha in use
        self.assertEqual(said[0], "Claude Code sign-ins from Mac Studio didn’t work on this Mac")
        self.assertEqual([text for text in said[1:] if "didn’t work" in text], [])
        self.assertIn("Alpha · in use on Mac Studio", said)
        self.assertIn("Zeta · signed out", said)
        said = submenu("link-copied", "Claude Code:")
        self.assertEqual(said[0], "The sign-ins copied from MacBook Pro are off here")
        self.assertEqual([text for text in said[1:] if "copied" in text], [])
        self.assertEqual(submenu("link-copied", "Codex:")[0], "Switch Codex To")

    def test_a_mac_that_cant_be_reached_is_not_counted(self):
        """The dot and the tooltip count as the window does (DESIGN §0 point 26): a Mac that can't be reached has no number
        there, in the picker or in the line under its name, so neither what it last said nor that it can't be reached is
        counted. The page check that sets the two side by side is check-e4's `together`."""
        def gone(name, needs):
            def change(own):
                next(mac for mac in own["link"]["macs"] if mac["name"] == name).update(state="offline", needs=needs)
            return change

        def said(scenario, change):
            menu, *_ = bar_on(scenario, change=change)
            return menubar.ring_for(menu.state, NOW, menu.main).dot, menubar.tooltip(menu.state, NOW, menu.main)

        # On the Main Mac, MacBook Air last said that one thing needs the owner there, and nothing else does.
        dot, tip = said("link-main", gone("MacBook Air", 1))
        self.assertEqual((dot, tip.startswith("1 thing needs you")), (False, False), tip)
        # A Linked Mac whose Main Mac can't be reached: its view of that Mac counts two things the deck last held and
        # `link_down`, that it can't be reached. Only the one thing in this Mac's own list counts.
        dot, tip = said("link-offline", gone("Mac Studio", 3))
        self.assertEqual((dot, tip.split(".")[0]), (True, "1 thing needs you"), tip)

    def test_nothing_is_asked_back_across_a_version_gap(self):
        """An ask for an account back can't reach a Mac that must update (no move starts while two versions can't talk,
        §4.8): Ask for It Back is off, under the window's reason (DESIGN §0 point 27). Anywhere else it stays."""
        def asks(scenario):
            _menu, _engine, _bar, items, targets = bar_on(scenario)
            holding = [item for _, item in lines(items) if any(one.text.startswith("Ask ") for one in item.submenu)]
            return [[(one.text, one.enabled) for one in item.submenu] for item in holding], targets

        said, targets = asks("link-update")
        self.assertEqual(said, [[("Update AccountDeck on MacBook Pro first", False), ("Ask MacBook Pro for Beta Back", False)]])
        self.assertEqual([args for kind, args in targets.values() if kind == "recall"], [])
        said, _targets = asks("link-main")
        self.assertTrue(said and all(len(one) == 1 and one[0][1] for one in said), said)

    def test_another_macs_app_without_a_saved_account_in_use(self):
        """An account in use that isn't saved there is not in what that Mac tells, so its line claims no more (F7)."""
        own, main = states("link-linked")
        for state in (own, main):
            for account in state["accounts"]:
                account["active"] = account["active"] and account["provider"] != "claude"
        said = [text for text, _item in lines(menubar.menu_model(own, NOW, main=main)[0]) if text.startswith("Claude Desktop:")]
        self.assertEqual(said, ["Claude Desktop: no saved account in use", "Claude Desktop: no account in use"])

    def test_antigravity_says_how_much_is_left(self):
        # Its rows have no `provider` of their own (contract.py): without one the menu read no number and no sign-in.
        _menu, _engine, _bar, items, _targets = bar_on("typical")
        line = next(item for text, item in lines(items) if text.startswith("Antigravity:"))
        self.assertEqual(line.text, "Antigravity: Personal · 45% left (Gemini)")
        self.assertEqual(line.ring.tone, "plenty")

    def test_a_switch_to_an_account_that_is_out_says_until_when_and_return_cancels(self):
        # As the window's sheet says it (switch.js): out, until when, and the threshold in the page's unit, not "used".
        own, _main = states("all-out")
        beta = next(a for a in own["accounts"] if a["provider"] == "claude_cli" and a["label"] == "Beta")
        held = {"code": "rate_limited", "message": "This account is over your auto-switch threshold. Auto-switch leaves "
                                                   "your choice alone for 2 hours, or until the account reaches 99% or a limit."}
        plan = {"provider": "claude_cli", "target": {"id": beta["id"], "label": "Beta"}, "current": None, "running": {},
                "warnings": [held]}
        prompt = menubar.switch_prompt(plan, view=own, now=NOW)
        self.assertIn(f"Beta is out of its 5-hour limit until {menubar.clock(beta['windows'][0]['reset'], NOW)}.", prompt.text)
        self.assertIn("Beta has less left than auto-switch’s 5%. Auto-switch leaves your choice for 2 hours, or until 1% is "
                      "left.", prompt.text)
        self.assertNotIn("reaches", prompt.text)
        self.assertEqual(prompt.buttons[prompt.default], (None, "Cancel"))


if __name__ == "__main__":
    unittest.main()
