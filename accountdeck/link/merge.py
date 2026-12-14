"""What becomes of the sign-ins a Linked Mac already had when it was linked (SPEC §7.4). P3 fills it.

Each one either goes to the Main Mac ("coming": a give back of reason "own"), or is put away for RETIRED_DAYS because
the Main Mac, or another Mac known to be there, has a healthy one ("retired": Moves.retire). One without a working login
asks for a sign-in ("signin"). Nothing happens before the owner has confirmed the plan, on the new Mac and only there.
How far the plan is stands in link_meta's `merge`: {"state": "waiting" | "ready" | "running" | "done", "outcomes":
{<account_ref>: <outcome>}}.
"""
from __future__ import annotations


def rows(service, deck: dict) -> list[dict]:
    """The plan against the newest fresh deck, one row per account not merged yet: {"account", "label", "provider",
    "outcome", "text", "waits", "changed"} (§8.1). Changes nothing."""
    raise NotImplementedError("merge.rows: P3")


def confirm(service, rows: list[dict]) -> None:
    """The owner confirmed `rows` (K3): in one transaction `merge` runs, and each row that goes to the Main Mac becomes
    `adopted`, held here, at LinkStore.next_epoch()."""
    raise NotImplementedError("merge.confirm: P3")


def step(service, now: float) -> None:
    """The merge's next step, one account at a time, once per engine tick (K4, K5): its outcome is worked out again from
    a fresh deck. The same as confirmed: it runs as soon as no session uses the sign-in. Another one: it waits for the
    owner again."""
    raise NotImplementedError("merge.step: P3")
