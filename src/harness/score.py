"""Score the hidden tests against the trusted `main`, inside the container.

Host side: a worktree of the trusted main under `work/prove/`, hidden tests copied in. The tests run
in the container as `hermes` (never on the host). One pass/fail line per hidden test.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

from . import HarnessError, trusted
from .gates import run_cmd, worktree

KIT = Path("/srv/lab/agent-harness")


def parse_junit(xml_path: Path) -> list[tuple[str, str]]:
    """[(test id, "pass"|"fail"|"error"|"skip")] from a JUnit file."""
    rows = []
    for case in ET.parse(xml_path).getroot().iter("testcase"):
        tid = f"{case.get('classname', '').replace('.', '/')}.py::{case.get('name')}"
        status = "pass"
        if case.find("failure") is not None:
            status = "fail"
        elif case.find("error") is not None:
            status = "error"
        elif case.find("skipped") is not None:
            status = "skip"
        rows.append((tid, status))
    return rows


def score(cfg: dict, work_repo: Path, hidden: Path, kit: Path = KIT, root: Path | None = None):
    tr = trusted.trusted_repo(work_repo, root)
    sha = trusted.trusted_main(tr)
    template = cfg.get("review", {}).get("prove_cmd")
    if not template:
        raise HarnessError("review.prove_cmd is not set; refusing to run tests on the host")
    timeout = int(cfg.get("gates", {}).get("cmd_timeout_s", 600))
    prove_dir = kit / "work" / "prove"
    with worktree(tr, sha, prove_dir) as wt:
        (wt / "tests").mkdir(exist_ok=True)
        for f in sorted(hidden.glob("test_*.py")):
            shutil.copyfile(f, wt / "tests" / f.name)
        xml = Path(tempfile.mkdtemp(prefix="harness-score-", dir=prove_dir)) / "r.xml"
        try:
            # "{{id}}" in the template becomes "{id}"; here the whole suite runs, so use "tests".
            cmd = template.format(cwd=wt, xml=xml).replace("{id}", "tests")
            code, out = run_cmd(cmd, wt, timeout)
            if not xml.exists():
                raise HarnessError(
                    f"no junit report from the scoring run (exit {code}): {out[-300:]}"
                )
            rows = parse_junit(xml)
        finally:
            shutil.rmtree(xml.parent, ignore_errors=True)
    hidden_names = {f.name for f in hidden.glob("test_*.py")}
    return sha, rows, hidden_names


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness.score")
    ap.add_argument("--config", default=str(KIT / "harness.host.toml"))
    ap.add_argument("--repo", default=str(KIT / "work" / "fixture-repo"))
    ap.add_argument("--hidden", default=str(KIT / "eval" / "fixture" / "hidden"))
    args = ap.parse_args(argv)
    cfg = tomllib.loads(Path(args.config).read_text())
    sha, rows, hidden_names = score(cfg, Path(args.repo), Path(args.hidden))
    hidden_rows = [r for r in rows if Path(r[0].split("::")[0]).name in hidden_names]
    baseline = [r for r in rows if r not in hidden_rows]
    print(f"trusted main {sha[:10]}")
    for tid, status in hidden_rows:
        print(f"{status.upper():5} {tid}")
    ok = sum(1 for _, s in hidden_rows if s == "pass")
    base_ok = sum(1 for _, s in baseline if s == "pass")
    print(f"hidden: {ok}/{len(hidden_rows)} pass; baseline: {base_ok}/{len(baseline)} pass")
    return 0 if ok == len(hidden_rows) and base_ok == len(baseline) else 1


if __name__ == "__main__":
    sys.exit(main())
