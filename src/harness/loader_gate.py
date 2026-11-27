"""D20: the names of the unassigned cards that hold the queue. Kept apart so the loader, the
decisions, the queue relink and the pipeline all use the same ones."""

from __future__ import annotations


def gate_title(key: str) -> str:
    # not "<KEY> · ...": it must never be taken for one of the ticket's stage cards
    return f"accept {key}"


def hold_title(key: str) -> str:
    return f"hold before {key}"
