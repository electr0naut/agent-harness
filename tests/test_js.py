"""D0: runner-neutral gates, proofs and scoring, exercised with a JavaScript-style runner.

The JUnit files in tests/data/vitest were written by a real Vitest 5.1.2 run in the container.
The gates tests use a small fake runner with Vitest's id format (`file > suite > test`) so they run
anywhere; the real Vitest runs are in the D0 report.
"""

import sys
import textwrap
from pathlib import Path

import pytest
from test_gates import commit, git, impl

from harness import HarnessError
from harness.gates import (
    collect_ids,
    id_substitutions,
    js_regex_escape,
    resolve_id,
    split_id,
)
from harness.gates import run_gates as _run_gates
from harness.reviewer import proof_outcome
from harness.score import parse_junit, score_settings

PY = sys.executable
DATA = Path(__file__).parent / "data" / "vitest"
FAKE = textwrap.dedent(
    """
    import re, sys
    from pathlib import Path

    def tests():
        for f in sorted(Path("test").glob("*.test.js")):
            for m in re.finditer(r'^test\\("(.*)", (pass|fail)\\)', f.read_text(), re.M):
                yield f"test/{f.name}", m.group(1), m.group(2)

    cmd = sys.argv[1]
    all_tests = list(tests())
    if cmd == "list":
        for f, n, _ in all_tests:
            print(f"{f} > {n}")
        sys.exit(0 if all_tests else 7)  # 7: this fake runner's "no tests"
    if cmd == "broken":
        print("SyntaxError: collection failed")
        sys.exit(1)
    if cmd == "run":
        f, pattern = sys.argv[2], sys.argv[3]
        chosen = [t for t in all_tests if t[0] == f and re.search(pattern, t[1])]
        sys.exit(1 if not chosen or any(s == "fail" for *_, s in chosen) else 0)
    sys.exit(0 if all(s == "pass" for *_, s in all_tests) else 1)
    """
)


@pytest.fixture
def js_cfg(tmp_path: Path) -> dict:
    fake = tmp_path / "fakejs.py"
    fake.write_text(FAKE)
    return {
        "commands": {
            "lint": "",
            "typecheck": "",
            "test_full": f"{PY} {fake} all",
            "test_affected": "",
            "test_one": f"{PY} {fake} run {{file}} {{name_re}}",
            "collect": f"{PY} {fake} list",
            "collect_regex": r"^\S+ > .+",
            "id_sep": " > ",
            "test_globs": ["test/*"],
            "no_tests_exit_codes": [7],
        },
        "tests": {"max_per_ac": 3},
        "gates": {"cmd_timeout_s": 60},
    }


@pytest.fixture
def js_repo(tmp_path: Path) -> tuple[Path, str]:
    r = tmp_path / "jsrepo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    base = commit(r, {"test/old.test.js": 'test("old", pass)\n', "src/a.js": "a\n"}, "base")
    return r, base


def gates(cfg, repo, base, head, implement):
    names = [e["ac"] for e in implement["ac_tests"]] or ["AC1"]
    return _run_gates(cfg, repo, base, head, implement, names)


# ---- ids and substitutions ----


def test_split_id_and_substitutions_follow_the_separator():
    assert split_id("test/a.test.js > g > adds", " > ") == ("test/a.test.js", "g > adds")
    assert split_id("tests/test_a.py::test_x") == ("tests/test_a.py", "test_x")
    subs = id_substitutions({"id_sep": " > "}, "test/a.test.js > g > adds (1.5)")
    assert subs["file"] == "test/a.test.js" and subs["name"] == "g > adds (1.5)"
    assert subs["name_re"] == r"^g > adds \(1\.5\)$"
    assert id_substitutions({}, "tests/t.py::test_x")["file"] == "tests/t.py"  # pytest default


def test_js_regex_escape_only_escapes_regex_specials():
    assert js_regex_escape("a.b*c?d[e]") == r"a\.b\*c\?d\[e\]"
    assert js_regex_escape("plain words > here") == "plain words > here"


def test_resolve_id_with_the_js_separator():
    ids = ["test/a.test.js > g > adds", "test/b.test.js > g > subs"]
    assert resolve_id("test/a.test.js > g > adds", ids, " > ") == ids[0]
    assert resolve_id("subs", ids, " > ") == ids[1]  # a bare name resolves when unique
    assert resolve_id("g > adds", ids, " > ") is None  # strict: not a bare name, not a full id
    assert (
        resolve_id("a.test.js > g > adds", ids, " > ") == ids[0]
    )  # file with its directory missing


# ---- collection ----


def test_collection_failure_is_an_error_and_no_tests_is_not(tmp_path: Path, js_cfg):
    (tmp_path / "test").mkdir()
    fake = js_cfg["commands"]["collect"].split()[1]
    ok = collect_ids(f"{PY} {fake} list", r"^\S+ > .+", tmp_path, 30, "x", (7,))
    assert ok == []  # exit 7 is this runner's "no tests": an empty result
    with pytest.raises(HarnessError, match="collecting tests failed"):
        collect_ids(f"{PY} {fake} list", r"^\S+ > .+", tmp_path, 30, "x", ())  # not declared: error
    with pytest.raises(HarnessError, match="collecting tests failed"):
        collect_ids(f"{PY} {fake} broken", r"^\S+ > .+", tmp_path, 30, "x", (7,))


def test_pytest_exit_5_is_still_no_tests_by_default(tmp_path: Path):
    script = tmp_path / "s.py"
    script.write_text("import sys; sys.exit(5)\n")
    assert collect_ids(f"{PY} {script}", r"^\S+::\S+", tmp_path, 30, "x") == []


# ---- FAIL_TO_PASS / PASS_TO_PASS with JS ids ----


def test_js_ids_flow_through_the_gates(js_repo, js_cfg):
    r, base = js_repo
    head = commit(
        r,
        {"test/new.test.js": 'test("adds", fail)\ntest("subs", pass)\n', "src/a.js": "b\n"},
        "head",
    )
    sha_new = "test/new.test.js > adds"
    rep = gates(js_cfg, r, base, head, impl(("AC1", [sha_new, "test/new.test.js > subs"])))
    assert rep["new_ids"] == [sha_new, "test/new.test.js > subs"]
    assert rep["fails_on_head"] == [sha_new]  # the failing new test fails on head
    assert rep["valid_tests"] == []  # "subs" passes on base too (copied test files, no code needed)
    assert rep["passed"] is False and rep["missing_acs"] == ["AC1"]


def test_js_fail_to_pass_needs_a_test_that_fails_before_the_change(js_repo, js_cfg):
    r, base = js_repo
    # the gates copy head's test files onto base, so a test that passes there needs no new code
    head = commit(
        r,
        {"test/new.test.js": 'test("adds", pass)\n', "src/a.js": "b\n"},
        "head",
    )
    rep = gates(js_cfg, r, base, head, impl(("AC1", ["test/new.test.js > adds"])))
    assert rep["passes_on_base"] == [
        "test/new.test.js > adds"
    ]  # passes without the change: invalid
    assert rep["valid_tests"] == [] and rep["missing_acs"] == ["AC1"]


def test_js_bare_names_resolve_and_are_reported(js_repo, js_cfg):
    r, base = js_repo
    head = commit(r, {"test/new.test.js": 'test("adds", pass)\n'}, "head")
    rep = gates(js_cfg, r, base, head, impl(("AC1", ["adds"])))
    assert rep["resolved_ids"] == {"adds": "test/new.test.js > adds"}


# ---- proofs ----


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("assert", True),  # expect(...).toEqual failed
        ("nodeassert", True),  # node:assert's AssertionError [ERR_ASSERTION]
        ("passes", False),
        ("syntax", None),  # the file does not parse
        ("timeout", None),
        ("importerr", None),  # the imported module does not exist
    ],
)
def test_vitest_proof_outcomes(name, expected):
    proven, why = proof_outcome(DATA / f"{name}.xml", "", ("AssertionError",))
    assert proven is expected, why


def test_vitest_failures_count_only_when_the_config_names_the_types():
    # `review.proof_failure_types` is empty by default, so Python projects behave as before.
    assert proof_outcome(DATA / "nodeassert.xml", "")[0] is None
    assert proof_outcome(DATA / "nodeassert.xml", "", ("AssertionError",))[0] is True
    assert proof_outcome(DATA / "timeout.xml", "", ("AssertionError",))[0] is None
    # an error type the finding itself names still counts, as for Python
    assert proof_outcome(DATA / "importerr.xml", "an Error is thrown")[0] is not True


def test_filtered_runs_with_skipped_cases_still_count_one_test(tmp_path: Path):
    xml = tmp_path / "r.xml"
    xml.write_text(
        '<testsuites><testsuite><testcase classname="t.js" name="g &gt; a"><skipped/></testcase>'
        '<testcase classname="t.js" name="g &gt; b"><failure type="AssertionError" message="x">'
        "AssertionError: x</failure></testcase></testsuite></testsuites>"
    )
    assert proof_outcome(xml, "", ("AssertionError",))[0] is True
    xml.write_text(
        '<testsuites><testsuite><testcase classname="t.js" name="a"/>'
        '<testcase classname="t.js" name="b"/></testsuite></testsuites>'
    )
    assert proof_outcome(xml, "", ("AssertionError",))[0] is None  # two real cases: not one test


# ---- scoring ----


def test_score_reads_vitest_junit():
    rows = parse_junit(DATA / "assert.xml", "file", " > ")
    assert rows == [("test/assert.test.js > chunk > keeps the short last chunk", "fail")]
    assert parse_junit(DATA / "passes.xml", "file", " > ")[0][1] == "pass"
    # a file the runner could not load is reported as a case named after the file: an error
    assert parse_junit(DATA / "syntax.xml", "file", " > ") == [
        ("test/syntax.test.js > <collection>", "error")
    ]


def test_score_worker_that_died_is_an_error_not_a_pass():
    # Vitest's report of a file whose worker was killed: three cases with no failure, and the death
    # reported apart. The first of the three fails when it runs; none of them may count as a pass.
    rows = dict(parse_junit(DATA / "crash.xml", "file", " > "))
    assert [rows[f"test/zzcrash.test.js > {n}"] for n in ("one", "two", "three")] == ["error"] * 3


def test_score_unhandled_error_naming_no_file_doubts_every_pass(tmp_path):
    xml = tmp_path / "r.xml"
    text = (
        (DATA / "crash.xml")
        .read_text()
        .replace("while running test file /w/test/zzcrash.test.js", "")
    )
    xml.write_text(text.replace('name="one" time="0">', 'name="one" time="0"><failure/>'))
    rows = dict(parse_junit(xml, "file", " > "))
    assert rows["test/zzcrash.test.js > one"] == "fail"  # a real result stays what it is
    assert rows["test/zzcrash.test.js > two"] == "error"


def test_score_defaults_are_pytest_and_js_overrides_them():
    d = score_settings({})
    assert d["style"] == "pytest" and d["hidden_glob"] == "test_*.py" and d["sep"] == "::"
    j = score_settings(
        {
            "commands": {"id_sep": " > "},
            "score": {"junit_style": "file", "hidden_glob": "*.test.js"},
        }
    )
    assert j["style"] == "file" and j["sep"] == " > " and j["hidden_glob"] == "*.test.js"


def test_js_fixture_variant_edit_applies_to_the_reference():
    import tomllib

    kit = Path(__file__).parent.parent / "eval" / "fixture-js"
    v = tomllib.loads((kit / "variants.toml").read_text())["variant"][0]
    ref = (kit / "reference" / v["file"]).read_text()
    for e in v["edit"]:
        assert ref.count(e["find"]) == 1, "the seeded bug must replace exactly one place"
        ref = ref.replace(e["find"], e["replace"])
    assert "i + size <= items.length" in ref
