"""D3: mutation testing on the changed lines, as a gate field that reports and blocks only an error.

For Python the engine is mutmut: it mutates the changed source files, runs the tests per mutant, and
the survivors are then filtered to the lines the diff changed. Each survivor is attributed to the
acceptance criteria whose tests *cover* it (mutmut's `tests-for-mutant`), so the report says "AC3's
tests execute this line and still pass when it is mutated". A survivor no test covers is reported
separately. The whole run has a time cap; a partial run is marked `incomplete`.

The counts never change `passed`: they are report-only until the reviewer decides otherwise. A run
that errors (no result at all) is retried once with half the workers; if the retry errors too, the
field is `failed` and the gates fail (`gate_field`).
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path

from . import HarnessError

Run = Callable[[str, Path, int], tuple[int, str]]
# An engine's result carries this key when the run errored and gave no mutation result at all;
# `gate_field` takes it out and retries once
ERRORED = "_errored"
STATUS = re.compile(r"^\s+(\S+): (.+?)\s*$")


def run_full(command: str, cwd: Path, timeout_s: int) -> tuple[int, str]:
    """Like gates.run_cmd but keeps the whole output (the results list is long); 124 on timeout."""
    try:
        proc = subprocess.run(
            shlex.split(command), cwd=cwd, capture_output=True, text=True, timeout=timeout_s,
            check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout_s}s: {command}"
    except FileNotFoundError as exc:
        raise HarnessError(f"command not found for {command!r} in {cwd}: {exc}") from exc
    return proc.returncode, proc.stdout + proc.stderr


FAILED = re.compile(r"^FAILED (\S+::\S+)", re.M)  # pytest's short summary, one line per test
MAX_ASIDE = 8  # pytest stops at the first failure, so each such test costs one more run


def parse_results(text: str) -> dict[str, str]:
    """{mutant name: status} from `mutmut results --all true`."""
    out = {}
    for line in text.splitlines():
        m = STATUS.match(line)
        if m and "__mutmut_" in m.group(1):
            out[m.group(1)] = m.group(2)
    return out


def parse_show(text: str) -> tuple[str, str] | None:
    """(original line, mutated line) from `mutmut show`: the first `-`/`+` pair of the diff."""
    removed = added = None
    for line in text.splitlines():
        if line.startswith(("---", "+++")):
            continue
        if line.startswith("-") and removed is None:
            removed = line[1:]
        elif line.startswith("+") and added is None:
            added = line[1:]
    return (removed, added) if removed is not None and added is not None else None


def mutant_tail(mutant: str) -> str:
    """`pkg.a.x_sub__mutmut_3` -> `x_sub`: mutmut's name for the function, without the module."""
    return mutant.rsplit(".", 1)[-1].split("__mutmut_")[0]


def function_name(mutant: str) -> str:
    """`pkg.a.x_sub__mutmut_3` -> `sub`; `pkg.a.xǁKlassǁrun__mutmut_1` -> `run`."""
    tail = mutant_tail(mutant)
    return tail.split("ǁ")[-1] if "ǁ" in tail else tail.removeprefix("x_")


def module_file(mutant: str, root: Path, changed: tuple[str, ...] = ()) -> Path | None:
    """The file a mutant is in; under a `src/` layout its name leaves the first folders out."""
    parts = mutant.split("__mutmut_")[0].split(".")[:-1]
    for rel in (Path(*parts).with_suffix(".py"), Path(*parts) / "__init__.py"):
        if (root / rel).is_file():
            return rel
        for known in changed:
            if Path(known).parts[-len(rel.parts) :] == rel.parts:
                return Path(known)
    return None


def locate(source: str, func: str, original: str) -> list[int]:
    """Source lines of the mutated statement: inside function `func`, text equal to `original`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines()
    hits: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == func:
            for n in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                if lines[n - 1].strip() == original.strip():
                    hits.append(n)
    return sorted(set(hits))


def changed_functions(source: str, lines: set[int]) -> list[str]:
    """mutmut's names (`x_func`, `xǁKlassǁmethod`) for the top-level functions and the methods of
    top-level classes that hold one of `lines`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    funcs = ast.FunctionDef | ast.AsyncFunctionDef
    found = [(n, f"x_{n.name}") for n in tree.body if isinstance(n, funcs)]
    found += [
        (n, f"xǁ{c.name}ǁ{n.name}")
        for c in tree.body
        if isinstance(c, ast.ClassDef)
        for n in c.body
        if isinstance(n, funcs)
    ]
    return sorted(
        name
        for node, name in found
        if any(node.lineno <= line <= (node.end_lineno or node.lineno) for line in lines)
    )


def ac_for_tests(implement: dict) -> dict[str, list[str]]:
    return {e["ac"]: list(e.get("test_ids", [])) for e in implement.get("ac_tests", [])}


def run_python(
    cfg: dict,
    wt: Path,
    changed: dict[str, set[int]],
    implement: dict,
    run: Run,
    test_globs: list[str],
    is_test: Callable[[str, list[str]], bool],
    workers: int | None = None,
) -> dict:
    """`workers`, when given, replaces `[mutation] max_children` (the retry of an errored run)."""
    m = cfg.get("mutation", {})
    cmd = m.get("cmd")
    if not cmd:
        raise HarnessError("mutation.cmd is not set")
    cap = int(m.get("time_cap_s", 300))
    configured = m.get("max_children")
    if configured is not None and (type(configured) is not int or configured < 1):
        raise HarnessError(
            f"[mutation] max_children must be a whole number above 0: {configured!r}"
        )
    workers = configured if workers is None else workers
    # mutmut starts one worker per CPU core. When every test session starts its own database, that
    # many at once miss mutmut's time limit and the mutants count as timeouts, not as measured
    go = f"{cmd} run" if workers is None else f"{cmd} run --max-children {workers}"
    src = sorted(
        p for p in changed if p.endswith(".py") and not is_test(p, test_globs) and changed[p]
    )
    if not src:
        return {"ran": False, "skipped": "no changed source lines to mutate"}
    # mutmut mutates every function of a file. Left to itself it spends the time cap on functions
    # the diff never touched, and the mutants on the changed lines are cut off: name the functions
    targets = sorted({f for p in src for f in changed_functions((wt / p).read_text(), changed[p])})
    if not targets:
        return {"ran": False, "skipped": "no changed line is inside a function"}
    go += "".join(f" {shlex.quote(f'*.{f}__mutmut_*')}" for f in targets)
    parents = {Path(p).parent for p in src}
    # mutmut walks a source folder to the bottom and stops on a file it meets twice, so a folder
    # under another one named here must not be named itself
    dirs = sorted(str(d) for d in parents if not any(a in parents for a in d.parents))
    keep = {str(Path(p)) for p in src}
    outside = {".git", "mutants", "node_modules", "__pycache__"}
    others = sorted(
        str(q.relative_to(wt))
        for d in dirs
        for q in (wt / d).rglob("*.py")
        if str(q.relative_to(wt)) not in keep
        and not any(n in outside or n.startswith(".venv") for n in q.relative_to(wt).parts)
    )
    skip = {*outside, "setup.cfg", *dirs}
    also = sorted(
        e.name for e in wt.iterdir() if e.name not in skip and not e.name.startswith(".venv")
    )  # tests may read README.md, pyproject.toml, fixtures: mutmut copies only what it is told to
    started = time.monotonic()
    aside: list[str] = []
    while True:
        (wt / "setup.cfg").write_text(
            "[mutmut]\n"
            "source_paths =\n" + "".join(f"  {d}/\n" for d in dirs) + "do_not_mutate =\n"
            + "".join(f"  {o}\n" for o in others)
            + "pytest_add_cli_args_test_selection =\n  tests/\n"
            + "".join(f"  --deselect={t}\n" for t in aside)
            + "also_copy =\n" + "".join(f"  {a}\n" for a in also)
        )  # fmt: skip
        code, out = run(go, wt, cap)
        incomplete = code == 124
        _, listing = run(f"{cmd} results --all true", wt, 60)
        status = parse_results(listing)
        if "nothing matches" in out:
            return {"ran": False, "skipped": "mutmut made no mutant in the changed functions"}
        if not status:
            return {"ran": True, ERRORED: True,
                    "error": f"mutmut produced no results (exit {code}): {out[-300:]}"}  # fmt: skip
        status = {n: v for n, v in status.items() if mutant_tail(n) in targets}
        unchecked = sum(1 for v in status.values() if v == "not checked")
        if status and unchecked < len(status):
            break
        # mutmut's own first test run failed and nothing was tested. A test that reads the text
        # of a source file fails on mutmut's rewritten copy of it: leave that test out and go again
        failed = [t for t in FAILED.findall(out) if t not in aside]
        if "failed to collect stats" not in out or not failed or len(aside) >= MAX_ASIDE:
            tail = " ".join(out.strip().splitlines()[-3:])[:300]
            error = f"mutmut checked no mutant ({unchecked} not checked): {tail}"
            return {"ran": True, "engine": "mutmut", "blocking": False, "incomplete": incomplete,
                    ERRORED: True, "error": error}  # fmt: skip
        aside += failed
    left_out = {"source_text_tests_left_out": aside} if aside else {}
    by_ac = ac_for_tests(implement)
    deadline = started + cap * 1.5  # reading results is cheap but each `show` starts a process
    survivors, counts = [], {"killed": 0, "survived": 0, "timeout": 0, "no_tests": 0, "other": 0}
    limit = int(m.get("max_survivors_listed", 30))
    for name, st in sorted(status.items()):
        if time.monotonic() > deadline:
            incomplete = True
            break
        rel = module_file(name, wt, tuple(src))
        _, shown = run(f"{cmd} show {name}", wt, 60)
        pair = parse_show(shown)
        lines = []
        if rel and pair:
            lines = locate((wt / rel).read_text(), function_name(name), pair[0])
        in_scope = [n for n in lines if n in changed.get(str(rel), set())]
        if not in_scope:
            continue  # not on a line the diff changed
        if st == "killed":
            counts["killed"] += 1
        elif st == "timeout":
            counts["timeout"] += 1
        elif st in ("no tests", "skipped"):
            counts["no_tests"] += 1
        elif st == "survived":
            counts["survived"] += 1
            if len(survivors) < limit:
                _, tl = run(f"{cmd} tests-for-mutant {name}", wt, 60)
                tests = [t.strip() for t in tl.splitlines() if "::" in t and " " not in t.strip()]
                survivors.append({
                    "mutant": name, "file": str(rel), "line": in_scope[0],
                    "original": pair[0].strip(), "mutated": pair[1].strip(), "tests": tests,
                    "acs": sorted(a for a, ids in by_ac.items() if set(ids) & set(tests)),
                })  # fmt: skip
        else:
            counts["other"] += 1
    per_ac = {a: sorted(s["mutant"] for s in survivors if a in s["acs"]) for a in by_ac}
    return {
        "ran": True, "engine": "mutmut", "incomplete": incomplete,
        "seconds": round(time.monotonic() - started, 1), **counts, **left_out,
        "summary": (
            f"killed {counts['killed']}, survived {counts['survived']}, "
            f"timeout {counts['timeout']}, no tests {counts['no_tests']}"
            + (f"; {len(aside)} test(s) that read source text left out" if aside else "")
        ),
        "survivors": survivors,
        "survivors_by_ac": {a: v for a, v in per_ac.items() if v},
        "uncovered_survivors": [s["mutant"] for s in survivors if not s["tests"]],
        "blocking": False,
    }  # fmt: skip


# The engine's whole output travels under this key until `keep_output` moves it to a file.
OUTPUT = "_output"
MAX_OUTPUT_BYTES = 5_000_000
LOG_NAME = "mutation-output.log"


def keep_output(field: dict, folder: Path | None) -> dict:
    """Write the engine's whole output into the run folder and name the file in the field. The run
    folder is worker-writable: the file is replaced, so a planted link is not written through."""
    out = field.pop(OUTPUT, None)
    if out is None or folder is None:
        return field
    try:
        data = out.encode("utf-8", "replace")[-MAX_OUTPUT_BYTES:]
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".mutation-")
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, folder / LOG_NAME)
        field["log"] = LOG_NAME
    except OSError as exc:  # report-only, like the rest of this field
        field["log_error"] = str(exc)[:200]
    return field


JS_SUFFIXES = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")


def line_ranges(lines: set[int]) -> list[tuple[int, int]]:
    """Contiguous runs of changed lines: {2,3,4,9} -> [(2, 4), (9, 9)]."""
    out: list[tuple[int, int]] = []
    for n in sorted(lines):
        if out and n == out[-1][1] + 1:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


def norm_test(name: str) -> str:
    return " ".join(name.replace(" > ", " ").split())


def source_text_tests(cfg: dict, wt: Path, test_globs: list[str], is_test) -> list[str]:
    """`[mutation] source_text_tests` (D22): tests that judge the *text* of the source files.

    Stryker rewrites the files it mutates (its helper even contains `new Function`), so such a test
    reads the rewritten text, fails the unmutated run, and no mutation result is written. The list
    is in the reviewed config; every entry must name an existing test file, or the run is an error:
    a stale entry must not silently stop meaning anything.
    """
    value = cfg.get("mutation", {}).get("source_text_tests", [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise HarnessError("[mutation] source_text_tests must be a list of paths")
    for v in value:
        if any(c in v for c in "*?[]") or v.startswith("/") or ".." in v.split("/"):
            raise HarnessError(f"[mutation] source_text_tests takes exact paths, no globs: {v!r}")
        path = wt / v
        if path.is_symlink() or not path.is_file() or not is_test(v, test_globs):
            raise HarnessError(f"[mutation] source_text_tests names no existing test file: {v!r}")
    return sorted(set(value))


@contextlib.contextmanager
def set_aside(wt: Path, names: list[str]) -> Iterator[None]:
    """Take `names` out of the throwaway worktree for the engine's run, and put them back. The
    gates have already run them on the real code (this is the last step that uses the tree)."""
    with tempfile.TemporaryDirectory(prefix="harness-aside-") as hold:
        moved: list[tuple[Path, Path]] = []
        try:
            for i, name in enumerate(names):
                kept = Path(hold) / str(i)
                shutil.move(wt / name, kept)
                moved.append((kept, wt / name))
            yield
        finally:
            for kept, original in moved:
                shutil.move(kept, original)


# Stryker runs a "hybrid" static mutant (code run once at import that some test also loads) against
# only the tests that loaded it, even when others would kill it. So with this on, a static mutant
# that "survived" has not been measured (D23). Off would run every test per static mutant: untimed.
IGNORE_STATIC = True
STRYKER_CONCURRENCY = 6  # Stryker's `concurrency`; the retry of an errored run uses half


def summary(counts: dict) -> str:
    """The counts in words, for whoever reads the gate report."""
    return (
        f"killed {counts['killed']}, survived {counts['survived']}, timeout {counts['timeout']}, "
        f"no tests {counts['no_tests']}, unrun {counts['unrun']}, "
        f"static (not measured) {counts['static_not_measured']}"
    )


def run_stryker(
    cfg: dict,
    wt: Path,
    changed: dict[str, set[int]],
    implement: dict,
    run: Run,
    test_globs: list[str],
    is_test: Callable[[str, list[str]], bool],
    workers: int | None = None,
) -> dict:
    """Stryker with the Vitest runner, `mutate` limited to the changed line ranges. `workers`, when
    given, replaces the concurrency (the retry of an errored run)."""
    m = cfg.get("mutation", {})
    cmd = m.get("js_cmd")
    if not cmd:
        raise HarnessError("mutation.js_cmd is not set")
    cap = int(m.get("time_cap_s", 300))
    aside = source_text_tests(cfg, wt, test_globs, is_test)  # checked even if nothing is mutated
    data = set(cfg.get("review", {}).get("data_modules", []))  # D19: no logic in them to mutate
    src = {
        p: ls
        for p, ls in changed.items()
        if p.endswith(JS_SUFFIXES) and ls and p not in data and not is_test(p, test_globs)
    }
    if not src:
        return {"ran": False, "skipped": "no changed source lines to mutate"}
    ranges = [f"{p}:{a}-{b}" for p, ls in sorted(src.items()) for a, b in line_ranges(ls)]
    report = "reports/mutation/mutation.json"
    (wt / "stryker.config.json").write_text(
        json.dumps(
            {
                "testRunner": "vitest",
                "mutate": ranges,
                "reporters": ["json"],
                "jsonReporter": {"fileName": report},
                "coverageAnalysis": "perTest",
                "timeoutMS": int(m.get("mutant_timeout_ms", 20000)),
                "concurrency": STRYKER_CONCURRENCY if workers is None else workers,
                # must stay off: when on, Stryker adds `// @ts-nocheck` to every copied JS file,
                # so a test that compares committed bytes fails the unmutated run (FXL-8)
                "disableTypeChecks": False,
                "ignoreStatic": IGNORE_STATIC,
            }
        )  # fmt: skip
    )
    started = time.monotonic()
    with set_aside(wt, aside):
        code, out = run(f"{cmd} run", wt, cap)
    incomplete = code == 124
    left_out = {"source_text_tests_left_out": aside} if aside else {}
    try:
        data = json.loads((wt / report).read_text())
    except (OSError, ValueError):
        if incomplete:
            return {"ran": True, "engine": "stryker", "incomplete": True, "blocking": False,
                    OUTPUT: out, **left_out,
                    "error": f"stryker hit the {cap}s cap before it wrote a report"}  # fmt: skip
        return {"ran": True, OUTPUT: out, **left_out, ERRORED: True,
                "error": f"stryker wrote no report (exit {code}): {out[-300:]}"}  # fmt: skip
    by_ac = ac_for_tests(implement)
    ac_of: dict[tuple[str, str], list[str]] = {}
    for ac, ids in by_ac.items():
        for tid in ids:
            f, _, name = tid.partition(" > ")
            ac_of.setdefault((f, norm_test(name)), []).append(ac)
    names = {
        t["id"]: (f, norm_test(t["name"]))
        for f, info in data.get("testFiles", {}).items()
        for t in info.get("tests", [])
    }
    counts = {"killed": 0, "survived": 0, "timeout": 0, "no_tests": 0, "other": 0, "unrun": 0,
              "static_not_measured": 0}  # fmt: skip
    survivors = []
    limit = int(m.get("max_survivors_listed", 30))
    for f, info in sorted(data.get("files", {}).items()):
        text = info.get("source", "").splitlines()
        for mu in info.get("mutants", []):
            line = mu["location"]["start"]["line"]
            if line not in changed.get(f, set()):
                continue
            st = mu["status"]
            if st == "Killed":
                counts["killed"] += 1
            elif st == "Timeout":
                counts["timeout"] += 1
            elif st == "NoCoverage":
                counts["no_tests"] += 1
            elif st == "Survived" and mu.get("testsCompleted") == 0 and mu.get("coveredBy"):
                counts["unrun"] += 1  # the engine ran no test for it: unknown, not "survived"
            elif st == "Survived" and IGNORE_STATIC and mu.get("static") is True:
                counts["static_not_measured"] += 1  # D23: not a survivor, and not listed as one
            elif st == "Survived":
                counts["survived"] += 1
                if len(survivors) < limit:
                    original = text[line - 1].strip() if line <= len(text) else ""
                    cov = [names[t] for t in mu.get("coveredBy", []) if t in names]
                    acs = sorted({a for key in cov for a in ac_of.get(key, [])})
                    survivors.append({
                        "mutant": f"{f}:{line}:{mu['mutatorName']}#{mu['id']}", "file": f,
                        "line": line, "original": original,
                        "mutated": mu.get("replacement", ""),
                        "tests": [f"{a} > {b}" for a, b in cov], "acs": acs,
                    })  # fmt: skip
            else:
                counts["other"] += 1
    per_ac = {a: sorted(s["mutant"] for s in survivors if a in s["acs"]) for a in by_ac}
    warning = (
        f"Stryker ran no test for {counts['unrun']} mutants that tests cover, so their result is "
        "unknown, not 'survived'. Stryker 9.6.1 with Vitest 5 did this for tests inside "
        "describe() blocks; Stryker 10.1.1 does not. Check the installed version."
        if counts["unrun"]
        else None
    )
    return {
        OUTPUT: out,
        **left_out,
        "ran": True, "engine": "stryker", "incomplete": incomplete, "warning": warning,
        "seconds": round(time.monotonic() - started, 1), **counts, "survivors": survivors,
        "summary": summary(counts),
        "survivors_by_ac": {a: v for a, v in per_ac.items() if v},
        "uncovered_survivors": [s["mutant"] for s in survivors if not s["tests"]],
        "blocking": False,
    }  # fmt: skip


def configured_workers(cfg: dict) -> int:
    """The workers a first run uses: Stryker's concurrency, or mutmut's `max_children` (one per CPU
    core when it is not set)."""
    m = cfg.get("mutation", {})
    if m.get("engine", "mutmut") == "stryker":
        return STRYKER_CONCURRENCY
    n = m.get("max_children")
    return n if type(n) is int and n >= 1 else (os.cpu_count() or 1)


def gate_field(
    cfg: dict,
    wt: Path,
    changed: dict[str, set[int]],
    implement: dict,
    test_globs: list[str],
    is_test: Callable[[str, list[str]], bool],
    run: Run = run_full,
) -> dict:
    """The `mutation` field of the gates report. Never raises. A run that errored is retried once
    with half the workers; when the retry errors too, the field is `failed` and fails the gates."""
    m = cfg.get("mutation", {})
    if not m.get("enabled", False):
        return {"ran": False, "skipped": "mutation testing is off ([mutation] enabled = false)"}
    name = m.get("engine", "mutmut")
    try:
        engine = {"mutmut": run_python, "stryker": run_stryker}.get(name)
        if engine is None:
            raise HarnessError(f"unknown mutation engine {m.get('engine')!r}")
        first = engine(cfg, wt, changed, implement, run, test_globs, is_test)
    except (HarnessError, OSError, ValueError) as exc:
        return {"ran": False, "error": str(exc)[:300], "blocking": False}
    if not first.pop(ERRORED, False):
        return first
    workers = max(1, configured_workers(cfg) // 2)
    retried = {"workers": workers, "first_error": first["error"]}
    try:
        again = engine(cfg, wt, changed, implement, run, test_globs, is_test, workers=workers)
    except (HarnessError, OSError, ValueError) as exc:
        again = {"ran": True, ERRORED: True, "error": str(exc)[:300]}
    if OUTPUT in first or OUTPUT in again:
        again[OUTPUT] = (
            f"{first.get(OUTPUT, '')}\n--- retry with {workers} worker(s) ---\n"
            f"{again.get(OUTPUT, '')}"
        )
    if not again.pop(ERRORED, False):
        if "summary" in again:
            again["summary"] += f"; retried once with {workers} worker(s) after an errored run"
        return {**again, "retried": retried}
    return {
        **again, "engine": name, "retried": retried, "failed": True, "blocking": True,
        "error": (
            f"{name} errored twice, the retry with {workers} worker(s) as well. "
            f"First: {first['error']} | Retry: {again['error']}"
        ),
    }  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    """The container half of `tools/rerun_mutation.py`: the gate's mutation step, alone, on a
    prepared throwaway tree, with the gate's config. Writes `result.json` and the output."""
    from . import repos
    from .gates import is_test_file

    ap = argparse.ArgumentParser(prog="harness.mutation")
    for name in ("--config", "--overlay", "--worktree", "--changed", "--implement", "--out"):
        ap.add_argument(name, required=True)
    args = ap.parse_args(argv)
    cfg = repos.merge(
        tomllib.loads(Path(args.config).read_text()), repos.load_overlay(Path(args.overlay))
    )
    changed = {k: set(v) for k, v in json.loads(Path(args.changed).read_text()).items()}
    implement = json.loads(Path(args.implement).read_text())
    globs = cfg.get("commands", {}).get("test_globs", ["tests/*"])
    out = Path(args.out)
    field = gate_field(cfg, Path(args.worktree), changed, implement, globs, is_test_file)
    keep_output(field, out)
    (out / "result.json").write_text(json.dumps(field, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
