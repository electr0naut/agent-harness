"""Keep a triage-bounced ticket from holding up the independent tickets behind it.

Tickets run one at a time: each ticket's `triage` card waits on the previous ticket's `scribe`.
A ticket that bounces at triage never reaches `scribe`, so the queue would stall. Each pass (run
by the host runner, which already polls every minute) moves the next ticket's wait to the nearest
earlier ticket that has a `scribe` card, unless it is `blocked_by` the bounced one. Only `kanban`
calls.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from .loader_gate import gate_title
from .trusted import TRUSTED_ROOT

Kanban = Callable[[list[str]], str]


def queue_path(root: Path | None = None) -> Path:
    """The queue file lives next to the trusted repos, where the container cannot write it."""
    return (root or TRUSTED_ROOT).parent / "queue.json"


def write_queue(tickets, root: Path | None = None) -> None:
    path = queue_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps([{"key": t.key, "blocked_by": list(t.blocked_by)} for t in tickets], indent=1)
    )


def relink_bounced(kanban: Kanban, root: Path | None = None) -> list[str]:
    path = queue_path(root)
    if not path.exists():
        return []
    queue = json.loads(path.read_text())
    cards = {
        c["title"]: c for c in json.loads(kanban(["list", "--json"])) if c["status"] != "archived"
    }
    log: list[str] = []
    for i, t in enumerate(queue[:-1]):
        tri = cards.get(f"{t['key']} · triage")
        # what the next ticket waits on: the acceptance gate (D20), else the scribe
        scribe = cards.get(gate_title(t["key"])) or cards.get(f"{t['key']} · scribe")
        nxt = queue[i + 1]
        ntri = cards.get(f"{nxt['key']} · triage")
        if not (tri and scribe and ntri) or tri["status"] != "blocked" or ntri["status"] != "todo":
            continue
        if t["key"] in nxt["blocked_by"]:
            continue  # a dependent ticket keeps waiting
        parents = json.loads(kanban(["show", ntri["id"], "--json"]))["parents"]
        if scribe["id"] not in parents:
            continue
        kanban(["unlink", scribe["id"], ntri["id"]])
        pred = next(
            (
                cards.get(gate_title(q["key"])) or cards.get(f"{q['key']} · scribe")
                for q in reversed(queue[:i])
                if gate_title(q["key"]) in cards or f"{q['key']} · scribe" in cards
            ),
            None,
        )
        note = f"{t['key']} bounced at triage: {nxt['key']} no longer waits for {t['key']}"
        if pred and pred["id"] not in parents:
            kanban(["link", pred["id"], ntri["id"]])
            title = pred["title"]
            what = (
                f"the gate '{title}'"
                if title.startswith("accept ")
                else f"the {title.split(' ')[0]} scribe"
            )
            note += f", waits for {what} instead"
        log.append(note)
    return log
