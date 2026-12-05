"""M3 deterministic gates (BUILD_SPEC section 5), mutation excluded.

Standard library only. Never pushes, never touches the target repository's working tree:
all runs happen in temporary git worktrees that are removed afterwards.

Usage:
    python -m harness.gates --config harness.toml --repo <path> --base <sha> --head <sha> \
        --implement implement.json --acs readiness.json [--report gates.json]
Exit code: 0 when the gates pass, 1 when they fail, 2 on a harness error.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import HarnessError, mutation, repos

DEFAULT_TIMEOUT_S = 600
# Never run a hook or fsmonitor command that a repository's own .git/config or hooks dir names.
GIT_SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *GIT_SAFE, *args], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise HarnessError(
            f"git {' '.join(args)} failed in {repo} with exit {proc.returncode}: "
            f"{proc.stderr.strip()}"
        )
    return proc.stdout


def deps_dir(cfg: dict) -> Path | None:
    """`commands.deps_dir`: an installed dependency folder (JavaScript `node_modules`) that each
    fresh worktree gets as a symlink, because installing is not part of a gate or a proof."""
    d = cfg.get("commands", {}).get("deps_dir")
    return Path(d) if d else None


@contextmanager
def worktree(
    repo: Path, sha: str, parent: Path | None = None, deps: Path | None = None
) -> Iterator[Path]:
    """A detached worktree of `sha`, removed on exit. `parent` makes it visible to the container.

    `deps`, when it exists, is linked in as `node_modules`; the link is never part of a commit.
    """
    if parent is not None:
        parent.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="harness-wt-", dir=parent))
    path = root / "wt"
    _git(repo, "worktree", "add", "--detach", str(path), sha)
    try:
        if deps is not None and deps.is_dir() and not (path / "node_modules").exists():
            (path / "node_modules").symlink_to(deps)
        yield path
    finally:
        subprocess.run(
            ["git", "-C", str(repo), *GIT_SAFE, "worktree", "remove", "--force", str(path)],
            capture_output=True,
            check=False,
        )
        shutil.rmtree(root, ignore_errors=True)
        subprocess.run(
            ["git", "-C", str(repo), *GIT_SAFE, "worktree", "prune"],
            capture_output=True,
            check=False,
        )


def run_cmd(
    command: str, cwd: Path, timeout_s: int, substitutions: dict[str, str] | None = None
) -> tuple[int, str]:
    """Run `command` (split with shlex, no shell). `{key}` tokens are replaced per whole token."""
    tokens = shlex.split(command)
    subs = substitutions or {}
    argv = [subs.get(t[1:-1], t) if re.fullmatch(r"\{\w+\}", t) else t for t in tokens]
    try:
        proc = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, timeout=timeout_s, check=False
        )
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout_s}s: {command}"
    except FileNotFoundError as exc:
        raise HarnessError(f"command not found for {command!r} in {cwd}: {exc}") from exc
    return proc.returncode, (proc.stdout + proc.stderr)[-4000:]


DEFAULT_MAX_COLLECT_BYTES = 5_000_000


def run_collect(
    command: str, cwd: Path, timeout_s: int, max_bytes: int = DEFAULT_MAX_COLLECT_BYTES
) -> tuple[int, str]:
    """Like run_cmd, but the whole output is kept: the test ids are parsed from it, and a clipped
    list looks like a short one (D11). Output over `max_bytes` is a harness error, never a cut."""
    try:
        proc = subprocess.run(
            shlex.split(command), cwd=cwd, capture_output=True, text=True, timeout=timeout_s,
            check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout_s}s: {command}"
    except FileNotFoundError as exc:
        raise HarnessError(f"command not found for {command!r} in {cwd}: {exc}") from exc
    out = proc.stdout + proc.stderr
    size = len(out.encode("utf-8", "replace"))
    if size > max_bytes:
        raise HarnessError(
            f"collect output is {size} bytes, over [gates] max_collect_bytes={max_bytes}: "
            f"refusing to parse a partial test list ({command!r} in {cwd})"
        )
    return proc.returncode, out


def changed_files(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    """(status letter, path-in-head) pairs from `git diff --name-status`."""
    rows: list[tuple[str, str]] = []
    for line in _git(
        repo, "diff", "--no-ext-diff", "--no-textconv", "--name-status", base, head
    ).splitlines():
        parts = line.split("\t")
        status = parts[0][0]
        rows.append((status, parts[-1]))
    return rows


def changed_line_map(repo: Path, base: str, head: str) -> dict[str, set[int]]:
    """{file: lines added or changed in head}, from `git diff -U0` hunk headers."""
    out: dict[str, set[int]] = {}
    current = None
    for line in _git(
        repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "-U0", base, head
    ).splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
            out.setdefault(current, set())
        elif line.startswith("+++ "):
            current = None  # a deleted file has no added lines
        elif line.startswith("@@") and current:
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", line)
            if m:
                start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
                out[current].update(range(start, start + count))
    return out


def is_test_file(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, g) for g in globs)


PYTEST_NO_TESTS = (5,)  # pytest's exit code for "no tests collected": a legitimate empty result


def collect_ids(
    cmd: str, regex: str, cwd: Path, timeout_s: int, label: str,
    no_tests_codes: tuple[int, ...] = PYTEST_NO_TESTS,
    max_bytes: int = DEFAULT_MAX_COLLECT_BYTES,
) -> list[str]:  # fmt: skip
    """Test ids from the collect command. A collection failure is an error, not "no tests"."""
    code, out = run_collect(cmd, cwd, timeout_s, max_bytes)
    if code != 0 and code not in no_tests_codes:
        tail = "\n".join(out.strip().splitlines()[-8:])
        raise HarnessError(
            f"collecting tests failed on {label} with exit {code} ({cmd!r}):\n{tail}"
        )
    pattern = re.compile(regex)
    return [line.strip() for line in out.splitlines() if pattern.match(line.strip())]


def _step(command: str, cwd: Path, timeout_s: int) -> dict:
    if not command.strip():
        return {"ran": False, "passed": True, "exit": None}
    code, out = run_cmd(command, cwd, timeout_s)
    return {"ran": True, "passed": code == 0, "exit": code, "tail": out[-1000:] if code else ""}


def split_id(tid: str, sep: str = "::") -> tuple[str, str]:
    """(test file, name inside it) of a collected id; the separator is `commands.id_sep`."""
    file, _, name = tid.partition(sep)
    return file, name


def js_regex_escape(text: str) -> str:
    return re.sub(r"[.*+?^${}()|\[\]\\/]", lambda m: "\\" + m.group(0), text)


def id_substitutions(commands: dict, tid: str) -> dict[str, str]:
    """Tokens a command template may use for one test id: `{id}`, `{file}`, `{name}`, `{name_re}`
    (the name as an anchored regular expression, for runners that select by name pattern)."""
    file, name = split_id(tid, commands.get("id_sep", "::"))
    return {"id": tid, "file": file, "name": name, "name_re": f"^{js_regex_escape(name)}$"}


def resolve_id(raw: str, ids: list[str], sep: str = "::") -> str | None:
    """Full collected id for `raw`, or None. A short form (bare test name, or `file<sep>name` missing
    its directory) resolves only when exactly one collected id matches; otherwise it stays strict."""  # noqa: E501
    if raw in ids:
        return raw
    if sep not in raw:
        hits = [i for i in ids if i.rsplit(sep, 1)[-1] == raw]
    else:
        hits = [i for i in ids if i.endswith("/" + raw)]
    return hits[0] if len(hits) == 1 else None


def check_lineage(repo: Path, base: str, head: str, head_name: str) -> None:
    """The branch must fork from `base` and carry no other ticket's commits."""
    if _git(repo, "merge-base", base, head).strip() != base:
        raise HarnessError(f"head {head[:10]} does not descend from base {base[:10]}")
    own = head_name.removeprefix("refs/heads/")
    for sha in _git(repo, "rev-list", f"{base}..{head}").split():
        refs = _git(
            repo, "for-each-ref", "--contains", sha, "--format=%(refname:short)",
            "refs/heads/harness", "refs/heads/variant",
        ).split()  # fmt: skip
        others = [r for r in refs if r != own]
        if others:
            raise HarnessError(
                f"commit {sha[:10]} is also on {', '.join(others)}: the branch is stacked on "
                "another ticket's work"
            )


TRUSTED_MAIN_DIR = "trusted-main"  # <work_dir>/trusted-main/<repo name>.txt, one per repository


def trusted_main_copy(work_dir: Path, repo_name: str) -> Path:
    """Where the host writes its copy of `repo_name`'s trusted main, a hint for the gates."""
    if not repo_name or repo_name in (".", "..") or "/" in repo_name:
        raise HarnessError(f"no trusted-main copy for a repository named {repo_name!r}")
    return work_dir / TRUSTED_MAIN_DIR / f"{repo_name}.txt"


def check_trusted_main(cfg: dict, base: str, repo: Path) -> None:
    """Early check: `base` must be the trusted main the host recorded for `repo` (fails closed
    when required).

    The container can write this copy, so the authoritative check is the host's `advance_main`.
    """
    if not cfg.get("gates", {}).get("require_trusted_main", False):
        return
    work = cfg.get("project", {}).get("work_dir")
    if not work:
        raise HarnessError("require_trusted_main is set but project.work_dir is not")
    copy = trusted_main_copy(Path(work), repo.name)
    if not copy.is_file():
        raise HarnessError(f"{copy} is missing: cannot tell which main is trusted")
    if copy.read_text().strip() != base:
        raise HarnessError(
            f"base {base[:10]} is not the trusted main ({copy.read_text().strip()[:10]}): main was "
            "changed outside the reviewer runner"
        )


def run_gates(
    cfg: dict, repo: Path, base: str, head: str, implement: dict, acs: list[str],
    branch: str | None = None,
) -> dict:  # fmt: skip
    if not acs:
        raise HarnessError("no acceptance criteria given (--acs readiness.json has none)")
    commands = cfg["commands"]
    max_per_ac = int(cfg.get("tests", {}).get("max_per_ac", 3))
    timeout_s = int(cfg.get("gates", {}).get("cmd_timeout_s", DEFAULT_TIMEOUT_S))
    head_name = branch or head  # the branch whose own commits are not "another ticket's"
    base = _git(repo, "rev-parse", base).strip()
    head = _git(repo, "rev-parse", head).strip()
    check_lineage(repo, base, head, head_name)
    check_trusted_main(cfg, base, repo)

    changes = changed_files(repo, base, head)
    test_globs = commands.get("test_globs", ["tests/*"])
    changed_tests = [(s, p) for s, p in changes if is_test_file(p, test_globs)]
    existing_tests_touched = any(s in ("M", "D", "R") for s, _ in changed_tests)

    deps = deps_dir(cfg)
    sep = commands.get("id_sep", "::")
    no_tests = tuple(commands.get("no_tests_exit_codes", PYTEST_NO_TESTS))
    max_collect = int(cfg.get("gates", {}).get("max_collect_bytes", DEFAULT_MAX_COLLECT_BYTES))
    with worktree(repo, base, deps=deps) as base_wt, worktree(repo, head, deps=deps) as head_wt:
        base_ids = collect_ids(
            commands["collect"], commands["collect_regex"], base_wt, timeout_s,
            f"base {base[:10]}", no_tests, max_collect,
        )  # fmt: skip
        head_ids = collect_ids(
            commands["collect"], commands["collect_regex"], head_wt, timeout_s,
            f"head {head[:10]}", no_tests, max_collect,
        )  # fmt: skip
        base_set, head_set = set(base_ids), set(head_ids)
        new_ids = [i for i in head_ids if i not in base_set]
        removed_ids = [i for i in base_ids if i not in head_set]

        # FAIL_TO_PASS: base + the test files that changed in head, nothing else.
        for status, path in changed_tests:
            if status in ("A", "M", "R", "C"):
                dest = base_wt / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(head_wt / path, dest)
        passes_on_base, fails_on_head, valid = [], [], []
        for tid in new_ids:
            subs = id_substitutions(commands, tid)
            base_pass = run_cmd(commands["test_one"], base_wt, timeout_s, subs)[0] == 0
            head_pass = run_cmd(commands["test_one"], head_wt, timeout_s, subs)[0] == 0
            if base_pass:
                passes_on_base.append(tid)
            if not head_pass:
                fails_on_head.append(tid)
            if not base_pass and head_pass:
                valid.append(tid)

        lint = _step(commands.get("lint", ""), head_wt, timeout_s)
        typecheck = _step(commands.get("typecheck", ""), head_wt, timeout_s)
        p2p_cmd = commands.get("test_affected") or commands["test_full"]
        pass_to_pass = _step(p2p_cmd, head_wt, timeout_s)
        mutation_field = mutation.gate_field(  # only a run that errored twice changes `passed`
            cfg, head_wt, changed_line_map(repo, base, head), implement, test_globs, is_test_file
        )

    valid_set = set(valid)
    resolved_ids: dict[str, str] = {}

    def fix(raw: str) -> str:
        full = resolve_id(raw, head_ids, sep)
        if full is not None and full != raw:
            resolved_ids[raw] = full
        return full if full is not None else raw

    mapping: dict[str, list[str]] = {}
    for entry in implement.get("ac_tests", []):
        mapping.setdefault(entry["ac"], []).extend(fix(t) for t in entry.get("test_ids", []))
    mapped = {t for ids in mapping.values() for t in ids}
    missing_acs, over_budget = [], []
    for ac in acs:  # the criteria come from triage, not from the implementer's own list
        good = [t for t in mapping.get(ac, []) if t in valid_set]
        if not good:
            missing_acs.append(ac)
        if len(good) > max_per_ac:
            over_budget.append({"ac": ac, "valid_tests": len(good), "max": max_per_ac})
    unknown_acs = [ac for ac in mapping if ac not in set(acs)]
    extra = {fix(e["id"]) for e in implement.get("extra_tests", [])}
    unmapped = [t for t in new_ids if t not in mapped and t not in extra]

    passed = (
        lint["passed"]
        and typecheck["passed"]
        and not fails_on_head
        and not missing_acs
        and pass_to_pass["passed"]
        and not mutation_field.get("failed")
    )
    return {
        "base": base,
        "head": head,
        "passed": passed,
        "existing_tests_touched": existing_tests_touched,
        "deleted_test_files": [p for s, p in changed_tests if s == "D"],
        "unknown_acs": unknown_acs,
        "base_ids": len(base_ids),
        "head_ids": len(head_ids),
        "new_ids": new_ids,
        "removed_ids": removed_ids,
        "valid_tests": valid,
        "passes_on_base": passes_on_base,
        "fails_on_head": fails_on_head,
        "missing_acs": missing_acs,
        "over_budget": over_budget,
        "unmapped": unmapped,
        "resolved_ids": resolved_ids,
        "lint": lint,
        "typecheck": typecheck,
        "pass_to_pass": pass_to_pass,
        "critic_needed": bool(passes_on_base or over_budget or unmapped),
        "mutation": mutation_field,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness.gates")
    ap.add_argument("--config", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--branch", help="the head's own branch name when --head is a sha")
    ap.add_argument("--implement", required=True)
    ap.add_argument("--acs", required=True, help="a JSON file with acceptance_criteria: [{id}]")
    ap.add_argument("--report")
    ap.add_argument("--overlay", help="a per-repository TOML laid over --config (see repos.py)")
    args = ap.parse_args(argv)
    try:
        cfg = tomllib.loads(Path(args.config).read_text())
        if args.overlay:
            cfg = repos.merge(cfg, repos.load_overlay(Path(args.overlay)))
        implement = json.loads(Path(args.implement).read_text())
        readiness = json.loads(Path(args.acs).read_text())
        acs = [c["id"] for c in readiness["acceptance_criteria"]]
        report = run_gates(cfg, Path(args.repo), args.base, args.head, implement, acs, args.branch)
    except (HarnessError, OSError, KeyError, TypeError, ValueError) as exc:
        print(f"harness.gates error: {exc}", file=sys.stderr)
        return 2
    mutation.keep_output(report["mutation"], Path(args.report).parent if args.report else None)
    text = json.dumps(report, indent=2)
    if args.report:
        Path(args.report).write_text(text + "\n")
    else:
        print(text)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
