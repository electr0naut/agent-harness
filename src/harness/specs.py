"""Host-only inputs of the spec-conformance pass (D10): the full ticket text and the spec documents.

Nothing here is read from `work/` or a run folder: a worker can edit those. The loader records each
ticket's text next to `labels.json`; the spec documents are copied to host-only state by the deploy.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from . import HarnessError, keys, risk


class SpecInputError(HarnessError):
    """A spec input is missing or not host-only: the review blocks (needs_input)."""


def tickets_dir(root: Path | None = None) -> Path:
    return (root or risk.TRUSTED_ROOT).parent / "tickets"


def _key_ok(key: str) -> bool:
    return keys.valid_key(key)


def record_tickets(tickets, root: Path | None = None) -> None:
    """Write each ticket's full file text to `tickets/<KEY>.md` (host-only). A later load overwrites."""  # noqa: E501
    d = tickets_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    for t in tickets:
        if not _key_ok(t.key):
            raise HarnessError(f"refusing to record a ticket with the key {t.key!r}")
        tmp = d / f"{t.key}.md.tmp"
        tmp.write_text(t.raw)
        os.replace(tmp, d / f"{t.key}.md")


def read_ticket(key: str, root: Path | None = None) -> str:
    if not _key_ok(key):
        raise SpecInputError(f"bad ticket key {key!r}")
    path = tickets_dir(root) / f"{key}.md"
    try:
        text = path.read_text()
    except OSError as exc:
        raise SpecInputError(
            f"the host-only text of ticket {key} is missing ({path}): reload the ticket or run "
            "tools/record_tickets.py; a ticket is never reviewed without its text"
        ) from exc
    if not text.strip():
        raise SpecInputError(f"the host-only text of ticket {key} is empty ({path})")
    return text


def ticket_criteria(text: str) -> list[dict]:
    """The `- ACn: text` items of a ticket's text, each with its indented continuation lines."""
    return [
        {"id": m.group(1), "text": " ".join(m.group(2).split())}
        for m in re.finditer(r"^- (AC\d+): (.*(?:\n[ \t]+\S.*)*)", text, re.M)
    ]


def read_spec_docs(paths: list[str], kit: Path) -> list[tuple[str, str]]:
    """[(path, text)] for each configured spec document. Each must be an absolute host-only path
    (`~` allowed) outside the kit folder, which the container mounts. Missing or empty: block."""
    kit_real = kit.resolve()
    out = []
    for raw in paths:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            raise SpecInputError(f"spec document {raw!r} must be an absolute host path")
        real = p.resolve()
        if real == kit_real or kit_real in real.parents:
            raise SpecInputError(
                f"spec document {raw!r} is inside the kit folder, which the container can edit"
            )
        try:
            text = real.read_text()
        except OSError as exc:
            raise SpecInputError(f"spec document {raw!r} is missing: {exc.strerror}") from exc
        if not text.strip():
            raise SpecInputError(f"spec document {raw!r} is empty")
        out.append((str(p), text))
    return out


def squash(text: str) -> str:
    """Whitespace runs collapsed, so a quote that wraps over lines still matches."""
    return " ".join(text.split())


def filter_spec_findings(findings: list[dict], inputs: list[str]) -> tuple[list[dict], list[dict]]:
    """Keep a finding only if its `spec_ref` appears word for word (whitespace aside) in one input
    text. The rest are dropped and listed with the reason."""
    haystacks = [squash(t) for t in inputs]
    kept, dropped = [], []
    for f in findings:
        ref = squash(str(f.get("spec_ref", "")))
        if len(ref) < 12:
            dropped.append({"id": f.get("id"), "why": "no quoted spec_ref"})
        elif not any(ref in h for h in haystacks):
            dropped.append({"id": f.get("id"), "why": "spec_ref is not in the ticket or spec text"})
        else:
            kept.append(f)
    return kept, dropped
