"""Deterministic gatekeeper: the host runner runs the gates; no model touches the card.

Same shape as the reviewer runner: take one ready `gatekeeper` card, claim it, validate the run
files against the host-only trusted repo, run `harness.gates` inside the container
(`gates.gates_cmd`, like `review.prove_cmd`; fails closed when unset), then complete the card with
the report or block it.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from . import HarnessError, fixloop, loader, repos, specs, trusted
from .gates import run_cmd
from .reviewer import (
    KIT,
    RunFileError,
    Runner,
    attempts,
    card_metadata,
    keep_record,
    pick_card,
    read_criteria,
    read_run_files,
    save_attempts,
)

CRITERIA_FILE = "criteria.json"


def gates_command(
    cfg: dict, repo: Path, base: str, head: str, run: Path, branch: str = "", overlay: str = ""
) -> str:
    template = cfg.get("gates", {}).get("gates_cmd")
    if not template:
        raise HarnessError("gates.gates_cmd is not set; refusing to run the gates on the host")
    return template.format(
        repo=repo,
        base=base,
        head=head,
        branch=branch,
        overlay=overlay or repos.NO_OVERLAY,
        implement=run / "implement.json",
        acs=run / CRITERIA_FILE,
        report=run / "gates.json",
    )


def write_criteria(run: Path, acs: list[dict]) -> None:
    """The file the gates read their criteria from, written by the host just before they run. The
    run folder is writable by a worker: a file or a link left under this name is removed, never
    followed."""
    path = run / CRITERIA_FILE
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps({"acceptance_criteria": acs}, indent=2) + "\n")


def check_ticket_file(run: Path, key: str, root: Path | None) -> None:
    """The roles read the ticket from the run folder, which a worker can write. A file that is no
    longer the host's ticket means the plan or the code may answer another text."""
    path = run / "ticket.md"
    if not path.exists() and not path.is_symlink():
        return  # a ticket loaded before the file existed
    ticket = loader.parse_ticket_text(specs.read_ticket(key, root), f"the host's {key}.md")
    if path.is_symlink() or path.read_text() != loader.ticket_text(ticket):
        raise RunFileError("ticket.md in the run folder is not the ticket the host holds")


def failing_fields(report: dict) -> str:
    keys = [k for k, v in report.items() if k != "passed" and v not in (True, [], {}, None, "")]
    return ", ".join(f"{k}={json.dumps(report[k])[:120]}" for k in keys[:8]) or "see gates.json"


def run_gatekeeper_once(runner: Runner) -> str:
    cards = json.loads(
        runner.kanban(["list", "--assignee", "gatekeeper", "--status", "ready", "--json"])
    )
    card, key, bad = pick_card(runner, cards, "gatekeeper runner")
    if card is None:
        return "; ".join(bad) or "idle"
    cid = card["id"]
    seen = attempts(runner.kit)
    if seen.get(cid, 0) >= 1:
        runner.kanban(
            ["block", cid, "--kind", "needs_input",
             "gatekeeper runner: this card was already attempted once and did not finish"]
        )  # fmt: skip
        return f"gave up {cid}"
    seen[cid] = seen.get(cid, 0) + 1
    save_attempts(runner.kit, seen)
    run = runner.kit / "work" / "runs" / key
    try:  # nothing from the run folder is used before it is validated against the trusted repo
        repo, head, base = read_run_files(
            run, key, runner.kit, runner.default_repo, tuple(repos.registry(runner.base_cfg))
        )
        runner.attach(repo, head)
        check_ticket_file(run, key, runner.trusted_root)
        acs = read_criteria(run, key, runner.trusted_root)
        if not trusted.has_commit(runner.tr, base):
            raise RunFileError("base.txt names a commit that is not in the repository")
        tmain = trusted.trusted_main(runner.tr)
        if base != tmain:
            raise RunFileError(f"base {base[:10]} is not the trusted main {tmain[:10]}")
        overlay = repos.overlay_path(runner.base_cfg, repo, runner.kit)
        cmd = gates_command(
            runner.cfg, repo, base, runner.sha, run, head,
            str(overlay or runner.kit / repos.NO_OVERLAY),  # absolute: the container's cwd differs
        )  # fmt: skip  # the validated commit, not the branch name
        write_criteria(run, acs)
    except RunFileError as exc:
        runner.kanban(["block", cid, "--kind", "needs_input", f"gatekeeper runner: {exc}"])
        return f"blocked {cid}"
    except (HarnessError, OSError) as exc:
        runner.kanban(["block", cid, "--kind", "transient", f"gatekeeper runner failed: {exc}"])
        return f"failed {cid}"
    (run / "gates.json").unlink(missing_ok=True)  # never read a report from an earlier attempt
    runner.kanban(
        ["claim", cid, "--ttl", str(runner.cfg.get("review", {}).get("claim_ttl_s", 1800))]
    )
    timeout = int(runner.cfg.get("gates", {}).get("cmd_timeout_s", 600))
    started = time.monotonic()
    try:
        code, out = run_cmd(cmd, runner.kit, timeout)
    except (HarnessError, subprocess.TimeoutExpired, OSError) as exc:
        runner.kanban(["block", cid, "--kind", "transient", f"gatekeeper runner failed: {exc}"])
        return f"failed {cid}"
    seconds = round(time.monotonic() - started, 1)
    seen = attempts(runner.kit)
    seen.pop(cid, None)
    save_attempts(runner.kit, seen)
    report_path = run / "gates.json"
    if code in (0, 1) and report_path.exists():
        try:
            report = json.loads(report_path.read_text())
        except ValueError:
            report = None
        if report is not None:
            keep_record(runner, key, "gates", {**report, "seconds": seconds})
            if code == 0:
                try:
                    touched = fixloop.fix_pass_test_violations(runner, key, base, runner.sha)
                except HarnessError as exc:  # an unreadable ledger: fail closed
                    runner.kanban(["block", cid, "--kind", "needs_input", f"{key}: {exc}"])
                    return f"blocked {cid}"
                if touched:  # deleting the failing test is the cheapest way to go green
                    runner.kanban(
                        ["block", cid, "--kind", "needs_input",
                         f"{key}: {fixloop.BASE_TESTS_BLOCK} "
                         f"({', '.join(touched)}); a person must decide"]
                    )  # fmt: skip
                    return f"blocked {cid}"
                runner.kanban(
                    ["complete", cid, "--summary", f"{key}: gates passed",
                     "--metadata", card_metadata(report)]
                )  # fmt: skip
                return f"completed {cid}"
            if fixloop.request_fix(
                runner, key, cid, "gates", fixloop.gate_feedback(report), repo, base=base
            ):
                return f"fix requested for {cid}"
            runner.kanban(
                [
                    "block",
                    cid,
                    "--kind",
                    "needs_input",
                    f"{key}: gates failed: {failing_fields(report)}",
                ]
            )
            return f"blocked {cid}"
    runner.kanban(
        [
            "block",
            cid,
            "--kind",
            "transient",
            f"gates exited {code} without a usable report: {out[-300:]}",
        ]
    )
    return f"failed {cid}"


def main_pass(runner: Runner) -> str:
    """One pass: gatekeeper card first (if the host owns that stage), then the reviewer card."""
    out = []
    if runner.cfg.get("gatekeeper", {}).get("host", False):
        out.append(run_gatekeeper_once(runner))
    out.append(runner.run_once())
    return "; ".join(out)


__all__ = ["KIT", "main_pass", "run_gatekeeper_once", "gates_command"]
