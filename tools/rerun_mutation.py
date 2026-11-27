"""D22: run mutation again for a landed ticket, on the commits that landed.

  python tools/rerun_mutation.py KEY [--repo NAME --base SHA --head SHA]

Host only, operator only. It takes the landed range from the host's approval record (or from --base
and --head for a ticket that has none), checks it against the trusted repository, makes a plain
throwaway copy of the head, and runs the gate's own mutation step on it inside the container, with
the same config and the same changed-line ranges (`gates.changed_line_map`). The result, the
engine's whole output and Stryker's raw report are added to the ticket's host records. Nothing
else is changed: no repository, card, run file or ledger. It refuses while a worker card of that
repository is running.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from pathlib import Path

from harness import HarnessError, hostkit, isolated, keys, pipeline, records, repos, trusted
from harness.gates import changed_line_map, deps_dir
from harness.mutation import LOG_NAME

RAW_REPORT = "reports/mutation/mutation.json"  # Stryker's own report, in the tree it ran on
# not `.json`: `records.load` globs `*-mutation-rerun-*.json` and would read the report as a record
RAW_SUFFIX = ".stryker-report"

CONTAINER_KIT = Path("/srv/lab/agent-harness")
Docker = Callable[[list[str], int], tuple[int, str]]


def kanban(args: list[str]) -> str:
    p = subprocess.run(
        ["docker", "exec", "-u", "hermes", "hermes", "hermes", "kanban", *args],
        capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip
    if p.returncode != 0:
        raise HarnessError(f"kanban {args[0]} failed ({p.returncode})")
    return p.stdout


def busy_card(board_json: str, repo: str) -> str | None:
    for c in json.loads(board_json):
        path = str(c.get("workspace_path") or "").rstrip("/")
        if c.get("status") == "running" and c.get("assignee") and path.endswith(f"/work/{repo}"):
            return c["title"]
    return None


def keep_raw_report(tree: Path, record: Path) -> Path | None:
    """Copy Stryker's whole report beside the record: the record lists only some survivors and no
    untested mutant. The tree is in the container's work folder, so only a plain file that really
    lies inside it is read."""
    report = tree / RAW_REPORT
    if not report.is_file() or report.resolve() != tree.resolve() / RAW_REPORT:
        return None  # nothing was written, or a link points somewhere else
    kept = record.with_name(record.stem + RAW_SUFFIX)
    shutil.copyfile(report, kept)
    return kept


def landed_range(args, root: Path) -> tuple[str, str, str]:
    """(repository, base, head)."""
    given = [args.base, args.head]
    if any(given) and not (all(given) and args.repo):
        raise HarnessError("give --repo, --base and --head together, or none of them")
    if all(given):
        return args.repo, args.base, args.head
    mine = [e for e in pipeline.read_registry(root) if e["key"] == args.key and not e["dropped"]]
    if not mine:
        raise HarnessError(f"{args.key} is not in the pipeline registry: give --repo --base --head")
    approvals = records.load(args.key, "approval", mine[-1]["loaded_at"], root)
    if not approvals:
        raise HarnessError(f"{args.key} has no approval record: it has not landed")
    data = approvals[-1]["data"]
    return mine[-1]["repo"], data["base"], data["head"]


def check_landed(tr: Path, base: str, head: str) -> None:
    for what, sha in (("base", base), ("head", head)):
        if len(sha) != 40 or not trusted.has_commit(tr, sha):
            raise HarnessError(f"the {what} must be a full commit sha of the trusted repository")
    for a, b, what in ((base, head, "base..head"), (head, trusted.trusted_main(tr), "the head")):
        p = subprocess.run(
            ["git", "-C", str(tr), "merge-base", "--is-ancestor", a, b],
            capture_output=True, check=False,
        )  # fmt: skip
        if p.returncode != 0:
            raise HarnessError(f"{what} is not a landed range of the trusted main")


def rerun(args, docker: Docker, board: Callable[[list[str]], str]) -> dict:
    root = Path(args.trusted_root)
    keys.check_key(args.key)
    repo, base, head = landed_range(args, root)
    kit = Path(args.kit)
    code_root = hostkit.code_root()
    base_cfg = tomllib.loads((code_root / "harness.toml").read_text())
    overlay = repos.registry(base_cfg).get(repo)
    if overlay is None:
        raise HarnessError(f"{repo} has no overlay in the reviewed config")
    cfg = repos.effective(base_cfg, kit / "work" / repo, code_root)
    tr = trusted.trusted_repo(kit / "work" / repo, root)
    check_landed(tr, base, head)
    busy = busy_card(board(["list", "--json"]), repo)
    if busy:
        raise HarnessError(f"a {repo} card is running ({busy}): run this when none is")
    parent = kit / "work" / "mutation-rerun"
    parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=f"{args.key}-", dir=parent))
    try:
        os.chmod(scratch, 0o755)
        tree = scratch / "wt"
        isolated._checkout(tr, head, tree)
        deps = deps_dir(cfg)
        if deps is not None and deps.is_dir():
            link = tree / "node_modules"
            if link.is_symlink() or link.is_file():
                link.unlink()
            elif link.is_dir():
                shutil.rmtree(link)
            link.symlink_to(deps)
        changed = {k: sorted(v) for k, v in changed_line_map(tr, base, head).items()}
        (scratch / "changed.json").write_text(json.dumps(changed))
        # only names the criteria whose tests cover a survivor: a report, written by a worker
        implement, source = {}, kit / "work" / "runs" / args.key / "implement.json"
        if source.is_file() and not source.is_symlink():
            try:
                implement = json.loads(source.read_text())
            except ValueError:
                implement = {}
        (scratch / "implement.json").write_text(json.dumps(implement))
        argv = ["docker", "exec", "--user", "hermes", "--workdir", str(scratch)]
        if args.pythonpath:
            argv += ["--env", f"PYTHONPATH={args.pythonpath}"]
        argv += [
            args.container, args.python or str(kit / ".venv-container/bin/python"), "-B",
            "-m", "harness.mutation", "--config", str(kit / "harness.toml"),
            "--overlay", str(kit / overlay), "--worktree", str(tree),
            "--changed", str(scratch / "changed.json"),
            "--implement", str(scratch / "implement.json"), "--out", str(scratch),
        ]  # fmt: skip
        cap = int(cfg.get("mutation", {}).get("time_cap_s", 300))
        code, out = docker(argv, cap + 120)
        result = scratch / "result.json"
        if code != 0 or result.is_symlink() or not result.is_file():
            raise HarnessError(f"the mutation run did not finish (exit {code}): {out[-400:]}")
        field = json.loads(result.read_text())
        now = time.time()
        saved = records.save(
            args.key,
            "mutation-rerun",
            {"repo": repo, "base": base, "head": head, "mutation": field},
            root,
            now,
        )
        log = scratch / LOG_NAME
        if log.is_file() and not log.is_symlink():
            shutil.copyfile(log, saved.with_name(saved.stem + ".log"))
        raw = keep_raw_report(tree, saved)
        return {"key": args.key, "repo": repo, "base": base, "head": head, "mutation": field,
                "record": str(saved), "raw_report": str(raw) if raw else None}  # fmt: skip
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def main(argv: list[str] | None = None, docker: Docker = isolated.docker_run, board=kanban) -> int:
    ap = argparse.ArgumentParser(prog="rerun_mutation")
    ap.add_argument("key")
    ap.add_argument("--repo")
    ap.add_argument("--base")
    ap.add_argument("--head")
    ap.add_argument("--trusted-root", default=str(trusted.TRUSTED_ROOT), help="tests only")
    ap.add_argument("--kit", default=str(CONTAINER_KIT), help="the container's kit folder")
    ap.add_argument("--container", default="hermes")
    ap.add_argument("--python", help="interpreter in the container (default: the kit's venv)")
    ap.add_argument("--pythonpath", help="tests only")
    args = ap.parse_args(argv)
    try:
        out = rerun(args, docker, board)
    except (HarnessError, OSError, ValueError, KeyError) as exc:
        print(f"rerun_mutation refused: {exc}", file=sys.stderr)
        return 2
    m = out["mutation"]
    shown = ("ran", "killed", "survived", "timeout", "no_tests", "unrun", "incomplete",
             "static_not_measured", "source_text_tests_left_out", "skipped", "error")  # fmt: skip
    print(json.dumps({**out, "mutation": {k: m[k] for k in shown if k in m}}, indent=1))
    return 1 if m.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
