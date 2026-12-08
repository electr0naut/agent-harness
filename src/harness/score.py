"""Score the hidden tests against the trusted `main`, inside the container.

Host side: a worktree of the trusted main under `work/prove/`, hidden tests copied in. The tests run
in the container as `hermes` (never on the host). One pass/fail line per hidden test.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

from . import HarnessError, trusted
from .gates import deps_dir, run_cmd, split_id, worktree

KIT = Path("/srv/lab/agent-harness")
UNHANDLED = "vitest unhandled errors"  # the suite Vitest reports a dead worker under


def parse_junit(xml_path: Path, style: str = "pytest", sep: str = "::") -> list[tuple[str, str]]:
    """[(test id, "pass"|"fail"|"error"|"skip")] from a JUnit file.

    `pytest`: classname is the dotted module. `file`: classname is the test file path (Vitest); a
    case named after its own file is the runner's report that the file could not be loaded.

    Vitest lists every test of a file whose worker died (killed for memory, say) as a case with no
    failure, and reports the death once, apart, under `UNHANDLED`. Such a case never ran: it is an
    error, not a pass. An unhandled error that names no file of the report puts every pass in doubt.
    """
    root = ET.parse(xml_path).getroot()
    cases = list(root.iter("testcase"))
    crashed: set[str] = set()
    if style == "file":
        files = {c.get("classname", "") for c in cases} - {UNHANDLED, ""}
        for case in cases:
            if case.get("classname") != UNHANDLED:
                continue
            text = case.get("name", "") + "".join(
                (e.get("message") or "") + (e.text or "") for e in case
            )
            named = {f for f in files if f in text}
            crashed |= named or files
    rows = []
    for case in cases:
        classname, name = case.get("classname", ""), case.get("name", "")
        unloadable = False
        if style == "file":
            unloadable = name == classname
            tid = f"{classname}{sep}<collection>" if unloadable else f"{classname}{sep}{name}"
        elif classname:
            tid = f"{classname.replace('.', '/')}.py::{name}"
        else:  # a collection error is reported as a case named after the module
            tid = f"{name.replace('.', '/')}.py::<collection>"
        status = "pass"
        if unloadable:
            status = "error"
        elif case.find("failure") is not None:
            status = "fail"
        elif case.find("error") is not None:
            status = "error"
        elif case.find("skipped") is not None:
            status = "skip"
        elif classname in crashed:
            status = "error"
        rows.append((tid, status))
    return rows


def score_settings(cfg: dict) -> dict:
    """`[score]` with today's pytest values as defaults."""
    sc = cfg.get("score", {})
    return {
        "style": sc.get("junit_style", "pytest"),
        "hidden_glob": sc.get("hidden_glob", "test_*.py"),
        "tests_dir": sc.get("tests_dir", "tests"),
        "count_regex": sc.get("count_regex", r"^\s*def test_"),
        "run_all": sc.get("run_all", "tests --continue-on-collection-errors"),
        "cmd": sc.get("cmd", ""),
        "sep": cfg.get("commands", {}).get("id_sep", "::"),
    }


def score(cfg: dict, work_repo: Path, hidden: Path, kit: Path = KIT, root: Path | None = None):
    st = score_settings(cfg)
    # D20: this scorer checks out under work/, which workers can read. It is for the public eval
    # folders only; anything in the host-only state folder goes through `harness.isolated`.
    private = trusted.TRUSTED_ROOT.parent.resolve()
    if private in hidden.resolve().parents:
        raise HarnessError(
            f"{hidden} is host-only: it is never copied under work/. Use harness.acceptance."
        )
    tr = trusted.trusted_repo(work_repo, root)
    sha = trusted.trusted_main(tr)
    template = st["cmd"] or cfg.get("review", {}).get("prove_cmd")
    if not template:
        raise HarnessError("review.prove_cmd is not set; refusing to run tests on the host")
    timeout = int(cfg.get("gates", {}).get("cmd_timeout_s", 600))
    prove_dir = kit / "work" / "prove"
    with worktree(tr, sha, prove_dir, deps_dir(cfg)) as wt:
        (wt / st["tests_dir"]).mkdir(exist_ok=True)
        for f in sorted(hidden.glob(st["hidden_glob"])):
            shutil.copyfile(f, wt / st["tests_dir"] / f.name)
        xml = Path(tempfile.mkdtemp(prefix="harness-score-", dir=prove_dir)) / "r.xml"
        try:
            # "{{id}}" in prove_cmd becomes "{id}"; the whole suite runs. `score.cmd` has no id.
            cmd = template.format(cwd=wt, xml=xml).replace("{id}", st["run_all"]).strip()
            code, out = run_cmd(cmd, wt, timeout)
            if not xml.exists():
                raise HarnessError(
                    f"no junit report from the scoring run (exit {code}): {out[-300:]}"
                )
            rows = parse_junit(xml, st["style"], st["sep"])
        finally:
            shutil.rmtree(xml.parent, ignore_errors=True)
    hidden_names = {f.name for f in hidden.glob(st["hidden_glob"])}
    return sha, rows, hidden_names


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness.score")
    ap.add_argument("--config", default=str(KIT / "harness.host.toml"))
    ap.add_argument("--repo", default=str(KIT / "work" / "fixture-repo"))
    ap.add_argument("--hidden", default=str(KIT / "eval" / "fixture" / "hidden"))
    ap.add_argument("--trusted-root", help="trusted repo folder (tests use a throwaway one)")
    args = ap.parse_args(argv)
    cfg = tomllib.loads(Path(args.config).read_text())
    st = score_settings(cfg)
    sha, rows, hidden_names = score(
        cfg,
        Path(args.repo),
        Path(args.hidden),
        root=Path(args.trusted_root) if args.trusted_root else None,
    )

    def file_of(tid: str) -> str:
        return Path(split_id(tid, st["sep"])[0]).name

    hidden_rows = [r for r in rows if file_of(r[0]) in hidden_names]
    baseline = [r for r in rows if r not in hidden_rows]
    print(f"trusted main {sha[:10]}")
    expected = 0
    for f in sorted(Path(args.hidden).glob(st["hidden_glob"])):  # an uncollectable file scores 0
        n = len(re.findall(st["count_regex"], f.read_text(), re.M))
        expected += n
        got = [r for r in hidden_rows if file_of(r[0]) == f.name]
        passed = sum(1 for _, s in got if s == "pass")
        print(
            f"{f.name}: {passed}/{n} pass"
            + (
                "  (module did not import)"
                if not passed and any(s == "error" for _, s in got)
                else ""
            )
        )
    ok = sum(1 for _, s in hidden_rows if s == "pass")
    base_ok = sum(1 for _, s in baseline if s == "pass")
    print(f"hidden: {ok}/{expected} pass; baseline: {base_ok}/{len(baseline)} pass")
    return 0 if ok == expected and base_ok == len(baseline) else 1


if __name__ == "__main__":
    sys.exit(main())
