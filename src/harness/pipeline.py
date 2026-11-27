"""D20: the runner finishes tickets: hidden suite, hold on a regression, evidence, block reports.

**How the order is guaranteed.** The dispatcher starts a ready card within seconds, so a runner that
polls once a minute can never get in between two tickets by being quick. Instead the loader puts a
**gate card**, `accept <KEY>`, after each ticket's `scribe`, and everything that follows the ticket
waits on the gate, not on the scribe. The gate is unassigned, so no worker ever takes it. Only this
module completes it, after the hidden suite has run without a regression and with the ticket's own
expected files (D24) passing in full. A ticket whose acceptance run has not happened therefore holds
the queue by itself, also when the runner is stopped, broken or not deployed. Otherwise the gate
stays open: it *is* the hold, and a `release` decision for that ticket completes it.

What has been loaded and what is finished is kept in host-only state (`pipeline.json`), so a worker
cannot take a ticket off the list. Nothing here is read from a work folder.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import HarnessError, acceptance, copies, evidence, records, repos, trusted
from .loader_gate import gate_title, hold_title

Kanban = Callable[[list[str]], str]
ERRORS = (HarnessError, OSError, ValueError, KeyError, subprocess.SubprocessError)
ALERT_AFTER = 3


def registry_path(root: Path | None = None) -> Path:
    return (root or trusted.TRUSTED_ROOT).parent / "pipeline.json"


def read_registry(root: Path | None = None) -> list[dict]:
    """Only a missing file is empty. A corrupt one raises: the gates then stay closed."""
    try:
        data = json.loads(registry_path(root).read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise HarnessError(f"the pipeline registry is unreadable or corrupt: {exc}") from exc
    if not isinstance(data, list):
        raise HarnessError("the pipeline registry is corrupt: not a list")
    return data


def write_registry(entries: list[dict], root: Path | None = None) -> None:
    path = registry_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pipeline-")
    with os.fdopen(fd, "w") as fh:
        json.dump(entries, fh, indent=1)
    os.replace(tmp, path)


@contextlib.contextmanager
def locked(root: Path | None = None) -> Iterator[list[dict]]:
    """The registry, read and written back under a lock (the loader and the runner both write)."""
    path = registry_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = read_registry(root)
        yield entries
        write_registry(entries, root)


def register(
    key: str, repo: str, cards: dict[str, str], root: Path | None = None, now: float | None = None
) -> None:
    """Called by the loader. A reload of a key replaces nothing: the old entry stays as history and
    is dropped by the runner once its cards are gone."""
    with locked(root) as entries:
        entries.append(
            {
                "key": key,
                "repo": repo,
                "loaded_at": time.time() if now is None else now,
                "triage": cards["triage"],
                "scribe": cards["scribe"],
                "gate": cards["accept"],
                "result": None,
                "held": False,
                "finished": None,
                "dropped": False,
                "errors": 0,
                "blocks": [],
                "scribe_done_at": None,
            }  # fmt: skip
        )


def board(kanban: Kanban) -> dict[str, dict]:
    return {c["id"]: c for c in json.loads(kanban(["list", "--json"])) if c["status"] != "archived"}


def open_gate(repo: str, cards: dict[str, dict], root: Path | None = None) -> str | None:
    """The gate a new load's first ticket must wait on: the newest ticket of `repo` whose gate is
    still open. A ticket bounced at triage never lands, so it is skipped."""
    for e in reversed(read_registry(root)):
        if e["repo"] != repo or e["dropped"]:
            continue
        gate, triage = cards.get(e["gate"]), cards.get(e["triage"])
        if gate and gate["status"] != "done" and not (triage and triage["status"] == "blocked"):
            return e["gate"]
    return None


def held_entry(key: str, root: Path | None = None) -> dict | None:
    """The newest ticket `key` that is being held by its own gate."""
    mine = [e for e in read_registry(root) if e["key"] == key and not e["dropped"]]
    return mine[-1] if mine and mine[-1]["held"] else None


@dataclass
class Context:
    cfg: dict  # the reviewed host config
    kanban: Kanban
    kit: Path  # where work/<repo> lives; only its folder name is used
    code_root: Path
    alert: Callable[[str], None]
    root: Path | None = None  # the trusted-repositories folder; state sits next to it
    log: Callable[[str], None] = print
    accept: Callable | None = None  # tests replace the acceptance run
    usage: Callable | None = None  # tests replace the model table
    events: list[str] = field(default_factory=list)

    def repo_cfg(self, repo: str) -> dict:
        return repos.effective(self.cfg, self.kit / "work" / repo, self.code_root)


def run_acceptance(ctx: Context, repo: str, key: str) -> dict:
    """The hidden suite on the trusted main, with the recorded and verified host copies."""
    cfg = ctx.repo_cfg(repo)
    table = copies.table(cfg, repo)
    if table is None:
        if key in cfg.get("expected_hidden", {}).get(repo, {}):
            raise HarnessError(f"{key} expects hidden files, but {repo} has no hidden suite")
        return {
            "enabled": False, "regressions": [], "failing": [],
            "markdown": "Hidden acceptance suite: not enabled for this repository.",
        }  # fmt: skip
    home = copies.home(ctx.root)
    hidden = home / table.hidden_to
    used = acceptance.verify_hidden(cfg, repo, hidden, ctx.root)
    summary = acceptance.run(
        cfg, ctx.kit / "work" / repo, hidden, home / table.history, key, ctx.kit, ctx.root
    )
    summary["copies"] = used
    return {
        "enabled": True,
        "regressions": summary["regressions"],
        "failing": summary["failing"],
        "expected": summary["expected"],
        "passed": summary["passed"],
        "total": summary["total"],
        "trusted_main": summary["trusted_main"],
        "markdown": acceptance.markdown(summary),
    }


def _children(ctx: Context, cards: dict, parent: str) -> list[dict]:
    shown = json.loads(ctx.kanban(["show", parent, "--json"]))
    return [cards[c] for c in shown.get("children", []) if c in cards]


def _hold_dependents(ctx: Context, entry: dict, cards: dict, why: str) -> list[str]:
    """Only when the gate is already open (someone else completed it): a `hold` card before each
    triage that is still waiting or ready, the same card the `hold` decision makes."""
    from .loader import create_card

    placed = []
    for child in _children(ctx, cards, entry["gate"]):
        title = child.get("title", "")
        if not title.endswith(" · triage") or child["status"] not in ("todo", "ready"):
            continue
        nxt = title.split(" ")[0]
        body_dir = ctx.kit / "work" / "cards" / nxt
        body_dir.mkdir(parents=True, exist_ok=True)
        body = body_dir / "hold.md"
        body.write_text(f"Hold before {nxt}, after {entry['key']}: {why}.\n")
        hid = create_card(ctx.kanban, hold_title(nxt), body, f"{nxt}:hold:acc:{entry['gate']}")
        ctx.kanban(["link", hid, child["id"]])
        placed.append(f"{hid} before {nxt}")
    return placed


def finish_pass(ctx: Context) -> None:
    """For every ticket whose scribe is done and that is not recorded as finished: acceptance, the
    hold or the opening of the gate, the evidence, the record. In load order; a failure stops the
    pass there, and the gate stays closed."""
    for index in range(len(read_registry(ctx.root))):
        entry = read_registry(ctx.root)[index]
        if entry["finished"] or entry["dropped"]:
            continue
        cards = board(ctx.kanban)
        scribe, gate = cards.get(entry["scribe"]), cards.get(entry["gate"])
        if scribe is None and gate is None:  # archived for a reset or a reload
            _update(ctx, index, dropped=True)
            continue
        if scribe is None or scribe["status"] != "done":
            continue
        key, repo = entry["key"], entry["repo"]
        if entry["result"] is None:
            busy = [c for c in cards.values() if c["status"] == "running" and c.get("assignee")]
            if busy:  # no worker card runs while the hidden suite runs
                ctx.log(f"{key}: the hidden suite waits while {busy[0]['title']} is running")
                return
            try:
                result = (ctx.accept or run_acceptance)(ctx, repo, key)
            except ERRORS as exc:
                n = entry["errors"] + 1
                _update(ctx, index, errors=n)
                ctx.log(f"{key}: the hidden suite could not run (try {n}): {exc}")
                if n == ALERT_AFTER:
                    _try_alert(
                        ctx, f"{key}: the hidden suite failed to run {n} times; the queue holds"
                    )
                return
            result["gate_was_open"] = bool(gate and gate["status"] == "done")
            after = board(ctx.kanban)
            result["ran_beside"] = sorted(
                c["title"] for c in after.values() if c["status"] == "running" and c.get("assignee")
            )
            entry = _update(ctx, index, result=result, scribe_done_at=scribe.get("completed_at"))
        why = acceptance.hold_reason(
            entry["result"]
        )  # D24: a regression, or its own tests not passing
        if why and not entry["held"]:
            # the hold is in place and recorded before anything is published
            placed = []
            if gate is None or gate["status"] == "done":
                placed = _hold_dependents(ctx, entry, cards, why)
            entry = _update(ctx, index, held=True)
            ctx.events.append(f"hold: {why} after {key}")
            ctx.log(f"{key}: {why}; held by {', '.join(placed) or gate_title(key)}")
        elif not why and gate is not None and gate["status"] != "done":
            ctx.kanban(["complete", gate["id"], "--summary", f"{key}: hidden suite passed"])
        try:
            evidence.queue_ticket(ctx, entry)
        except ERRORS as exc:  # evidence is a report: it never holds the pipeline
            ctx.log(f"{key}: the evidence could not be written: {exc}")
            _try_alert(ctx, f"{key}: the evidence could not be written")
        _update(ctx, index, finished=time.time())
        ctx.events.append(f"finished: {key}")


def block_pass(ctx: Context) -> None:
    """One report per block event: the same card blocking again after a retry is a new event."""
    for index, entry in enumerate(read_registry(ctx.root)):
        if entry["dropped"] or entry["finished"]:
            continue
        cards = board(ctx.kanban)
        prefix = f"{entry['key']} · "
        for card in cards.values():
            if not card.get("title", "").startswith(prefix) or card["status"] != "blocked":
                continue
            shown = json.loads(ctx.kanban(["show", card["id"], "--json"]))
            blocks = [e for e in shown.get("events", []) if e.get("kind") == "blocked"]
            block_id = f"{card['id']}-{len(blocks)}"
            if block_id in entry["blocks"]:
                continue
            payload = (blocks[-1].get("payload") if blocks else None) or {}
            info = {
                "id": block_id,
                "card": card["id"],
                "title": card["title"],
                "reason": str(payload.get("reason", "(no reason recorded)")),
                "kind": str(payload.get("kind", "")),
                "head": records.last_head(entry["key"], entry["loaded_at"], ctx.root),
            }
            try:
                evidence.queue_block(ctx, entry, info)
            except ERRORS as exc:
                ctx.log(f"{entry['key']}: the block report could not be written: {exc}")
                continue
            entry = _update(ctx, index, blocks=[*entry["blocks"], block_id])
            ctx.events.append(f"block: {card['title']}")


def _update(ctx: Context, index: int, **changes) -> dict:
    with locked(ctx.root) as entries:
        entries[index].update(changes)
        return dict(entries[index])


def _try_alert(ctx: Context, text: str) -> None:
    try:
        ctx.alert(text)
    except ERRORS as exc:
        ctx.log(f"could not send an alert: {exc}")
