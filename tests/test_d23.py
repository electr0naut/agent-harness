"""D23: a static mutant that "survived" was not measured, and is counted apart."""

import copy
import json

from test_d20 import w  # noqa: F401  (the pipeline world fixture)
from test_mutation import STRYKER_REPORT, fake_stryker, js_run

from harness import evidence, pipeline, records


def report(**by_id):
    """The sample Stryker report with fields set per mutant id ('m2' -> mutant "2")."""
    out = copy.deepcopy(STRYKER_REPORT)
    for mu in out["files"]["src/chunk.js"]["mutants"]:
        mu.update(by_id.get(f"m{mu['id']}", {}))
    return out


def run(tmp_path, **by_id):
    return js_run(tmp_path, fake_stryker(report(**by_id))[0])


def test_a_static_survivor_is_counted_apart_and_not_listed(tmp_path):
    # FXL-10's shape: static, covered by one test, that one test completed, nothing killed it
    rep = run(tmp_path, m2={"static": True, "testsCompleted": 1})
    assert (rep["survived"], rep["static_not_measured"], rep["killed"]) == (1, 1, 1)
    assert [s["mutant"].rsplit("#", 1)[1] for s in rep["survivors"]] == ["3"]
    listed = json.dumps([rep["survivors"], rep["survivors_by_ac"], rep["uncovered_survivors"]])
    assert "EqualityOperator#2" not in listed
    assert rep["summary"].endswith("static (not measured) 1") and "survived 1," in rep["summary"]


def test_static_kills_and_timeouts_stay_as_they_are(tmp_path):
    rep = run(tmp_path, m1={"static": True}, m5={"static": True})
    assert (rep["killed"], rep["timeout"], rep["static_not_measured"]) == (1, 1, 0)
    assert rep["survived"] == 2


def test_a_survivor_that_is_not_static_stays_a_survivor(tmp_path):
    rep = run(tmp_path, m2={"static": False, "testsCompleted": 2})
    assert (rep["survived"], rep["static_not_measured"]) == (2, 0)  # m3 has no "static" at all
    assert len(rep["survivors"]) == 2


def test_a_static_mutant_with_no_test_run_still_counts_as_unrun(tmp_path):
    rep = run(tmp_path, m2={"static": True, "testsCompleted": 0})
    assert (rep["unrun"], rep["static_not_measured"]) == (1, 0) and rep["warning"]


def test_the_evidence_line_shows_the_count_in_words(w):  # noqa: F811
    w.load("FXL-9")
    w.land("FXL-9")
    pipeline.finish_pass(w.ctx())
    before, _ = evidence.ticket_report(w.ctx(), w.entry("FXL-9"))
    assert "static (not measured)" not in before  # an older record has no such count
    gates = records.load("FXL-9", "gates", w.entry("FXL-9")["loaded_at"], w.root)
    data = gates[-1]["data"] if gates else {}
    data["mutation"] = {"engine": "stryker", "survived": 0, "unrun": 0, "static_not_measured": 5}
    records.save("FXL-9", "gates", data, w.root)
    md, _ = evidence.ticket_report(w.ctx(), w.entry("FXL-9"))
    line = next(x for x in md.splitlines() if x.startswith("- Mutation ("))
    assert "survived 0," in line and "unrun 0, static (not measured) 5; incomplete" in line
