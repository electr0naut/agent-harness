"""D24: the gate also holds when a ticket's own hidden tests do not pass in full."""

import tomllib
from pathlib import Path

import pytest
from test_d20 import CFG, REPO, release, w  # noqa: F401  (the pipeline world fixture)

from harness import HarnessError, acceptance, isolated, pipeline, publish, statefile

TOP = Path(__file__).parent.parent
MINE, OTHER = "acc-filters.test.js", "acc-other.test.js"


def two_tests(name):
    return f"test('one', () => {{}});\ntest('two', () => {{}});\n// {name}\n"


class Suite:
    """The real `run_acceptance` and `acceptance.run`; only the container scorer and the check of
    the recorded copies are replaced. `rows` is what the scorer reports."""

    def __init__(self, world, monkeypatch, table, files=(MINE, OTHER)):
        self.w, self.scored = world, 0
        self.hidden = world.root.parent / "acceptance" / REPO
        self.hidden.mkdir(parents=True)
        for name in files:
            (self.hidden / name).write_text(two_tests(name))
        self.rows = [(f"test/{f} > {t}", "pass") for f in (MINE, OTHER) for t in ("one", "two")]
        self.cfg = CFG | {
            "commands": {"id_sep": " > "},
            "score": {"hidden_glob": "*.test.js", "count_regex": r"^\s*test\("},
            "copies": {REPO: {
                "design": "d.md", "design_to": "specs/d.md", "hidden": "acc",
                "hidden_to": f"acceptance/{REPO}", "hidden_glob": "*.test.js",
                "history": "acceptance-history/h.json",
            }},
            "expected_hidden": {REPO: table},
        }  # fmt: skip
        monkeypatch.setattr(acceptance, "verify_hidden", lambda *a, **k: None)
        monkeypatch.setattr(isolated, "score", self.score)

    def score(self, cfg, repo, hidden, root=None):
        self.scored += 1
        return "a" * 40, list(self.rows), {p.name for p in hidden.glob("*.test.js")}

    def result(self, test, status):
        self.rows = [(t, status if t.endswith(test) else s) for t, s in self.rows]

    def ctx(self):
        ctx = self.w.ctx(accept=None)
        ctx.cfg = self.cfg
        return ctx


def landed(w):  # noqa: F811
    w.load("FXL-17", "FXL-14")
    w.land("FXL-17")


def finish(suite):
    ctx = suite.ctx()
    pipeline.finish_pass(ctx)
    return ctx


def test_a_ticket_whose_expected_file_passes_opens_its_gate(w, monkeypatch):  # noqa: F811
    suite = Suite(w, monkeypatch, {"FXL-17": [MINE]})
    landed(w)
    finish(suite)
    assert w.board.status("accept FXL-17") == "done"
    assert w.board.status("FXL-14 · triage") == "ready" and not w.entry("FXL-17")["held"]
    (item,) = publish.read_outbox(w.root)
    md = item["files"]["docs/runs/FXL-17.md"]
    assert "expected to pass in full once FXL-17 has landed" in md
    assert (
        f"- `{MINE}`: 2 of 2 pass, met" in md and "completed on the trusted main" in item["comment"]
    )


def test_a_failing_expected_test_holds_until_a_release(w, monkeypatch):  # noqa: F811
    suite = Suite(w, monkeypatch, {"FXL-17": [MINE]})
    suite.result(f"{MINE} > two", "fail")  # never passed before, so it is not a regression
    landed(w)
    ctx = finish(suite)
    why = f"expected hidden tests not passing: {MINE} 1 of 2"
    assert w.entry("FXL-17")["held"] and w.entry("FXL-17")["result"]["regressions"] == []
    assert w.board.status("accept FXL-17") == "ready"  # the gate is the hold
    assert w.board.status("FXL-14 · triage") == "todo"
    assert f"hold: {why} after FXL-17" in ctx.events
    (item,) = publish.read_outbox(w.root)
    assert why in item["comment"] and "HOLDS" in item["comment"]
    assert "REGRESSED" not in item["comment"]
    md = item["files"]["docs/runs/FXL-17.md"]
    assert f"- `{MINE}`: 1 of 2 pass, **NOT MET**" in md and f"{MINE} > two` (fail)" in md
    assert f"**The queue holds** ({why})" in md
    state = statefile.build(suite.ctx(), pipeline.board(w.board), {}, [])
    assert f"accept FXL-17 ({why} after FXL-17)" in state["holds"]
    finish(suite)  # later passes neither open the gate nor run the suite again
    assert w.board.status("FXL-14 · triage") == "todo" and suite.scored == 1
    assert why in release(w, "FXL-17")
    assert w.board.status("FXL-14 · triage") == "ready"


@pytest.mark.parametrize("how", ["skip", "error", "gone", "unloadable"])
def test_a_test_that_does_not_run_is_not_a_pass(w, monkeypatch, how):  # noqa: F811
    suite = Suite(w, monkeypatch, {"FXL-17": [MINE]})
    if how == "gone":
        suite.rows = [r for r in suite.rows if not r[0].endswith(f"{MINE} > two")]
    elif how == "unloadable":
        suite.rows = [(f"test/{MINE} > <collection>", "error")] + suite.rows[2:]
    else:
        suite.result(f"{MINE} > two", how)
    landed(w)
    finish(suite)
    assert w.entry("FXL-17")["held"] and w.board.status("accept FXL-17") == "ready"


def test_two_results_of_one_name_cannot_hide_a_failure(w, monkeypatch):  # noqa: F811
    suite = Suite(w, monkeypatch, {"FXL-17": [MINE]})
    suite.rows.insert(0, (f"test/{MINE} > two", "fail"))  # then a pass of the same name
    landed(w)
    finish(suite)
    assert w.entry("FXL-17")["held"]
    assert w.entry("FXL-17")["result"]["expected"][0]["total"] == 3


def test_a_missing_expected_file_keeps_the_gate_shut_until_it_is_there(w, monkeypatch):  # noqa: F811
    suite = Suite(w, monkeypatch, {"FXL-17": [MINE]}, files=(OTHER,))
    landed(w)
    for _ in range(3):
        finish(suite)
    assert suite.scored == 0  # refused before anything runs
    assert w.board.status("accept FXL-17") == "ready" and not w.entry("FXL-17")["finished"]
    assert w.board.status("FXL-14 · triage") == "todo"
    assert any(MINE in line and "not in the host copy" in line for line in w.logs)
    assert any("failed to run 3 times" in a for a in w.alerts)
    (suite.hidden / MINE).write_text(two_tests(MINE))  # what a refresh_copies would do
    finish(suite)
    assert w.board.status("accept FXL-17") == "done"


def test_a_ticket_that_is_not_in_the_table_behaves_as_before(w, monkeypatch):  # noqa: F811
    suite = Suite(w, monkeypatch, {"FXL-14": ["acc-not-there.test.js"]})
    suite.result(f"{MINE} > two", "fail")
    landed(w)
    finish(suite)
    assert w.board.status("accept FXL-17") == "done" and not w.entry("FXL-17")["held"]
    assert w.entry("FXL-17")["result"]["expected"] == []
    (item,) = publish.read_outbox(w.root)
    assert "expected to pass in full" not in item["files"]["docs/runs/FXL-17.md"]


def test_a_regression_and_an_unmet_file_are_both_named():
    result = {
        "regressions": ["x"],
        "expected": [{"file": MINE, "passed": 6, "total": 8, "ok": False}],
    }
    assert acceptance.hold_reason(result) == (
        f"hidden regression; expected hidden tests not passing: {MINE} 6 of 8"
    )
    assert acceptance.hold_reason({"regressions": []}) == ""  # results saved before D24


@pytest.mark.parametrize("bad", ["acc-a.test.js", [], [3], None, ["../acc-filters.test.js"]])
def test_a_malformed_entry_is_an_error(tmp_path, bad):
    (tmp_path / MINE).write_text("x")
    cfg = {"score": {"hidden_glob": "*.test.js"}, "expected_hidden": {REPO: {"FXL-17": bad}}}
    with pytest.raises(HarnessError):
        acceptance.expected_files(cfg, REPO, "FXL-17", tmp_path)


def test_an_expecting_ticket_cannot_pass_without_a_hidden_suite(w, monkeypatch):  # noqa: F811
    suite = Suite(w, monkeypatch, {"FXL-17": [MINE]})
    del suite.cfg["copies"]
    landed(w)
    finish(suite)
    assert w.board.status("accept FXL-17") == "ready" and not w.entry("FXL-17")["finished"]


def test_the_reviewed_table_matches_the_order():
    cfg = tomllib.loads((TOP / "harness.host.toml").read_text())
    assert cfg["expected_hidden"][REPO] == {
        "FXL-14": ["acc-presentation.test.js"], "FXL-15": ["acc-order-story.test.js"],
        "FXL-16": ["acc-trades.test.js"], "FXL-17": [MINE],
        "FXL-19": [
            "acc-limits.test.js", "acc-analyse.test.js",
            "acc-presentation.test.js", "acc-performance.test.js",
        ],
        "FXL-20": ["acc-paging.test.js"], "FXL-21": ["acc-pager.test.js"],
        "FXL-22": ["acc-parties.test.js"], "FXL-23": ["acc-executions.test.js"],
        "FXL-24": ["acc-restart.test.js"], "FXL-25": ["acc-single-byte.test.js"],
        "FXL-26": ["acc-pick.test.js"],
        "FXL-27": ["acc-structure.test.js"], "FXL-28": ["acc-values.test.js"],
        "FXL-29": ["acc-findings.test.js"], "FXL-30": ["acc-headless.test.js"],
        "FXL-31": ["acc-leftout.test.js"], "FXL-32": ["acc-findings-page.test.js"],
        "FXL-33": ["acc-values.test.js"], "FXL-34": ["acc-leftout-cancelled.test.js"],
        "FXL-35": ["acc-groups.test.js"], "FXL-36": ["acc-group-findings.test.js"],
        "FXL-37": ["acc-groups-page.test.js"], "FXL-38": ["acc-sessions.test.js"],
        "FXL-39": ["acc-sequence.test.js"], "FXL-40": ["acc-repeats.test.js"],
        "FXL-41": ["acc-resend.test.js"], "FXL-42": ["acc-sessions-page.test.js"],
        "FXL-43": ["acc-facts.test.js", "acc-sessions.test.js", "acc-filters.test.js"],
        "FXL-44": ["acc-core-facts.test.js"], "FXL-45": ["acc-reader-page.test.js"],
        "FXL-46": ["acc-readers.test.js"],
        "FXL-47": ["acc-delimited.test.js", "acc-readers.test.js"],
        "FXL-48": ["acc-heartbeats.test.js"],
        "FXL-49": ["acc-session-end.test.js", "acc-sequence.test.js"],
        "FXL-50": ["acc-rejects.test.js"],
        "FXL-51": ["acc-sessions-step4-page.test.js", "acc-sessions-page.test.js"],
        "FXL-52": ["acc-resend-early.test.js"],
    }  # fmt: skip


# ---- a test that passed before and fails once is run again before it counts as a regression ----


class TwoRuns(Suite):
    """`later`, when set, is what the scorer reports from its second call of a pass on."""

    later = None

    def score(self, cfg, repo, hidden, root=None):
        sha, rows, names = super().score(cfg, repo, hidden, root)
        if self.later is not None and self.scored % 2 == 0:
            rows = list(self.later)
        return sha, rows, names


def second_landing(w, monkeypatch, later):  # noqa: F811
    """FXL-17 lands with every hidden test passing; at FXL-14's landing `OTHER > two` fails."""
    suite = TwoRuns(w, monkeypatch, {})
    landed(w)
    finish(suite)
    assert suite.scored == 1  # nothing failed: one run
    passing = list(suite.rows)
    suite.result(f"{OTHER} > two", "fail")
    suite.scored, suite.later = 0, passing if later == "pass" else list(suite.rows)
    w.land("FXL-14")
    finish(suite)
    return suite


def test_a_passed_test_that_fails_once_and_passes_on_the_rerun_is_no_regression(w, monkeypatch):  # noqa: F811
    suite = second_landing(w, monkeypatch, "pass")
    result = w.entry("FXL-14")["result"]
    assert suite.scored == 2 and result["regressions"] == [] and not w.entry("FXL-14")["held"]
    md = publish.read_outbox(w.root)[-1]["files"]["docs/runs/FXL-14.md"]
    assert "passed when the suite ran again" in md and f"`test/{OTHER} > two`" in md


def test_a_passed_test_that_fails_twice_is_a_regression_and_holds(w, monkeypatch):  # noqa: F811
    suite = second_landing(w, monkeypatch, "fail")
    result = w.entry("FXL-14")["result"]
    assert suite.scored == 2 and result["regressions"] == [f"test/{OTHER} > two"]
    assert w.entry("FXL-14")["held"]
