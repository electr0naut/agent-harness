# ruff: noqa: F811
"""D10: the spec-conformance pass reads the diff against the full ticket and the design docs."""

import json
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_fixloop import Board, enable, ledger_root, review_runner  # noqa: F401
from test_reviewer import FINDING, FakeKanban, fake_claude, world  # noqa: F401

from harness import HarnessError, fixloop, specs
from harness.reviewer import Runner

TICKET = '+++\nkey = "PRC-1"\n+++\nhalf(4) must return exactly 2 and half(3) must return 1.\n'
DESIGN = "TR-9: half() rounds a result down to a whole number before it returns.\n"
QUOTE = "half(3) must return 1"
SPEC_FINDING = {**FINDING, "id": "S1", "claim": "half(3) is 1.5", "spec_ref": QUOTE}


def setup(world, tmp_path, ticket=TICKET, doc=DESIGN, on=True):
    kit, repo, run, cfg = world
    root = kit.parent / "trusted"
    host = tmp_path / "hostspecs"
    host.mkdir()
    (host / "design.md").write_text(doc)
    cfg["review"]["spec_pass"] = on
    cfg["review"]["spec_docs"] = [str(host / "design.md")]
    if ticket is not None:
        specs.record_tickets([SimpleNamespace(key="PRC-1", raw=ticket)], root)
    return host


def spec_claude(spec_findings, calls=None, budgets=None, **kw):
    inner = fake_claude(**kw)

    def call(prompt, schema, cwd, tools, budget=None):
        if "spec_ref" in schema["properties"].get("findings", {}).get("items", {}).get(
            "properties", {}
        ):
            if calls is not None:
                calls.append(prompt)
            if budgets is not None:
                budgets.append(budget)
            return {"findings": [dict(f) for f in spec_findings]}, 0.03
        return inner(prompt, schema, cwd, tools)

    return call


def runner(world, finder, claude):
    kit, repo, run, cfg = world
    k = FakeKanban([{"id": "t_9", "title": "PRC-1 · reviewer"}])
    find = lambda prompt: json.dumps({"findings": finder})  # noqa: E731
    return Runner(cfg, k, find, claude, repo, kit, kit.parent / "trusted"), k, run


def test_missing_ticket_text_blocks_and_spends_nothing(world, tmp_path):
    setup(world, tmp_path, ticket=None)
    calls = []
    r, k, run = runner(world, [], spec_claude([], calls))
    assert r.run_once() == "blocked t_9"
    assert k.calls[-1][:4] == ["block", "t_9", "--kind", "needs_input"]
    assert "ticket PRC-1 is missing" in k.calls[-1][-1] or "missing" in k.calls[-1][-1]
    assert calls == [] and not (run / "review.json").exists()


def test_a_missing_spec_document_blocks(world, tmp_path):
    host = setup(world, tmp_path)
    (host / "design.md").unlink()
    r, k, _ = runner(world, [], spec_claude([]))
    assert r.run_once() == "blocked t_9"
    assert "needs_input" in k.calls[-1] and "missing" in k.calls[-1][-1]


def test_the_pass_is_off_unless_configured(world, tmp_path):
    setup(world, tmp_path, ticket=None, on=False)
    calls = []
    r, k, run = runner(world, [], spec_claude([SPEC_FINDING], calls))
    assert r.run_once() == "completed t_9" and calls == []
    assert json.loads((run / "review.json").read_text())["spec_pass"]["ran"] is False


def test_a_finding_whose_quote_is_not_in_the_inputs_is_dropped_and_logged(world, tmp_path):
    setup(world, tmp_path)
    bad = {**SPEC_FINDING, "spec_ref": "half must always return a float"}
    r, k, run = runner(world, [], spec_claude([bad, {**SPEC_FINDING, "id": "S2", "spec_ref": ""}]))
    assert r.run_once() == "completed t_9"
    report = json.loads((run / "review.json").read_text())
    assert report["findings"] == []
    assert [d["id"] for d in report["spec_pass"]["dropped"]] == ["S1", "S2"]
    assert report["spec_pass"]["ran"] is True


def test_a_quote_that_wraps_over_lines_still_matches(world, tmp_path):
    setup(world, tmp_path, ticket=TICKET.replace("half(3) must", "half(3)\nmust"))
    r, k, run = runner(world, [], spec_claude([SPEC_FINDING], test_fails=False))
    r.run_once()
    assert len(json.loads((run / "review.json").read_text())["findings"]) == 1


def test_spec_findings_go_through_refute_and_prove(world, tmp_path):
    setup(world, tmp_path)
    r, k, run = runner(world, [], spec_claude([SPEC_FINDING]))
    assert r.run_once() == "blocked t_9"
    report = json.loads((run / "review.json").read_text())
    assert report["findings"][0]["source"] == "spec" and report["findings"][0]["id"] == "F1"
    assert report["refutations"][0]["verdict"] == "stands"
    assert report["proofs"][0]["proven"] is True
    assert report["decision"]["blocking"] == ["F1"]
    assert report["cost_usd"] == pytest.approx(0.03 + 0.02 + 0.05)  # spec pass + refute + prove


def test_spec_findings_are_merged_after_the_finders_and_renumbered(world, tmp_path):
    setup(world, tmp_path)
    first = {**FINDING, "id": "F1", "line": 4, "confidence": 60}
    r, k, run = runner(world, [first], spec_claude([SPEC_FINDING], test_fails=False))
    r.run_once()
    ids = [
        (f["id"], f.get("source"))
        for f in json.loads((run / "review.json").read_text())["findings"]
    ]
    assert ids == [("F1", None), ("F2", "spec")]


def test_a_refuted_spec_finding_does_not_block(world, tmp_path):
    setup(world, tmp_path)
    r, k, run = runner(world, [], spec_claude([SPEC_FINDING], verdict="refuted"))
    assert r.run_once() == "completed t_9"


def test_a_proven_spec_finding_triggers_the_review_pass(world, tmp_path):
    setup(world, tmp_path)
    enable(world[3])
    b = Board()
    b.cards[b.old["reviewer"]]["status"] = "ready"
    b.cards[b.old["gatekeeper"]]["status"] = "done"
    r = review_runner(world, [], spec_claude([SPEC_FINDING]), b)
    assert r.run_once() == f"fix requested for {b.old['reviewer']}"
    proven = json.loads((world[2] / "fix-1.json").read_text())["feedback"]["proven"][0]
    assert proven["finding"]["spec_ref"] == QUOTE
    assert fixloop.read_ledger()[0]["trigger"] == "review"


def test_the_spec_pass_reads_the_ticket_and_the_design_from_host_state(world, tmp_path):
    setup(world, tmp_path)
    calls = []
    r, k, run = runner(world, [], spec_claude([], calls))
    assert r.run_once() == "completed t_9", k.calls[-1]
    assert len(calls) == 1  # at most one spec pass per review
    assert "half(4) must return exactly 2" in calls[0] and "rounds a result down" in calls[0]
    assert "def half" in calls[0]  # the diff


def test_a_copy_under_work_changes_nothing(world, tmp_path):
    kit = world[0]
    setup(world, tmp_path)
    (kit / "work").mkdir(exist_ok=True)
    (kit / "work" / "design.md").write_text("TR-9: half() must return a float always.\n")
    (kit / "work" / "tickets").mkdir()
    (kit / "work" / "tickets" / "PRC-1.md").write_text("half is a float, anything goes\n")
    fake = {**SPEC_FINDING, "spec_ref": "half is a float, anything goes"}
    r, k, run = runner(world, [], spec_claude([fake]))
    assert r.run_once() == "completed t_9"  # the quote from work/ is not in the host inputs
    assert json.loads((run / "review.json").read_text())["spec_pass"]["dropped"]


def test_a_spec_document_inside_the_kit_is_refused(world, tmp_path):
    kit = world[0]
    setup(world, tmp_path)
    (kit / "work").mkdir(exist_ok=True)
    (kit / "work" / "design.md").write_text(DESIGN)
    world[3]["review"]["spec_docs"] = [str(kit / "work" / "design.md")]
    r, k, _ = runner(world, [], spec_claude([]))
    assert r.run_once() == "blocked t_9"
    assert "inside the kit" in k.calls[-1][-1]


def test_a_relative_spec_document_path_is_refused(world, tmp_path):
    setup(world, tmp_path)
    world[3]["review"]["spec_docs"] = ["specs/design.md"]
    r, k, _ = runner(world, [], spec_claude([]))
    assert r.run_once() == "blocked t_9" and "absolute" in k.calls[-1][-1]


def test_over_budget_blocks_transient_and_never_skips_the_pass(world, tmp_path):
    setup(world, tmp_path)
    world[3]["review"]["max_usd_per_card"] = 0.5
    world[3]["claude"] = {"max_usd_per_call": 0.75}
    r, k, run = runner(world, [], spec_claude([]))
    assert r.run_once() == "failed t_9"
    assert k.calls[-1][:4] == ["block", "t_9", "--kind", "transient"]
    assert "budget" in k.calls[-1][-1] and not (run / "review.json").exists()


def test_a_diff_too_big_for_one_pass_blocks(world, tmp_path):
    setup(world, tmp_path)
    world[3]["review"]["spec_max_chars"] = 10
    r, k, _ = runner(world, [], spec_claude([]))
    assert r.run_once() == "blocked t_9" and "needs_input" in k.calls[-1]


def test_a_spec_pass_with_a_bad_reply_blocks_transient(world, tmp_path):
    setup(world, tmp_path)
    r, k, _ = runner(world, [], lambda p, s, c, t, **kw: ({"findings": [{"id": "x"}]}, 0.01))
    assert r.run_once() == "failed t_9"


def test_tickets_are_recorded_outside_the_kit_and_a_bad_key_is_refused(tmp_path):
    root = tmp_path / "state" / "trusted"
    specs.record_tickets([SimpleNamespace(key="FXL-2B", raw="text")], root)
    assert (tmp_path / "state" / "tickets" / "FXL-2B.md").read_text() == "text"
    assert specs.read_ticket("FXL-2B", root) == "text"
    with pytest.raises(specs.SpecInputError):
        specs.read_ticket("../labels", root)
    with pytest.raises(HarnessError):
        specs.record_tickets([SimpleNamespace(key="../x", raw="t")], root)
    specs.record_tickets([SimpleNamespace(key="FXL-2B", raw="newer")], root)
    assert specs.read_ticket("FXL-2B", root) == "newer"


def test_the_fix_lens_overlay_turns_the_pass_on_with_a_host_only_design_path():
    kit = Path(__file__).parent.parent
    rev = tomllib.loads((kit / "eval" / "fix-lens" / "harness.fixlens.toml").read_text())["review"]
    assert rev["spec_pass"] is True
    for doc in rev["spec_docs"]:
        assert doc.startswith("~/.local/state/agent-harness/specs/")
    for name in ("harness.toml", "harness.host.toml"):  # the default stays off
        assert "spec_pass" not in tomllib.loads((kit / name).read_text())["review"]


def test_the_loader_keeps_the_whole_ticket_file(tmp_path):
    from harness.loader import parse_ticket

    f = tmp_path / "T-1.md"
    f.write_text('+++\nkey = "T-1"\ntitle = "t"\n+++\nbody here\n')
    t = parse_ticket(f)
    assert t.raw == f.read_text() and t.body == "body here"


def test_the_spec_call_has_its_own_budget_and_other_calls_keep_the_per_call_limit(world, tmp_path):
    setup(world, tmp_path)
    budgets, plain = [], []
    inner = spec_claude([SPEC_FINDING], budgets=budgets)

    def call(prompt, schema, cwd, tools, **kw):
        if "refutations" in schema["properties"] or "test_id" in schema["properties"]:
            plain.append(kw)
        return inner(prompt, schema, cwd, tools, **kw)

    r, k, run = runner(world, [], call)
    r.run_once()
    assert budgets == [2.0]  # the default
    assert plain and all(kw == {} for kw in plain)  # refuter and prover: no override


def test_spec_budget_is_configurable_and_still_bounded_by_the_card_budget(world, tmp_path):
    setup(world, tmp_path)
    world[3]["review"]["spec_budget_usd"] = 1.25
    budgets = []
    r, k, run = runner(world, [], spec_claude([], budgets=budgets))
    assert r.run_once() == "completed t_9" and budgets == [1.25]
    world[3]["review"]["max_usd_per_card"] = 1.0  # card budget below the spec call's limit
    r2, k2, _ = runner(world, [], spec_claude([]))
    assert r2.run_once() == "failed t_9" and "budget" in k2.calls[-1][-1]


def test_make_claude_passes_the_budget_to_the_cli_only_when_given(monkeypatch):
    import subprocess

    from harness import reviewer

    seen = []

    def fake_run(argv, **kw):
        seen.append(argv[argv.index("--max-budget-usd") + 1])
        out = json.dumps({"structured_output": {}, "total_cost_usd": 0.1})
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(reviewer.subprocess, "run", fake_run)
    call = reviewer.make_claude({"claude": {"max_usd_per_call": 0.75}})
    call("p", {}, None, None)
    call("p", {}, None, None, budget=2.0)
    assert seen == ["0.75", "2.0"]
