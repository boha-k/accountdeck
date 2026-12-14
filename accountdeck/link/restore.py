"""A data folder put back, and what only the vault still knows (SPEC §6.11). Moves.restore and Moves.recover call it
at a start, before any pass and any note, so nothing here runs beside a move. What it may call of `moves`, and what it
leaves alone, is in reports/P3.md, "For the lead" 19."""

from __future__ import annotations


def restore(moves, standing) -> dict:
    """§6.11's restore, steps 0 to 8, and "After the end of a link" (§0A A30). Moves.restore's docstring says what
    `standing` is and what this answers."""
    raise NotImplementedError("restore: not built yet")


def vault_only(moves) -> None:
    """"What only the vault still knows" (§6.11; §0A A23 point 1, A29 point 4), at every start, after the restore."""
