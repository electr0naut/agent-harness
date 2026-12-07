"""D10: the hidden acceptance suite. The reviewer writes the tests; workers never see them.

After a ticket completes, the whole hidden folder runs against the trusted `main` (through
`harness.score`, inside the container) and each test's result is compared with the host-only
history. A test that passed before and does not pass now is a regression: it is reported, and the
caller holds the queue. Files for features that are not built yet fail on import, which is normal.

Run on the host: `python -m harness.acceptance --repo <work repo> --hidden <host-only folder>
--history <host-only json> --ticket FXL-2`. Exit 0: no regression. Exit 4: a regression.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import tomllib
from pathlib import Path

from . import HarnessError, copies, hostkit, isolated, repos, score
from .gates import split_id

KIT = Path("/srv/lab/agent-harness")


def read_history(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {"passed": [], "runs": []}
    except (OSError, ValueError) as exc:
        raise HarnessError(f"acceptance history {path} is unreadable or corrupt: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("passed"), list):
        raise HarnessError(f"acceptance history {path} is corrupt: unexpected shape")
    data.setdefault("runs", [])
    return data


def write_history(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def retire(history: Path, tests: list[str], decision_id: str, reason: str) -> int:
    """D19: take hidden tests out of the "has passed" list on purpose, and say so in the history.

    All or nothing: every id must be in the list, written exactly (no globs, no repeats). A retired
    id that passes again later is simply a pass again.
    """
    if not tests:
        raise HarnessError("no test ids to retire")
    if len(set(tests)) != len(tests):
        raise HarnessError("a test id is listed twice")
    data = read_history(history)
    unknown = [t for t in tests if t not in data["passed"]]
    if unknown:
        raise HarnessError(
            f"not in the passed list, so nothing was retired: {'; '.join(unknown[:5])}"
        )
    data["passed"] = sorted(set(data["passed"]) - set(tests))
    data.setdefault("retired", []).append(
        {
            "id": decision_id,
            "tests": sorted(tests),
            "reason": reason,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
    )
    write_history(history, data)
    return len(tests)


def retired_ids(data: dict) -> set[str]:
    return {t for entry in data.get("retired", []) for t in entry.get("tests", [])}


def expected_files(cfg: dict, repo_name: str, ticket: str, hidden: Path) -> list[str]:
    """D24: the hidden files that must pass in full once `ticket` has landed, from the reviewed
    `[expected_hidden.<repo>]` table. A ticket that is not in it: none. A malformed entry, or a
    file that is not in the host copy, is an error: the run does not happen and the gate stays shut.
    """
    table = cfg.get("expected_hidden", {})
    if not isinstance(table, dict) or not isinstance(table.get(repo_name, {}), dict):
        raise HarnessError("[expected_hidden] must hold one table per repository")
    mine = table.get(repo_name, {})
    if ticket not in mine:
        return []
    names = mine[ticket]
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        raise HarnessError(f"[expected_hidden.{repo_name}] {ticket} must be a list of file names")
    present = {p.name for p in hidden.glob(score.score_settings(cfg)["hidden_glob"])}
    missing = sorted(set(names) - present)
    if missing:
        raise HarnessError(
            f"{ticket} expects hidden files that are not in the host copy: {', '.join(missing)}"
        )
    return sorted(set(names))


def judge_expected(names: list[str], rows: list, declared: dict[str, int], file_of) -> list[dict]:
    """One line per expected file. In full: it has results, all of them pass, and there are at
    least as many as the tests it declares (a skipped, vanished or unloadable test is not a pass).
    """
    out = []
    for name in names:
        mine = [(t, s) for t, s in rows if file_of(t) == name]
        passed = sum(1 for _, s in mine if s == "pass")
        total = max(len(mine), declared.get(name, 0))
        out.append(
            {
                "file": name,
                "passed": passed,
                "total": total,
                "ok": total > 0 and passed == total,
                "not_passing": sorted([t, s] for t, s in mine if s != "pass"),
            }
        )
    return out


def unmet(result: dict) -> list[dict]:
    return [e for e in result.get("expected", []) if not e["ok"]]


def hold_reason(result: dict) -> str:
    """Why this result keeps the gate shut, in words; "" when it does not."""
    parts = []
    if result.get("regressions"):
        parts.append("hidden regression")
    short = unmet(result)
    if short:
        files = ", ".join(f"{e['file']} {e['passed']} of {e['total']}" for e in short)
        parts.append(f"expected hidden tests not passing: {files}")
    return "; ".join(parts)


def run(
    cfg: dict, repo: Path, hidden: Path, history: Path, ticket: str, kit: Path, root=None
) -> dict:
    """Score the hidden folder, compare with the history, record the result. Returns the summary."""
    st = score.score_settings(cfg)
    files = sorted(hidden.glob(st["hidden_glob"]))
    if not files:
        raise HarnessError(f"no hidden test files ({st['hidden_glob']}) in {hidden}")
    expected = expected_files(cfg, repo.name, ticket, hidden)  # before anything runs
    # D20: never under work/: a separate no-network container, from a host-only folder
    sha, rows, names = isolated.score(cfg, repo, hidden, root)

    def file_of(tid: str) -> str:
        return Path(split_id(tid, st["sep"])[0]).name

    status = {tid: s for tid, s in rows if file_of(tid) in names}
    prev = read_history(history)
    before = set(prev["passed"])
    # A test that passed before and fails now may only have lost a race for the machine: the whole
    # suite runs once more, and a test that passes there is a pass, named in the evidence. One that
    # fails twice, or that no longer exists, stays a regression.
    suspects = {t for t in before if t in status and status[t] != "pass"}
    on_rerun: list[str] = []
    if suspects:
        sha2, rows2, _ = isolated.score(cfg, repo, hidden, root)
        again = {tid for tid, s in rows2 if s == "pass"} if sha2 == sha else set()
        on_rerun = sorted(suspects & again)
        status.update(dict.fromkeys(on_rerun, "pass"))
    now_pass = {tid for tid, s in status.items() if s == "pass"}
    regressions = sorted(before - now_pass)  # a test that vanished counts: it no longer passes
    # retired on purpose and not passing: named apart, so it can never hide another regression
    retired = sorted(retired_ids(prev) - now_pass - before)
    per_file = []
    for f in files:
        n = len(re.findall(st["count_regex"], f.read_text(), re.M))
        mine = [(t, s) for t, s in status.items() if file_of(t) == f.name]
        passed = sum(1 for _, s in mine if s == "pass")
        per_file.append(
            {
                "file": f.name,
                "passed": passed,
                # a parametrised test gives several results for one declaration
                "total": max(n, len(mine)),
                "import_error": not passed and any(s == "error" for _, s in mine),
            }
        )
    summary = {
        "ticket": ticket,
        "trusted_main": sha,
        "files": per_file,
        "passed": len(now_pass),
        "total": sum(x["total"] for x in per_file),
        "newly_passing": sorted(now_pass - before),
        "regressions": regressions,
        "passed_on_rerun": on_rerun,
        "retired": retired,
        "failing": sorted([t, s] for t, s in status.items() if s != "pass"),
        # from every result row, not from `status`: two tests of one name must not hide one another
        "expected": judge_expected(
            expected, rows, {x["file"]: x["total"] for x in per_file}, file_of
        ),
    }
    prev["passed"] = sorted(before | now_pass)  # "ever passed": a regression stays flagged
    prev["runs"].append({"ticket": ticket, "main": sha, "passed": len(now_pass)})
    write_history(history, prev)
    return summary


def markdown(summary: dict) -> str:
    out = [
        f"Hidden acceptance suite on trusted main `{summary['trusted_main'][:10]}`: "
        f"**{summary['passed']}/{summary['total']}** pass.",
        "",
        "| file | passed | total | note |",
        "|---|---|---|---|",
    ]
    for f in summary["files"]:
        note = "module did not import (feature not built yet?)" if f["import_error"] else ""
        out.append(f"| {f['file']} | {f['passed']} | {f['total']} | {note} |")
    out.append("")
    if summary.get("expected"):
        out.append(f"Hidden files expected to pass in full once {summary['ticket']} has landed:")
        for e in summary["expected"]:
            verdict = "met" if e["ok"] else "**NOT MET**"
            out.append(f"- `{e['file']}`: {e['passed']} of {e['total']} pass, {verdict}")
            out.extend(f"  - `{t}` ({s})" for t, s in e["not_passing"])
        out.append("")
    if summary.get("copies"):
        c = summary["copies"]
        out.append(
            f"Host copies from commit `{c['commit'][:12]}`: {c['hidden_files']} hidden test files."
        )
        out.append("")
    if summary.get("retired"):
        out.append(
            "Retired on purpose (not counted): " + ", ".join(f"`{r}`" for r in summary["retired"])
        )
        out.append("")
    if "failing" in summary:
        out.append("Failing hidden tests, by name:")
        out.extend([f"- `{t}` ({s})" for t, s in summary["failing"]] or ["- none"])
        out.append("")
    if summary.get("passed_on_rerun"):
        out.append(
            "Failed in the first run and passed when the suite ran again (counted as passing): "
            + ", ".join(f"`{r}`" for r in summary["passed_on_rerun"])
        )
        out.append("")
    out.append(
        f"Newly passing: {len(summary['newly_passing'])}. "
        + (
            "**REGRESSIONS (passed before, not now): "
            + ", ".join(f"`{r}`" for r in summary["regressions"])
            + "**"
            if summary["regressions"]
            else "No regressions."
        )
    )
    return "\n".join(out)


def verify_hidden(cfg: dict, repo_name: str, hidden: Path, root: Path | None = None) -> dict | None:
    """D19: when `hidden` is the repository's recorded copy, check it against the record first.
    Any other folder (a scratch run) is not a recorded copy and is reported as none."""
    t = copies.table(cfg, repo_name)
    if t is None or hidden.resolve() != (copies.home(root) / t.hidden_to).resolve():
        return None
    return copies.verify(cfg, repo_name, root)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness.acceptance")
    ap.add_argument("--config", default=str(hostkit.code_root() / "harness.host.toml"))
    ap.add_argument("--repo", required=True)
    ap.add_argument("--hidden", required=True)
    ap.add_argument("--history", required=True)
    ap.add_argument("--ticket", required=True)
    ap.add_argument("--trusted-root")
    ap.add_argument("--markdown", action="store_true", help="print a table instead of JSON")
    args = ap.parse_args(argv)
    base = tomllib.loads(Path(args.config).read_text())
    repo = Path(args.repo)
    cfg = repos.effective(base, repo, hostkit.code_root())  # overlays come from the code root
    try:
        used = verify_hidden(cfg, repo.name, Path(args.hidden))
    except HarnessError as exc:
        print(f"harness.acceptance refused: {exc}", file=sys.stderr)
        return 2
    summary = run(
        cfg,
        repo,
        Path(args.hidden),
        Path(args.history),
        args.ticket,
        KIT,
        Path(args.trusted_root) if args.trusted_root else None,
    )
    summary["copies"] = used
    print(markdown(summary) if args.markdown else json.dumps(summary))
    return 4 if summary["regressions"] else 0


if __name__ == "__main__":
    sys.exit(main())
