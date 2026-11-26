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
import tomllib
from pathlib import Path

from . import HarnessError, hostkit, repos, score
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


def run(
    cfg: dict, repo: Path, hidden: Path, history: Path, ticket: str, kit: Path, root=None
) -> dict:
    """Score the hidden folder, compare with the history, record the result. Returns the summary."""
    st = score.score_settings(cfg)
    files = sorted(hidden.glob(st["hidden_glob"]))
    if not files:
        raise HarnessError(f"no hidden test files ({st['hidden_glob']}) in {hidden}")
    sha, rows, names = score.score(cfg, repo, hidden, kit, root)

    def file_of(tid: str) -> str:
        return Path(split_id(tid, st["sep"])[0]).name

    status = {tid: s for tid, s in rows if file_of(tid) in names}
    prev = read_history(history)
    before = set(prev["passed"])
    now_pass = {tid for tid, s in status.items() if s == "pass"}
    regressions = sorted(before - now_pass)  # a test that vanished counts: it no longer passes
    per_file = []
    for f in files:
        n = len(re.findall(st["count_regex"], f.read_text(), re.M))
        mine = [(t, s) for t, s in status.items() if file_of(t) == f.name]
        passed = sum(1 for _, s in mine if s == "pass")
        per_file.append(
            {
                "file": f.name,
                "passed": passed,
                "total": n,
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
    summary = run(
        cfg,
        repo,
        Path(args.hidden),
        Path(args.history),
        args.ticket,
        KIT,
        Path(args.trusted_root) if args.trusted_root else None,
    )
    print(markdown(summary) if args.markdown else json.dumps(summary))
    return 4 if summary["regressions"] else 0


if __name__ == "__main__":
    sys.exit(main())
