"""D3: mutation testing on the changed lines (mutmut), report-only."""

import subprocess
import sys
from pathlib import Path

import pytest

from harness import HarnessError, gates, mutation
from harness.gates import is_test_file
from harness.gates import run_gates as _run_gates
from harness.mutation import (
    ac_for_tests,
    function_name,
    gate_field,
    locate,
    module_file,
    parse_results,
    parse_show,
)

MUTMUT = Path("/srv/lab/agent-harness/.venv-mutation/bin/mutmut")
PY = sys.executable

RESULTS = """
    pkg.calc.x_clamp__mutmut_1: killed
    pkg.calc.x_clamp__mutmut_2: survived
    pkg.calc.x_clamp__mutmut_3: survived
    pkg.calc.x_old__mutmut_1: survived
    pkg.calc.x_clamp__mutmut_4: timeout
    pkg.calc.x_clamp__mutmut_5: no tests
"""


def test_parse_results_reads_names_and_statuses():
    got = parse_results(RESULTS)
    assert got["pkg.calc.x_clamp__mutmut_2"] == "survived"
    assert got["pkg.calc.x_clamp__mutmut_5"] == "no tests" and len(got) == 6
    assert parse_results("warnings.warn('x')\n  some: text") == {}


def test_parse_show_takes_the_first_removed_and_added_line():
    text = "# n: survived\n--- a.py\n+++ a.py\n@@ -1,2 +1,2 @@\n def f(a):\n-    return a + 1\n+    return a - 1\n"
    assert parse_show(text) == ("    return a + 1", "    return a - 1")
    assert parse_show("# nothing") is None


def test_function_and_module_names_follow_mutmut_naming(tmp_path):
    assert function_name("pkg.calc.x_clamp__mutmut_3") == "clamp"
    assert function_name("pkg.calc.xǁMoneyǁadd__mutmut_1") == "add"
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "calc.py").write_text("x = 1\n")
    assert module_file("pkg.calc.x_clamp__mutmut_3", tmp_path) == Path("pkg/calc.py")
    assert module_file("pkg.zzz.x_f__mutmut_1", tmp_path) is None


def test_locate_finds_the_statement_inside_the_named_function_only():
    src = "def old():\n    return a + 1\n\n\ndef new(a):\n    return a + 1\n"
    assert locate(src, "new", "    return a + 1") == [6]
    assert locate(src, "old", "return a + 1") == [2]
    assert locate("def (:", "f", "x") == []


def test_ac_for_tests_maps_criteria_to_test_ids():
    impl = {"ac_tests": [{"ac": "AC1", "test_ids": ["t.py::a"]}, {"ac": "AC2", "test_ids": []}]}
    assert ac_for_tests(impl) == {"AC1": ["t.py::a"], "AC2": []}


# ---- the run, with a fake mutmut ----


class FakeMutmut:
    def __init__(self, results=RESULTS, run_code=0, shows=None, tests=None):
        self.calls, self.results, self.run_code = [], results, run_code
        self.shows = shows or {}
        self.tests = tests or {}

    def __call__(self, command, cwd, timeout):
        self.calls.append(command)
        if command.split()[1] == "run":
            return self.run_code, "done"
        if "results" in command:
            return 0, self.results
        name = command.split()[-1]
        if " show " in command:
            return 0, self.shows.get(name, "")
        return 0, self.tests.get(name, "")


def show(old, new):
    return f"# x\n--- a\n+++ a\n@@ -1,2 +1,2 @@\n def f():\n-{old}\n+{new}\n"


@pytest.fixture
def pkg(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "other.py").write_text("y = 1\n")
    (tmp_path / "pkg" / "calc.py").write_text(
        "def old(a):\n    return a + 1\n\n\ndef clamp(x, lo, hi):\n    if lo > hi:\n        raise ValueError\n    return max(lo, min(x, hi))\n"
    )
    return tmp_path


CFG = {"mutation": {"enabled": True, "cmd": "mutmut", "time_cap_s": 30}}
IMPL = {
    "ac_tests": [
        {"ac": "AC1", "test_ids": ["tests/t.py::a"]},
        {"ac": "AC2", "test_ids": ["tests/t.py::b"]},
    ]
}  # noqa: E501
CHANGED = {"pkg/calc.py": {5, 6, 7, 8}, "tests/t.py": {1, 2}}
ONLY = " '*.x_clamp__mutmut_*'"  # the run names the one function CHANGED touches


def fake_for(pkg_):
    return FakeMutmut(
        shows={
            "pkg.calc.x_clamp__mutmut_1": show("    return max(lo, min(x, hi))", "    return max(None, min(x, hi))"),
            "pkg.calc.x_clamp__mutmut_2": show("    return max(lo, min(x, hi))", "    return max(lo, min(x, None))"),
            "pkg.calc.x_clamp__mutmut_3": show("    if lo > hi:", "    if lo >= hi:"),
            "pkg.calc.x_old__mutmut_1": show("    return a + 1", "    return a - 1"),
            "pkg.calc.x_clamp__mutmut_4": show("    return max(lo, min(x, hi))", "    return min(lo, min(x, hi))"),
            "pkg.calc.x_clamp__mutmut_5": show("    raise ValueError", "    raise ValueError()"),
        },
        tests={
            "pkg.calc.x_clamp__mutmut_2": "tests/t.py::a\n",
            "pkg.calc.x_clamp__mutmut_3": "",
        },
    )  # fmt: skip


def run(pkg_, fake, cfg=CFG, changed=CHANGED):
    return mutation.run_python(cfg, pkg_, changed, IMPL, fake, ["tests/*"], is_test_file)


def test_report_counts_only_mutants_on_changed_lines_and_attributes_survivors(pkg):
    fake = fake_for(pkg)
    rep = run(pkg, fake)
    assert rep["engine"] == "mutmut" and rep["blocking"] is False and rep["incomplete"] is False
    assert (
        rep["killed"] == 1 and rep["survived"] == 2 and rep["timeout"] == 1 and rep["no_tests"] == 1
    )
    assert {s["mutant"] for s in rep["survivors"]} == {
        "pkg.calc.x_clamp__mutmut_2",
        "pkg.calc.x_clamp__mutmut_3",
    }  # noqa: E501
    assert all(
        s["line"] in {6, 8} for s in rep["survivors"]
    )  # old()'s mutant (line 2) is out of scope
    cov = next(s for s in rep["survivors"] if s["mutant"].endswith("_2"))
    assert cov["acs"] == ["AC1"] and cov["tests"] == ["tests/t.py::a"] and cov["line"] == 8
    assert rep["survivors_by_ac"] == {"AC1": ["pkg.calc.x_clamp__mutmut_2"]}
    assert rep["uncovered_survivors"] == ["pkg.calc.x_clamp__mutmut_3"]  # no test runs this line


def test_only_the_changed_files_are_mutated(pkg):
    run(pkg, fake_for(pkg))
    cfg = (pkg / "setup.cfg").read_text()
    assert "pkg/" in cfg and "pkg/calc.py" not in cfg.split("do_not_mutate")[0]
    assert "pkg/other.py" in cfg.split("do_not_mutate")[1]  # unchanged sibling: not mutated
    assert "pkg/__init__.py" in cfg.split("do_not_mutate")[1]


def test_a_folder_under_another_changed_folder_is_named_once(pkg):
    (pkg / "pkg" / "api").mkdir()
    (pkg / "pkg" / "api" / "health.py").write_text("def ok():\n    return 1\n")
    (pkg / "pkg" / "api" / "__init__.py").write_text("")
    (pkg / "pkg" / "api" / "__pycache__").mkdir()
    (pkg / "pkg" / "api" / "__pycache__" / "x.py").write_text("")
    run(pkg, fake_for(pkg), changed=CHANGED | {"pkg/api/health.py": {1, 2}})
    paths, rest = (pkg / "setup.cfg").read_text().split("do_not_mutate")
    assert paths.split() == ["[mutmut]", "source_paths", "=", "pkg/"]  # mutmut walks down itself
    spared = rest.split("pytest_add_cli_args")[0].split()
    assert "pkg/api/__init__.py" in spared and "pkg/api/health.py" not in spared
    assert not any("__pycache__" in name for name in spared)


def test_tests_only_changes_have_nothing_to_mutate(pkg):
    rep = run(pkg, FakeMutmut(), changed={"tests/t.py": {1}})
    assert rep == {"ran": False, "skipped": "no changed source lines to mutate"}


def test_time_cap_marks_the_run_incomplete(pkg):
    rep = run(pkg, FakeMutmut(results=RESULTS, run_code=124))
    assert rep["incomplete"] is True and rep["blocking"] is False


def test_survivor_list_is_capped(pkg):
    cfg = {"mutation": {**CFG["mutation"], "max_survivors_listed": 1}}
    rep = run(pkg, fake_for(pkg), cfg=cfg)
    assert rep["survived"] == 2 and len(rep["survivors"]) == 1


def test_no_results_is_reported_as_an_error_not_a_pass(pkg):
    rep = run(pkg, FakeMutmut(results=""))
    assert "no results" in rep["error"] and rep["ran"] is True


def test_gate_field_is_off_by_default_and_never_raises(pkg):
    assert gate_field({}, pkg, CHANGED, IMPL, ["tests/*"], is_test_file)["ran"] is False
    boom = lambda *a: (_ for _ in ()).throw(OSError("no mutmut"))  # noqa: E731
    out = gate_field(CFG, pkg, CHANGED, IMPL, ["tests/*"], is_test_file, run=boom)
    assert out["ran"] is False and "no mutmut" in out["error"] and out["blocking"] is False
    bad = gate_field({"mutation": {"enabled": True}}, pkg, CHANGED, IMPL, ["tests/*"], is_test_file)
    assert "mutation.cmd" in bad["error"]


# ---- inside the gates ----


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.invalid", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def commit(repo, files, msg):
    for rel, body in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


CALC = "def clamp(x, lo, hi):\n    if lo > hi:\n        raise ValueError('bad range')\n    return max(lo, min(x, hi))\n"  # noqa: E501
WEAK = "from pkg.calc import clamp\n\n\ndef test_inside():\n    assert clamp(5, 0, 10) == 5\n"
STRONG = (
    WEAK
    + "\n\ndef test_low():\n    assert clamp(-1, 0, 10) == 0\n\n\ndef test_high():\n    assert clamp(11, 0, 10) == 10\n\n\ndef test_bad():\n    import pytest\n\n    with pytest.raises(ValueError):\n        clamp(1, 5, 0)\n"
)  # noqa: E501


def gates_cfg(enabled=True):
    return {
        "commands": {
            "lint": "", "typecheck": "", "test_affected": "",
            "test_full": f"{PY} -m pytest -q", "test_one": f"{PY} -m pytest -q {{id}}",
            "collect": f"{PY} -m pytest --collect-only -q", "collect_regex": r"^\S+::\S+",
            "test_globs": ["tests/*"],
        },
        "tests": {"max_per_ac": 3},
        "gates": {"cmd_timeout_s": 120},
        "mutation": {"enabled": enabled, "cmd": str(MUTMUT), "time_cap_s": 120},
    }  # fmt: skip


@pytest.fixture
def calc_repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    base = commit(r, {"pkg/__init__.py": "", "tests/__init__.py": "", "README.md": "x\n"}, "base")
    return r, base


def test_survivors_never_change_passed(calc_repo, monkeypatch):
    r, base = calc_repo
    head = commit(r, {"pkg/calc.py": CALC, "tests/test_calc.py": WEAK}, "head")
    fake = {
        "ran": True,
        "engine": "mutmut",
        "survived": 9,
        "survivors": [{"mutant": "m"}],
        "blocking": False,
    }  # noqa: E501
    monkeypatch.setattr(mutation, "run_python", lambda *a, **k: fake)
    impl = {
        "ac_tests": [{"ac": "AC1", "test_ids": ["tests/test_calc.py::test_inside"]}],
        "extra_tests": [],
    }  # noqa: E501
    rep = _run_gates(gates_cfg(), r, base, head, impl, ["AC1"])
    assert rep["mutation"] == fake and rep["passed"] is True  # report-only


def test_the_gate_report_says_mutation_is_off_by_default(calc_repo):
    r, base = calc_repo
    head = commit(r, {"pkg/calc.py": CALC, "tests/test_calc.py": WEAK}, "head")
    impl = {
        "ac_tests": [{"ac": "AC1", "test_ids": ["tests/test_calc.py::test_inside"]}],
        "extra_tests": [],
    }  # noqa: E501
    rep = _run_gates(gates_cfg(enabled=False), r, base, head, impl, ["AC1"])
    assert rep["mutation"]["ran"] is False and "off" in rep["mutation"]["skipped"]


IN_HERMES = Path("/opt/hermes")  # the container the real engines are installed for


def mutmut_usable() -> bool:
    """True only where the container's venv can actually run (its interpreter path exists). Outside
    that container nothing of the live kit is looked at: this runs while tests are collected."""
    if not IN_HERMES.is_dir() or not MUTMUT.exists():
        return False
    try:
        return subprocess.run([str(MUTMUT), "--version"], capture_output=True).returncode == 0
    except OSError:
        return False


needs_mutmut = pytest.mark.skipif(
    not mutmut_usable(), reason="mutmut is installed in the container's .venv-mutation only"
)


ADD = "def add(a, b):\n    return a + b\n"
WEAK_ADD = (
    "from pkg.calc import add\n\n\ndef test_zero():\n    assert add(0, 0) == 0\n"  # + or - give 0
)
STRONG_ADD = "from pkg.calc import add\n\n\ndef test_sum():\n    assert add(2, 3) == 5\n"


@needs_mutmut
def test_real_mutmut_a_weak_test_lets_a_mutant_survive_and_a_strong_one_kills_it(calc_repo):
    r, base = calc_repo
    weak = commit(r, {"pkg/calc.py": ADD, "tests/test_calc.py": WEAK_ADD}, "weak")
    impl = {
        "ac_tests": [{"ac": "AC1", "test_ids": ["tests/test_calc.py::test_zero"]}],
        "extra_tests": [],
    }  # noqa: E501
    rep = _run_gates(gates_cfg(), r, base, weak, impl, ["AC1"])
    m = rep["mutation"]
    assert m["ran"] and m["engine"] == "mutmut" and m["survived"] == 1, m
    assert rep["passed"] is True and m["blocking"] is False  # the weak suite still "passes"
    s = m["survivors"][0]
    assert s["file"] == "pkg/calc.py" and s["line"] == 2 and s["acs"] == ["AC1"]
    assert s["original"] == "return a + b" and s["mutated"] == "return a - b"
    assert m["survivors_by_ac"] == {"AC1": [s["mutant"]]} and m["uncovered_survivors"] == []
    git(r, "checkout", "-q", "-b", "strong", base)
    strong = commit(r, {"pkg/calc.py": ADD, "tests/test_calc.py": STRONG_ADD}, "strong")
    impl2 = {
        "ac_tests": [{"ac": "AC1", "test_ids": ["tests/test_calc.py::test_sum"]}],
        "extra_tests": [],
    }  # noqa: E501
    rep2 = _run_gates(gates_cfg(), r, base, strong, impl2, ["AC1"])
    assert rep2["mutation"]["survived"] == 0 and rep2["mutation"]["killed"] >= 1, rep2["mutation"]
    assert gates.GIT_SAFE  # keep the import honest


# ---- Stryker (JavaScript, Vitest) ----

STRYKER_REPORT = {
    "files": {
        "src/chunk.js": {
            "source": "export function chunk(items, size) {\n  if (size < 1) throw new RangeError('x');\n  const out = [];\n  for (let i = 0; i < items.length; i += size) out.push(items.slice(i, i + size));\n  return out;\n}\n",
            "mutants": [
                {
                    "id": "1",
                    "mutatorName": "ConditionalExpression",
                    "replacement": "false",
                    "status": "Killed",
                    "coveredBy": ["0"],
                    "killedBy": ["0"],
                    "location": {
                        "start": {"line": 2, "column": 7},
                        "end": {"line": 2, "column": 15},
                    },
                },
                {
                    "id": "2",
                    "mutatorName": "EqualityOperator",
                    "replacement": "size <= 1",
                    "status": "Survived",
                    "coveredBy": ["0", "1"],
                    "location": {
                        "start": {"line": 2, "column": 7},
                        "end": {"line": 2, "column": 15},
                    },
                },
                {
                    "id": "3",
                    "mutatorName": "ConditionalExpression",
                    "replacement": "false",
                    "status": "Survived",
                    "coveredBy": ["1"],
                    "location": {
                        "start": {"line": 4, "column": 19},
                        "end": {"line": 4, "column": 35},
                    },
                },
                {
                    "id": "4",
                    "mutatorName": "ArithmeticOperator",
                    "replacement": "i -= size",
                    "status": "NoCoverage",
                    "coveredBy": [],
                    "location": {
                        "start": {"line": 4, "column": 37},
                        "end": {"line": 4, "column": 46},
                    },
                },
                {
                    "id": "5",
                    "mutatorName": "EqualityOperator",
                    "replacement": "x",
                    "status": "Timeout",
                    "coveredBy": ["0"],
                    "location": {
                        "start": {"line": 2, "column": 7},
                        "end": {"line": 2, "column": 9},
                    },
                },
                {
                    "id": "6",
                    "mutatorName": "StringLiteral",
                    "replacement": '""',
                    "status": "Survived",
                    "coveredBy": ["0"],
                    "location": {
                        "start": {"line": 1, "column": 1},
                        "end": {"line": 1, "column": 2},
                    },
                },
            ],
        }
    },
    "testFiles": {
        "test/chunk.test.js": {
            "tests": [{"id": "0", "name": "empty"}, {"id": "1", "name": "chunk even split"}]
        }
    },
}  # noqa: E501
JS_CFG = {"mutation": {"enabled": True, "engine": "stryker", "js_cmd": "stryker", "time_cap_s": 30}}
JS_IMPL = {"ac_tests": [
    {"ac": "AC1", "test_ids": ["test/chunk.test.js > empty"]},
    {"ac": "AC2", "test_ids": ["test/chunk.test.js > chunk > even split"]},
]}  # fmt: skip
JS_CHANGED = {"src/chunk.js": {2, 3, 4, 5}, "test/chunk.test.js": {1, 2}}


def fake_stryker(report=STRYKER_REPORT, code=0, write=True):
    seen = {}

    def run(command, cwd, timeout):
        seen["command"], seen["config"] = command, (Path(cwd) / "stryker.config.json").read_text()
        if write:
            out = Path(cwd) / "reports" / "mutation"
            out.mkdir(parents=True)
            (out / "mutation.json").write_text(__import__("json").dumps(report))
        return code, "done"

    return run, seen


def js_run(tmp_path, fake, cfg=JS_CFG, changed=JS_CHANGED):
    return mutation.run_stryker(cfg, tmp_path, changed, JS_IMPL, fake, ["test/*"], is_test_file)


def test_line_ranges_and_test_name_normalising():
    assert mutation.line_ranges({2, 3, 4, 9}) == [(2, 4), (9, 9)]
    assert mutation.line_ranges(set()) == []
    assert mutation.norm_test("chunk > even split") == mutation.norm_test("chunk even split")


def test_stryker_is_limited_to_the_changed_line_ranges_of_source_files(tmp_path):
    fake, seen = fake_stryker()
    js_run(tmp_path, fake)
    cfg = __import__("json").loads(seen["config"])
    assert cfg["mutate"] == ["src/chunk.js:2-5"] and cfg["testRunner"] == "vitest"
    assert cfg["coverageAnalysis"] == "perTest" and seen["command"] == "stryker run"


def test_stryker_report_counts_changed_lines_and_attributes_survivors(tmp_path):
    fake, _ = fake_stryker()
    rep = js_run(tmp_path, fake)
    assert rep["engine"] == "stryker" and rep["blocking"] is False and rep["incomplete"] is False
    assert (rep["killed"], rep["survived"], rep["timeout"], rep["no_tests"]) == (1, 2, 1, 1)
    assert all(s["line"] in {2, 4} for s in rep["survivors"])  # the line-1 mutant is out of scope
    first = next(s for s in rep["survivors"] if "EqualityOperator" in s["mutant"])
    assert first["acs"] == ["AC1", "AC2"] and first["original"].startswith("if (size < 1)")
    assert rep["survivors_by_ac"]["AC2"] == [s["mutant"] for s in rep["survivors"]]
    assert rep["uncovered_survivors"] == []


def test_stryker_without_a_report_is_an_error_or_an_incomplete_run(tmp_path):
    fake, _ = fake_stryker(write=False)
    assert "no report" in js_run(tmp_path, fake)["error"]
    fake, _ = fake_stryker(write=False, code=124)
    rep = js_run(tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path, fake)
    assert rep["incomplete"] is True and rep["blocking"] is False


def test_stryker_needs_js_source_changes_and_a_command(tmp_path):
    fake, _ = fake_stryker()
    assert js_run(tmp_path, fake, changed={"test/a.test.js": {1}})["ran"] is False
    with pytest.raises(HarnessError, match="js_cmd"):
        js_run(tmp_path, fake, cfg={"mutation": {"engine": "stryker"}})
    out = gate_field(
        {"mutation": {"enabled": True, "engine": "nope"}}, tmp_path, {}, {}, [], is_test_file
    )
    assert "unknown mutation engine" in out["error"]


needs_stryker = pytest.mark.skipif(
    not Path("/srv/lab/agent-harness/deps/js/node_modules/.bin/stryker").exists()
    or not Path("/opt/hermes").exists(),
    reason="Stryker is exercised inside the container (node 26), not on the host",
)

CHUNK = "export function chunk(items, size) {\n  const out = [];\n  for (let i = 0; i < items.length; i += size) out.push(items.slice(i, i + size));\n  return out;\n}\n"
WEAK_JS = 'import { expect, test } from "vitest";\nimport { chunk } from "../src/chunk.js";\ntest("empty", () => { expect(chunk([], 2)).toEqual([]); });\n'
STRONG_JS = (
    WEAK_JS + 'test("split", () => { expect(chunk([1, 2, 3], 2)).toEqual([[1, 2], [3]]); });\n'
)


DESCRIBED_JS = 'import { describe, expect, test } from "vitest";\nimport { chunk } from "../src/chunk.js";\ndescribe("chunk", () => { test("empty", () => { expect(chunk([], 2)).toEqual([]); }); });\n'


def js_gates_cfg():
    import tomllib

    kit = Path(__file__).parent.parent
    cfg = tomllib.loads((kit / "harness.toml").read_text())
    overlay = tomllib.loads((kit / "eval" / "fixture-js" / "harness.js.toml").read_text())
    for sec, vals in overlay.items():
        cfg.setdefault(sec, {}).update(vals)
    cfg["gates"] = {"cmd_timeout_s": 120, "require_trusted_main": False}
    cfg["mutation"] = {**cfg["mutation"], "enabled": True, "time_cap_s": 240}
    return cfg


@needs_stryker
def test_real_stryker_a_weak_js_test_lets_mutants_survive_and_a_strong_one_kills_more(tmp_path):
    r = tmp_path / "jsrepo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    pkg = (
        Path(__file__).parent.parent / "eval" / "fixture-js" / "repo" / "package.json"
    ).read_text()
    base = commit(
        r, {"package.json": pkg, ".gitignore": "node_modules/\nreports/\n.stryker-tmp/\n"}, "base"
    )
    commit(r, {"src/chunk.js": CHUNK, "test/chunk.test.js": WEAK_JS}, "weak")
    weak = git(r, "rev-parse", "HEAD")
    impl = {
        "ac_tests": [{"ac": "AC1", "test_ids": ["test/chunk.test.js > empty"]}],
        "extra_tests": [],
    }
    rep = _run_gates(js_gates_cfg(), r, base, weak, impl, ["AC1"])
    m = rep["mutation"]
    assert m["ran"] and m["engine"] == "stryker" and m["survived"] + m["no_tests"] >= 1, m
    assert rep["passed"] is True and m["blocking"] is False
    git(r, "checkout", "-q", "-b", "strong", base)
    strong = commit(r, {"src/chunk.js": CHUNK, "test/chunk.test.js": STRONG_JS}, "strong")
    impl2 = {
        "ac_tests": [
            {"ac": "AC1", "test_ids": ["test/chunk.test.js > empty", "test/chunk.test.js > split"]}
        ],
        "extra_tests": [],
    }
    m2 = _run_gates(js_gates_cfg(), r, base, strong, impl2, ["AC1"])["mutation"]
    assert m2["survived"] + m2["no_tests"] < m["survived"] + m["no_tests"], (m, m2)


def test_stryker_mutants_it_never_ran_are_unknown_not_survivors(tmp_path):
    report = __import__("copy").deepcopy(STRYKER_REPORT)
    for mu in report["files"]["src/chunk.js"]["mutants"]:
        if mu["status"] == "Survived":
            mu["testsCompleted"] = 0  # covered, yet no test was run for it
    fake, _ = fake_stryker(report)
    rep = js_run(tmp_path, fake)
    assert rep["survived"] == 0 and rep["unrun"] == 2 and rep["survivors"] == []
    assert "describe()" in rep["warning"] and "10.1.1" in rep["warning"]
    assert rep["blocking"] is False
    fake, _ = fake_stryker()
    assert (
        js_run(tmp_path / "again" if (tmp_path / "again").mkdir() is None else tmp_path, fake)[
            "warning"
        ]
        is None
    )  # noqa: E501


@needs_stryker
def test_real_stryker_runs_tests_that_sit_inside_describe(tmp_path):
    """Regression for Stryker 9.6.1 (0 tests per mutant for describe()): 10.1.1 runs them."""
    r = tmp_path / "jsrepo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    pkg = (
        Path(__file__).parent.parent / "eval" / "fixture-js" / "repo" / "package.json"
    ).read_text()
    base = commit(
        r, {"package.json": pkg, ".gitignore": "node_modules/\nreports/\n.stryker-tmp/\n"}, "base"
    )
    head = commit(r, {"src/chunk.js": CHUNK, "test/chunk.test.js": DESCRIBED_JS}, "described")
    impl = {
        "ac_tests": [{"ac": "AC1", "test_ids": ["test/chunk.test.js > chunk > empty"]}],
        "extra_tests": [],
    }
    m = _run_gates(js_gates_cfg(), r, base, head, impl, ["AC1"])["mutation"]
    assert m["unrun"] == 0 and m["warning"] is None and m["killed"] >= 1, m


def test_a_run_where_mutmut_checked_nothing_is_an_error_not_a_zero(pkg):
    results = (
        "    pkg.calc.x_clamp__mutmut_1: not checked\n    pkg.calc.x_clamp__mutmut_2: not checked\n"
    )
    fake = FakeMutmut(results=results)
    rep = run(pkg, fake)
    assert "checked no mutant" in rep["error"] and rep["blocking"] is False
    assert "survived" not in rep and "killed" not in rep


def test_mutmut_gets_the_projects_top_level_files_so_tests_that_read_them_pass(pkg):
    (pkg / "README.md").write_text("# x\n")
    (pkg / "pyproject.toml").write_text("[project]\n")
    (pkg / "tests").mkdir()
    run(pkg, fake_for(pkg))
    cfg = (pkg / "setup.cfg").read_text()
    also = cfg.split("also_copy =")[1]
    assert "README.md" in also and "pyproject.toml" in also and "tests" in also
    assert "pkg" not in also.split()  # the source folder is mutated, not merely copied


def test_a_mutant_under_a_src_layout_is_found_among_the_changed_files(tmp_path):
    (tmp_path / "src" / "pkg" / "api").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "api" / "health.py").write_text("def ok():\n    return 1\n")
    changed = ("src/pkg/calc.py", "src/pkg/api/health.py")
    found = mutation.module_file("pkg.api.health.x_ok__mutmut_1", tmp_path, changed)
    assert found == Path("src/pkg/api/health.py")
    assert mutation.module_file("pkg.api.other.x_ok__mutmut_1", tmp_path, changed) is None


class StatsFailThenPass(FakeMutmut):
    """mutmut's first test run fails on one more test each time, `fails` times, then it works."""

    def __init__(
        self, fails, line="FAILED tests/test_src.py::test_reads_{n} - AssertionError", **kw
    ):
        super().__init__(**kw)
        self.fails, self.line, self.runs = fails, line, 0

    def __call__(self, command, cwd, timeout):
        if command.split()[1] == "run":
            self.runs += 1
            self.cfgs = [*getattr(self, "cfgs", []), (cwd / "setup.cfg").read_text()]
            if self.runs <= self.fails:
                self.calls.append(command)
                tail = "1 failed, 51 passed in 2.1s\nfailed to collect stats. runner returned 1"
                return 1, self.line.format(n=self.runs) + "\n" + tail
        if "results" in command and self.runs <= self.fails:
            return 0, "    pkg.calc.x_clamp__mutmut_1: not checked\n"
        return super().__call__(command, cwd, timeout)


def test_a_test_that_fails_on_mutmuts_rewritten_source_is_left_out_and_the_run_repeated(pkg):
    base = fake_for(pkg)
    fake = StatsFailThenPass(1, shows=base.shows, tests=base.tests)
    rep = run(pkg, fake)
    assert rep["source_text_tests_left_out"] == ["tests/test_src.py::test_reads_1"]
    assert "--deselect=" not in fake.cfgs[0]
    selection = fake.cfgs[1].split("pytest_add_cli_args_test_selection =")[1].split("also_copy")[0]
    assert selection.split() == ["tests/", "--deselect=tests/test_src.py::test_reads_1"]
    assert rep["killed"] == 1 and rep["survived"] == 2 and "error" not in rep
    assert rep["summary"] == (
        "killed 1, survived 2, timeout 1, no tests 1; 1 test(s) that read source text left out"
    )


def test_a_plain_run_has_a_summary_and_names_no_left_out_test(pkg):
    rep = run(pkg, fake_for(pkg))
    assert rep["summary"] == "killed 1, survived 2, timeout 1, no tests 1"
    assert "source_text_tests_left_out" not in rep


def test_leaving_tests_out_stops_at_the_limit_and_reports_the_error(pkg):
    fake = StatsFailThenPass(99)
    rep = run(pkg, fake)
    assert "checked no mutant" in rep["error"] and "killed" not in rep
    assert fake.runs == mutation.MAX_ASIDE + 1


def test_a_failed_first_run_that_names_no_new_test_is_not_repeated(pkg):
    fake = StatsFailThenPass(99, line="FAILED tests/test_src.py::test_same - AssertionError")
    rep = run(pkg, fake)
    assert "checked no mutant" in rep["error"] and fake.runs == 2


class Recording(FakeMutmut):
    def __call__(self, command, cwd, timeout):
        self.runs = [*getattr(self, "runs", []), command]
        if " run --max-children " in command:
            command = command.split(" --max-children ")[0]
        return super().__call__(command, cwd, timeout)


def test_mutmut_runs_with_the_configured_number_of_workers(pkg):
    base = fake_for(pkg)
    fake = Recording(shows=base.shows, tests=base.tests)
    cfg = {**CFG, "mutation": {**CFG["mutation"], "max_children": 2}}
    rep = run(pkg, fake, cfg=cfg)
    assert [c for c in fake.runs if " run" in c] == [
        f"{CFG['mutation']['cmd']} run --max-children 2{ONLY}"
    ]
    assert rep["killed"] == 1


def test_mutmut_runs_with_its_own_number_of_workers_when_none_is_configured(pkg):
    base = fake_for(pkg)
    fake = Recording(shows=base.shows, tests=base.tests)
    run(pkg, fake)
    assert [c for c in fake.runs if " run" in c] == [f"{CFG['mutation']['cmd']} run{ONLY}"]


@pytest.mark.parametrize("value", [0, -1, "2", 1.5, True])
def test_a_worker_count_that_is_not_a_whole_number_above_zero_is_refused(pkg, value):
    cfg = {**CFG, "mutation": {**CFG["mutation"], "max_children": value}}
    with pytest.raises(HarnessError, match="max_children"):
        run(pkg, fake_for(pkg), cfg=cfg)


# ---- an errored run is retried once, with half the workers, then fails the gate ----


class Flaky(FakeMutmut):
    """mutmut that gives no results on the first `results` call and RESULTS after (when `heals`)."""

    def __init__(self, heals, **kw):
        super().__init__(**kw)
        self.heals, self.runs = heals, 0

    def __call__(self, command, cwd, timeout):
        if " run" in command:
            self.runs += 1
            self.calls.append(command)
            return 1, f"crash number {self.runs}"
        if "results" in command and not (self.heals and self.runs > 1):
            return 0, ""
        return super().__call__(command, cwd, timeout)


def flaky(heals, max_children=4):
    f = Flaky(heals)
    f.shows, f.tests = fake_for(None).shows, fake_for(None).tests
    cfg = {"mutation": {**CFG["mutation"], "max_children": max_children}}
    return f, cfg


def test_an_errored_mutmut_run_is_retried_with_half_the_workers_and_its_result_used(pkg):
    fake, cfg = flaky(heals=True)
    rep = gate_field(cfg, pkg, CHANGED, IMPL, ["tests/*"], is_test_file, run=fake)
    runs = [c for c in fake.calls if " run" in c]
    assert runs == [f"mutmut run --max-children 4{ONLY}", f"mutmut run --max-children 2{ONLY}"]
    assert rep.get("error") is None and rep["killed"] == 1 and rep["blocking"] is False
    assert "failed" not in rep and mutation.ERRORED not in rep
    assert rep["retried"]["workers"] == 2 and "crash number 1" in rep["retried"]["first_error"]
    assert "retried once with 2 worker(s)" in rep["summary"]


def test_a_mutmut_run_that_errors_twice_fails_with_both_errors(pkg):
    fake, cfg = flaky(heals=False, max_children=1)
    rep = gate_field(cfg, pkg, CHANGED, IMPL, ["tests/*"], is_test_file, run=fake)
    assert [c for c in fake.calls if " run" in c] == [
        f"mutmut run --max-children 1{ONLY}"
    ] * 2  # min 1
    assert rep["failed"] is True and rep["blocking"] is True and mutation.ERRORED not in rep
    assert "errored twice" in rep["error"]
    assert "crash number 1" in rep["error"] and "crash number 2" in rep["error"]


def test_without_max_children_the_retry_takes_half_the_cores(pkg, monkeypatch):
    monkeypatch.setattr(mutation.os, "cpu_count", lambda: 8)
    fake = Flaky(heals=False)
    rep = gate_field(CFG, pkg, CHANGED, IMPL, ["tests/*"], is_test_file, run=fake)
    assert fake.calls[0] == f"mutmut run{ONLY}" and rep["retried"]["workers"] == 4


def test_a_mutmut_time_cap_with_results_is_not_retried(pkg):
    fake = fake_for(pkg)
    fake.run_code = 124
    rep = gate_field(CFG, pkg, CHANGED, IMPL, ["tests/*"], is_test_file, run=fake)
    assert [c for c in fake.calls if " run" in c] == [f"mutmut run{ONLY}"]
    assert rep["incomplete"] is True and "retried" not in rep and "failed" not in rep


def test_a_config_error_is_not_retried_and_does_not_fail(pkg):
    calls = []
    boom = lambda *a: calls.append(a) or (_ for _ in ()).throw(OSError("no mutmut"))  # noqa: E731
    out = gate_field(CFG, pkg, CHANGED, IMPL, ["tests/*"], is_test_file, run=boom)
    assert len(calls) == 1 and out["ran"] is False and "failed" not in out


def js_sequence(*writes):
    """Stryker that writes a report or not, run by run; records each run's concurrency."""
    seen = []

    def run(command, cwd, timeout):
        seen.append(__import__("json").loads((Path(cwd) / "stryker.config.json").read_text()))
        write, code = writes[len(seen) - 1]
        if write:
            out = Path(cwd) / "reports" / "mutation"
            out.mkdir(parents=True, exist_ok=True)
            (out / "mutation.json").write_text(__import__("json").dumps(STRYKER_REPORT))
        return code, f"stryker output {len(seen)}"

    return run, seen


def js_field(tmp_path, fake):
    return gate_field(
        {"mutation": {**JS_CFG["mutation"]}}, tmp_path, JS_CHANGED, JS_IMPL, ["test/*"],
        is_test_file, run=fake,
    )  # fmt: skip


def test_an_errored_stryker_run_is_retried_with_half_the_concurrency(tmp_path):
    fake, seen = js_sequence((False, 1), (True, 0))
    rep = js_field(tmp_path, fake)
    assert [c["concurrency"] for c in seen] == [6, 3]
    assert rep.get("error") is None and rep["killed"] == 1 and "failed" not in rep
    assert rep["retried"] == {
        "workers": 3,
        "first_error": "stryker wrote no report (exit 1): stryker output 1",
    }
    assert "retried once with 3 worker(s)" in rep["summary"]
    assert "stryker output 1" in rep[mutation.OUTPUT] and "stryker output 2" in rep[mutation.OUTPUT]


def test_a_stryker_run_that_errors_twice_fails_with_both_tails(tmp_path):
    fake, seen = js_sequence((False, 1), (False, 2))
    rep = js_field(tmp_path, fake)
    assert len(seen) == 2 and rep["failed"] is True and rep["blocking"] is True
    assert rep["error"].startswith("stryker errored twice")
    assert "(exit 1): stryker output 1" in rep["error"]
    assert "(exit 2): stryker output 2" in rep["error"]


def test_a_stryker_time_cap_keeps_its_report_only_incomplete_result(tmp_path):
    fake, seen = js_sequence((False, 124))
    rep = js_field(tmp_path, fake)
    assert len(seen) == 1 and rep["incomplete"] is True and rep["blocking"] is False
    assert "cap" in rep["error"] and "failed" not in rep and "retried" not in rep


def test_a_mutation_run_that_errored_twice_fails_the_gates(calc_repo, monkeypatch):
    r, base = calc_repo
    head = commit(r, {"pkg/calc.py": CALC, "tests/test_calc.py": STRONG}, "head")
    calls = []

    def errors(*a, **k):
        calls.append(k.get("workers"))
        return {"ran": True, mutation.ERRORED: True, "error": f"mutmut crashed {len(calls)}"}

    monkeypatch.setattr(mutation, "run_python", errors)
    impl = {
        "ac_tests": [{"ac": "AC1", "test_ids": ["tests/test_calc.py::test_inside"]}],
        "extra_tests": [],
    }
    rep = _run_gates(gates_cfg(), r, base, head, impl, ["AC1"])
    assert len(calls) == 2 and calls[0] is None and calls[1] >= 1
    assert rep["mutation"]["failed"] is True and rep["passed"] is False
    assert "mutmut crashed 1" in rep["mutation"]["error"]
    assert "mutmut crashed 2" in rep["mutation"]["error"]


# ---- only the changed functions are run ----


def test_changed_functions_names_functions_and_methods_that_hold_a_changed_line():
    source = "def a():\n    return 1\n\n\nclass K:\n    def run(self):\n        return 2\n\n\nasync def b():\n    return 3\n\n\nX = 1\n"
    assert mutation.changed_functions(source, {2, 7}) == ["x_a", "xǁKǁrun"]
    assert mutation.changed_functions(source, {11, 14}) == ["x_b"]
    assert mutation.changed_functions("def (:\n", {1}) == []


def test_mutmut_is_told_to_run_only_the_functions_the_diff_touches(pkg):
    fake = fake_for(pkg)
    run(pkg, fake)
    assert fake.calls[0] == f"mutmut run{ONLY}"
    assert not [c for c in fake.calls if "x_old" in c]  # never shown: its function is unchanged


def test_changed_lines_outside_every_function_have_nothing_to_mutate(pkg):
    (pkg / "pkg" / "calc.py").write_text("LIMIT = 3\n\n\ndef old(a):\n    return a + 1\n")
    fake = fake_for(pkg)
    rep = run(pkg, fake, changed={"pkg/calc.py": {1}})
    assert rep == {"ran": False, "skipped": "no changed line is inside a function"}
    assert fake.calls == []


def test_a_changed_function_mutmut_makes_no_mutant_in_is_skipped_not_an_error(pkg):
    class Nothing(FakeMutmut):
        def __call__(self, command, cwd, timeout):
            if command.split()[1] == "run":
                return 1, "AssertionError: Filtered for specific mutants, but nothing matches"
            return super().__call__(command, cwd, timeout)

    rep = run(pkg, Nothing(results=""))
    assert rep == {"ran": False, "skipped": "mutmut made no mutant in the changed functions"}
