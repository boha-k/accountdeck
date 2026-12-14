"""A copied Mac (SPEC §6.11): the freeze (F1 to F4), Use Them Here (C1 to C5), and what a join does with what came
along (J1, J3). Moves reaches it by its thin methods and from `_pass`. What it may call of `moves`, and what it leaves
alone, is in reports/P3.md, "For the lead" 21."""

from __future__ import annotations


def freeze_copy(moves, standing) -> None:
    """F1 and F2, once (§0A A12, A13). `standing` is Keyring.check's answer with `keys` "copied"."""
    raise NotImplementedError("freeze_copy: not built yet")


def tick(moves, machine) -> None:
    """Each pass on a Mac without a link: on a copied Mac F3 and F4 until they are done; after Use Them Here, C5.
    `machine` is the tick's ProcessSet (§6.10)."""


def copy_plan(moves) -> dict:
    """The plan of Use Them Here (`link-copy-use-plan`, §8.3)."""
    raise NotImplementedError("copy_plan: not built yet")


def copy_use(moves) -> None:
    """Use Them Here, C1 to C4 (`link-copy-use`), on the move thread, inside Pairing.no_join()."""
    raise NotImplementedError("copy_use: not built yet")


def copy_away(moves) -> list:
    """J1: a `link-retired` with the mark for each marked row that has a record; what it wrote, for J2."""
    raise NotImplementedError("copy_away: not built yet")


def copy_gone(moves) -> None:
    """J3: what came along goes, then the marks."""
    raise NotImplementedError("copy_gone: not built yet")


def turned_up(moves, provider, record) -> bool:
    """A login that turns up later on a copied Mac (§6.11, after F4): True when it came with the copy (F3 or F4 again),
    or when it was saved as this Mac's own; False when it is no business of a copied Mac. Not called yet: the moves
    engineer wires it into the places that find a login, once its test is in."""
    return False
