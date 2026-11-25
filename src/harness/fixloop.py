"""D1: one bounded automatic fix pass.

When the gates fail, or a review proves a finding, the ticket used to stop for a human. With
`[fixloop] enabled = true` the host runner sends the failure back to the implementer **once**, on
the same branch and the same base, then runs the gates and a fresh review again. A second failure
blocks as before. Findings that are only unproven never start a pass.

How: the runner creates three new cards (implementer, gatekeeper, reviewer, titled "<KEY> · stage
(fix N)"), moves the ticket's `scribe` to wait for the new reviewer card, and archives the cards the
failure made obsolete. The count of passes per ticket lives in a ledger next to the trusted repos
(`~/.local/state/agent-harness/fix-ledger.json`), where the container cannot write it, so a worker
cannot reset it. The ledger entry is written before any card is created: a crash cannot grant a
second pass.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from . import HarnessError
from .loader import create_card
from .trusted import TRUSTED_ROOT

MAX_FEEDBACK_CHARS = 12000


def ledger_path(root: Path | None = None) -> Path:
    return (root or TRUSTED_ROOT).parent / "fix-ledger.json"


def read_ledger(root: Path | None = None) -> list[dict]:
    try:
        return json.loads(ledger_path(root).read_text())
    except (OSError, ValueError):
        return []


def write_ledger(entries: list[dict], root: Path | None = None) -> None:
    path = ledger_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, indent=1))
    os.replace(tmp, path)


def passes_used(key: str, root: Path | None = None) -> int:
    return sum(1 for e in read_ledger(root) if e["key"] == key)


def settings(cfg: dict) -> tuple[bool, int]:
    fl = cfg.get("fixloop", {})
    return bool(fl.get("enabled", False)), int(fl.get("max_retries", 1))


def gate_feedback(report: dict) -> dict:
    """The failing fields of gates.json, without the passing ones."""
    ok = (True, [], {}, None, "")
    return {"failing": {k: v for k, v in report.items() if k != "passed" and v not in ok}}


def review_feedback(report: dict) -> dict:
    """The proven findings with their failing proof tests (never the unproven ones)."""
    d = report["decision"]
    ids = list(d["blocking"])
    proofs = {p["finding_id"]: p for p in report.get("proofs", [])}
    findings = {f["id"]: f for f in report.get("findings", [])}
    return {
        "proven": [
            {
                "finding": findings.get(i),
                "proof_test": {
                    k: proofs.get(i, {}).get(k) for k in ("test_file", "test_id", "test_source")
                },
            }
            for i in ids
        ]
    }


def _clip(feedback: dict) -> dict:
    text = json.dumps(feedback, indent=1)
    if len(text) <= MAX_FEEDBACK_CHARS:
        return feedback
    return {"truncated": True, "text": text[:MAX_FEEDBACK_CHARS]}


def _common(key: str, repo: Path, run: Path) -> str:
    return (
        f"Ticket {key}, fix pass. Work folder: {run}. Repository: {repo} (local only; never push, "
        "never add a remote).\nWrite files with the file-writing tool, never with shell "
        "redirection or heredocs.\nFinish by calling kanban_complete with a short summary and the "
        "stage's JSON as metadata, or kanban_block with a reason.\n\n"
    )


def implementer_body(key: str, n: int, repo: Path, run: Path, kit: Path) -> str:
    return _common(key, repo, run) + (
        f"The first attempt failed. Read {run}/fix-{n}.json with the file tool: it lists what "
        "failed (the failing gate fields, or proven review findings with the failing test that "
        f"proves each one). Fix it on the existing branch only: run `git -C {repo} checkout "
        f"harness/{key}` (never create another branch, never change `main`, never change "
        f"{run}/base.txt). Fix the code, and the tests where the problem is a missing or wrong "
        "test; run the project's lint and the tests; commit on that branch; finally run "
        f"`git -C {repo} checkout --detach` so no branch stays checked out. This is the only fix "
        f"pass: if you cannot fix it, call kanban_block. Rewrite {run}/implement.json (schema "
        f"{kit}/schemas/implement.json) for the whole branch and pass it as metadata."
    )


RESERVED = "Reserved for the host runner: do not work this card.\n"


def request_fix(
    runner, key: str, cid: str, trigger: str, feedback: dict, repo: Path, root: Path | None = None
) -> bool:
    """Set up the one fix pass for `key`. False means: block as before (the caller does that)."""
    enabled, max_retries = settings(runner.cfg)
    if not enabled or passes_used(key, root) >= max_retries:
        return False
    if not runner.cfg.get("gatekeeper", {}).get("host", False):
        return False  # the retry gates must be run by the host, not by a model
    board = {
        c["title"]: c["id"]
        for c in json.loads(runner.kanban(["list", "--json"]))
        if c["status"] != "archived"
    }
    old = {
        s: board.get(f"{key} · {s}") for s in ("implementer", "gatekeeper", "reviewer", "scribe")
    }
    if not all(old.values()) or cid not in old.values():
        return False
    n = passes_used(key, root) + 1
    run = runner.kit / "work" / "runs" / key
    entry = {
        "key": key,
        "retry": n,
        "trigger": trigger,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "failed_card": cid,
        "head": getattr(runner, "sha", None),
        "feedback_file": str(run / f"fix-{n}.json"),
    }
    write_ledger([*read_ledger(root), entry], root)  # first: a crash cannot grant a second pass
    for name in ("gates", "review"):  # keep the first run's reports; the retry writes new ones
        src = run / f"{name}.json"
        if src.exists():
            shutil.copyfile(src, run / f"{name}-{n}.json")
            src.unlink()
    (run / f"fix-{n}.json").write_text(
        json.dumps({"retry": n, "trigger": trigger, "feedback": _clip(feedback)}, indent=2) + "\n"
    )
    cdir = runner.kit / "work" / "cards" / key
    cdir.mkdir(parents=True, exist_ok=True)

    def card(stage: str, body: str, parent: str) -> str:
        name = f"{stage}-fix{n}"
        (cdir / f"{name}.md").write_text(body)
        return create_card(
            runner.kanban,
            f"{key} · {stage} (fix {n})",
            cdir / f"{name}.md",
            f"{key}:{name}",
            assignee=stage,
            parents=[parent],
            workspace=f"dir:{repo}",
        )

    impl = card("implementer", implementer_body(key, n, repo, run, runner.kit), old["implementer"])
    gate = card("gatekeeper", RESERVED, impl)
    rev = card("reviewer", RESERVED, gate)
    runner.kanban(["unlink", old["reviewer"], old["scribe"]])
    runner.kanban(["link", rev, old["scribe"]])
    entry.update(cards={"implementer": impl, "gatekeeper": gate, "reviewer": rev})
    write_ledger([*read_ledger(root)[:-1], entry], root)
    if cid != old["reviewer"]:  # a gate failure: the first reviewer card will never run
        runner.kanban(["archive", old["reviewer"]])
    try:  # the failed card is claimed by the runner; a card that is not cannot be blocked
        runner.kanban(
            ["block", cid, "--kind", "transient", f"{key}: fix pass {n} requested ({trigger})"]
        )
    except HarnessError:
        pass
    runner.kanban(["archive", cid])
    return True


__all__ = ["request_fix", "gate_feedback", "review_feedback", "HarnessError"]
