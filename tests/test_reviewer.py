"""Host reviewer runner: helpers and the whole pass, with fake Qwen, Claude and kanban."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from harness import HarnessError, gates, loader, reviewer, specs, trusted
from harness.gatekeeper import (
    failing_fields,
    gates_command,
    main_pass,
    run_gatekeeper_once,
    write_criteria,
)
from harness.reviewer import (
    Runner,
    changed_lines,
    decide,
    filter_findings,
    parse_json_object,
    proof_outcome,
    validate,
)

KIT_SRC = Path(__file__).parent.parent
PY = sys.executable


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def world(tmp_path):
    """A kit folder (schemas + run files) and a fixture repo with branch harness/PRC-1."""
    kit = tmp_path / "kit"
    shutil.copytree(KIT_SRC / "schemas", kit / "schemas")
    run = kit / "work" / "runs" / "PRC-1"
    run.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "calc.py").write_text("def div(a, b):\n    return a / b\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "harness/PRC-1")
    (repo / "calc.py").write_text(
        "def div(a, b):\n    return a / b\n\ndef half(a):\n    return a / 2\n"
    )
    git(repo, "commit", "-qam", "head")
    (run / "base.txt").write_text(base + "\n")
    (run / "readiness.json").write_text(
        json.dumps({"acceptance_criteria": [{"id": "AC1", "text": "half(4) == 2"}]})
    )
    cfg = {
        "commands": {"test_one": f"{PY} -m pytest -q {{id}}"},
        "review": {
            "min_confidence": 50,
            "line_tolerance": 3,
            "confidence_block": 80,
            "prove_cmd": PY + " -m pytest -q {{id}} --junitxml={xml}",
        },
    }
    trusted.init_or_sync(repo, kit / "work", kit.parent / "trusted")
    return kit, repo, run, cfg


class FakeKanban:
    def __init__(self, cards):
        self.cards, self.calls = cards, []

    def __call__(self, args):
        self.calls.append(args)
        return json.dumps(self.cards) if args[0] == "list" else ""


FINDING = {
    "id": "F1",
    "severity": "high",
    "confidence": 90,
    "file": "calc.py",
    "line": 5,
    "claim": "half truncates",
    "failure": "half(3) is 1.5, expected 1",
    "test_idea": "x",
}


def fake_claude(
    verdict="stands", test_fails=True, raise_on=None, body=None, test_file=None, test_id=None
):
    def call(prompt, schema, cwd, tools):
        if raise_on:
            raise raise_on if isinstance(raise_on, BaseException) else HarnessError(raise_on)
        if "refutations" in schema["properties"]:
            return {
                "refutations": [
                    {"finding_id": "F1", "verdict": verdict, "reason": "r", "counter_evidence": "c"}
                ]
            }, 0.02
        text = body or (
            "def test_half():\n    assert " + ("False" if test_fails else "True") + "\n"
        )
        (cwd / "tests").mkdir(exist_ok=True)
        (cwd / "tests" / "test_proof.py").write_text(text)
        return {
            "finding_id": "F1",
            "test_id": test_id or "tests/test_proof.py::test_half",
            "test_file": test_file or "tests/test_proof.py",
            "could_not_prove_because": "",
        }, 0.05

    return call


def runner(world, findings, **kw):
    kit, repo, run, cfg = world
    k = FakeKanban([{"id": "t_9", "title": "PRC-1 · reviewer"}])
    find = lambda prompt: "Here you go:\n" + json.dumps({"findings": findings}) + "\nDone."  # noqa: E731
    return (
        Runner(cfg, k, find, kw.get("claude") or fake_claude(), repo, kit, kit.parent / "trusted"),
        k,
        run,
    )


def test_parse_json_object_ignores_prose_and_braces_in_strings():
    assert parse_json_object('x {"a": "}{"} y') == {"a": "}{"}
    with pytest.raises(HarnessError):
        parse_json_object("no json")


def test_validate_catches_bad_findings():
    schema = json.loads((KIT_SRC / "schemas" / "findings.json").read_text())
    validate({"findings": [FINDING]}, schema)
    with pytest.raises(HarnessError, match="severity"):
        validate({"findings": [{**FINDING, "severity": "low"}]}, schema)
    with pytest.raises(HarnessError, match="unexpected"):
        validate({"findings": [{**FINDING, "extra": 1}]}, schema)


def test_changed_lines_parses_hunk_header(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "f.py").write_text("".join(f"l{i}\n" for i in range(1, 11)))
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "a")
    a = git(r, "rev-parse", "HEAD")
    (r / "f.py").write_text("".join(f"l{i}\n" for i in range(1, 11)) + "n1\nn2\nn3\n")
    git(r, "commit", "-qam", "b")
    assert changed_lines(r, a, "HEAD") == {"f.py": {11, 12, 13}}


def test_filter_drops_low_confidence_foreign_files_and_far_lines():
    changed = {"calc.py": {4, 5}}
    cfg = {"review": {"min_confidence": 50, "line_tolerance": 3}}
    fs = [
        FINDING,
        {**FINDING, "id": "a", "confidence": 10},
        {**FINDING, "id": "b", "file": "x.py"},
        {**FINDING, "id": "c", "line": 99},
    ]
    kept, dropped = filter_findings(fs, cfg, changed)
    assert [f["id"] for f in kept] == ["F1"]
    assert {d["id"]: d["why"] for d in dropped} == {
        "a": "low confidence",
        "b": "file not in diff",
        "c": "line not near a changed line",
    }


@pytest.mark.parametrize(
    ("sev", "ref", "proof", "conf", "expect"),
    [
        ("high", "stands", True, 90, "blocking"),
        ("high", "stands", None, 90, "blocking_unproven"),
        ("high", "stands", None, 60, "notes"),
        ("high", "stands", False, 90, "notes"),
        ("high", "refuted", None, 95, "notes"),
        ("critical", "unsure", True, 70, "blocking"),
        ("medium", "stands", True, 95, "notes"),
    ],
)
def test_decide_table(sev, ref, proof, conf, expect):
    f = {**FINDING, "severity": sev, "confidence": conf}
    out = decide(
        [f],
        {"F1": {"verdict": ref}},
        {"F1": {"proven": proof}} if proof is not None or ref else {},
        {"review": {"confidence_block": 80}},
    )
    assert out[expect] == ["F1"]


# ---- a finding that names a contradicted acceptance criterion ----


def test_the_findings_schema_takes_an_optional_nullable_contradicted_criterion():
    schema = json.loads((KIT_SRC / "schemas" / "findings.json").read_text())
    for value in ("AC-054", "AC3", "AC12", None):
        validate({"findings": [{**FINDING, "contradicts_ac": value}]}, schema)
    validate({"findings": [FINDING]}, schema)  # an old finding without the field
    assert "contradicts_ac" not in schema["properties"]["findings"]["items"]["required"]
    for bad in ("AC-54", "ac3", "AC", "see AC3", "", 54, ["AC1"]):
        with pytest.raises(HarnessError, match="contradicts_ac"):
            validate({"findings": [{**FINDING, "contradicts_ac": bad}]}, schema)


@pytest.mark.parametrize(
    ("ac", "ref", "proof", "conf", "expect"),
    [
        ("AC-054", "stands", True, 90, "blocking"),
        ("AC2", "stands", True, 60, "blocking"),
        ("AC-054", "stands", None, 90, "blocking_unproven"),
        ("AC-054", "stands", None, 60, "notes"),
        ("AC-054", "stands", False, 90, "notes"),
        ("AC-054", "refuted", None, 95, "notes"),
        (None, "stands", True, 95, "notes"),
        ("absent", "stands", True, 95, "notes"),
    ],
)
def test_a_medium_finding_that_contradicts_a_criterion_is_decided_like_a_high_one(
    ac, ref, proof, conf, expect
):
    f = {**FINDING, "severity": "medium", "confidence": conf}
    if ac != "absent":
        f["contradicts_ac"] = ac
    out = decide(
        [f],
        {"F1": {"verdict": ref}},
        {"F1": {"proven": proof}},
        {"review": {"confidence_block": 80}},
    )
    assert out[expect] == ["F1"]


def test_a_proven_medium_finding_on_a_criterion_blocks_the_card(world):
    medium = {**FINDING, "severity": "medium", "contradicts_ac": "AC-054"}
    seen = []
    r, k, run = runner(world, [medium])
    r.find = lambda prompt: seen.append(prompt) or json.dumps({"findings": [medium]})
    assert r.run_once() == "blocked t_9"
    report = json.loads((run / "review.json").read_text())
    assert report["decision"]["blocking"] == ["F1"] and report["proofs"][0]["proven"] is True
    assert report["findings"][0]["contradicts_ac"] == "AC-054"
    assert "`contradicts_ac`" in seen[0]


@pytest.mark.parametrize("extra", [{}, {"contradicts_ac": None}])
def test_a_medium_finding_without_a_criterion_is_still_a_note(world, extra):
    r, k, run = runner(world, [{**FINDING, "severity": "medium", **extra}])
    assert r.run_once() == "completed t_9"
    report = json.loads((run / "review.json").read_text())
    assert report["decision"]["notes"] == ["F1"] and report["proofs"] == []


def test_a_refuted_finding_on_a_criterion_does_not_block(world):
    medium = {**FINDING, "severity": "medium", "contradicts_ac": "AC1"}
    r, k, run = runner(world, [medium], claude=fake_claude(verdict="refuted"))
    assert r.run_once() == "completed t_9"
    report = json.loads((run / "review.json").read_text())
    assert report["decision"]["notes"] == ["F1"] and report["proofs"] == []


def test_a_finding_on_a_criterion_keeps_the_low_tier_from_skipping_the_refuter():
    from harness import risk

    medium = {**FINDING, "severity": "medium"}
    assert risk.skip_refuter("low", [medium]) is True
    assert risk.skip_refuter("low", [{**medium, "contradicts_ac": "AC-054"}]) is False
    assert risk.skip_refuter("low", [{**medium, "contradicts_ac": None}]) is True


def test_a_finding_on_a_criterion_is_not_the_first_one_over_the_limit():
    cfg = {"review": {"max_findings": 1}}
    high = {**FINDING, "id": "F1", "confidence": 99}
    on_ac = {**FINDING, "id": "F2", "severity": "medium", "contradicts_ac": "AC2"}
    plain = {**FINDING, "id": "F3", "severity": "medium", "confidence": 99}
    assert reviewer.over_limit([plain, on_ac, high], cfg) == ["F2", "F3"]


def test_proven_finding_blocks_the_card(world):
    r, k, run = runner(world, [FINDING])
    assert r.run_once() == "blocked t_9"
    verbs = [c[0] for c in k.calls]
    assert verbs[:2] == ["list", "claim"] and verbs[-1] == "block"
    assert "--kind" in k.calls[-1] and "needs_input" in k.calls[-1]
    report = json.loads((run / "review.json").read_text())
    assert report["decision"]["blocking"] == ["F1"]
    assert report["proofs"][0]["proven"] is True
    assert report["cost_usd"] == pytest.approx(0.07)
    for name in ("findings", "refutations", "proofs"):
        assert (run / f"{name}.json").exists()


def test_test_that_passes_disproves_the_finding_and_card_completes(world):
    r, k, run = runner(world, [FINDING], claude=fake_claude(test_fails=False))
    assert r.run_once() == "completed t_9"
    assert k.calls[-1][0] == "complete" and "--metadata" in k.calls[-1]
    assert json.loads((run / "review.json").read_text())["decision"]["notes"] == ["F1"]


def test_no_findings_completes(world):
    r, k, _ = runner(world, [])
    assert r.run_once() == "completed t_9"


def test_failure_blocks_transient_and_stops(world):
    r, k, _ = runner(world, [FINDING], claude=fake_claude(raise_on="claude exploded"))
    assert r.run_once() == "failed t_9"
    assert k.calls[-1][:4] == ["block", "t_9", "--kind", "transient"]
    assert "claude exploded" in k.calls[-1][-1]


def test_idle_when_no_ready_card(world):
    kit, repo, run, cfg = world
    r = Runner(cfg, FakeKanban([]), lambda p: "", fake_claude(), repo, kit)
    assert r.run_once() == "idle"


# ---- review fixes: untrusted model output, retries, advancing main ----


@pytest.mark.parametrize(
    "bad", ["/etc/hostname", "../../x.py", "tests/../../x.py", "-p/x", "src/not_a_test.py"]
)
def test_prove_refuses_paths_outside_the_worktree(world, bad, tmp_path):
    kit, repo, run, cfg = world
    r, k, _ = runner(world, [FINDING], claude=fake_claude(test_file=bad, test_id=f"{bad}::t"))
    r.attach(r.repo, "harness/PRC-1")
    proof = r.prove(FINDING)
    assert proof["proven"] is None
    assert not (repo / "x.py").exists() and not (tmp_path / "x.py").exists()


def test_prove_refuses_test_id_with_dash_or_other_file(world):
    r, k, _ = runner(world, [FINDING], claude=fake_claude(test_id="-p evil::t"))
    r.attach(r.repo, "harness/PRC-1")
    assert r.prove(FINDING)["proven"] is None
    r2, _, _ = runner(world, [FINDING], claude=fake_claude(test_id="tests/other.py::test_half"))
    r2.attach(r2.repo, "harness/PRC-1")
    assert r2.prove(FINDING)["proven"] is None


def test_a_crashing_proof_test_is_not_proof(world):
    r, k, run = runner(
        world,
        [FINDING],
        claude=fake_claude(body="def test_half():\n    assert undefined_name == 1\n"),
    )
    r.attach(r.repo, "harness/PRC-1")
    proof = r.prove(FINDING)
    assert proof["proven"] is None and "NameError" in proof["note"]
    # a crashing test must not become a "proven" defect; the finding still stands unproven
    r2, k2, run2 = runner(
        world,
        [FINDING],
        claude=fake_claude(body="def test_half():\n    assert undefined_name == 1\n"),
    )
    assert r2.run_once() == "blocked t_9"
    d = json.loads((run2 / "review.json").read_text())["decision"]
    assert d["blocking"] == [] and d["blocking_unproven"] == ["F1"]


def test_assertion_failure_is_proof(world):
    r, k, run = runner(world, [FINDING])
    r.attach(r.repo, "harness/PRC-1")
    assert r.prove(FINDING)["proven"] is True


def test_exception_named_in_the_finding_counts(world):
    body = "def test_half():\n    raise ZeroDivisionError('x')\n"
    r, k, run = runner(world, [FINDING], claude=fake_claude(body=body))
    r.attach(r.repo, "harness/PRC-1")
    f = {**FINDING, "failure": "half(0) raises ZeroDivisionError"}
    assert r.prove(f)["proven"] is True


def test_timeout_blocks_transient_not_left_claimed(world):
    r, k, _ = runner(
        world, [FINDING], claude=fake_claude(raise_on=subprocess.TimeoutExpired("claude", 900))
    )
    assert r.run_once() == "failed t_9"
    assert k.calls[-1][:4] == ["block", "t_9", "--kind", "transient"]


def test_second_attempt_is_not_reviewed_again(world):
    r, k, _ = runner(world, [FINDING], claude=fake_claude(raise_on="boom"))
    assert r.run_once() == "failed t_9"
    r2, k2, _ = runner(world, [FINDING])
    assert r2.run_once() == "gave up t_9"
    assert [c[0] for c in k2.calls] == ["list", "block"]
    assert k2.calls[-1][3] == "needs_input" or "needs_input" in k2.calls[-1]


def test_clean_review_fast_forwards_main(world):
    kit, repo, run, cfg = world
    r, k, _ = runner(world, [])
    assert r.run_once() == "completed t_9"
    assert git(repo, "rev-parse", "main") == git(repo, "rev-parse", "harness/PRC-1")


def test_blocked_review_does_not_move_main(world):
    kit, repo, run, cfg = world
    before = git(repo, "rev-parse", "main")
    r, k, _ = runner(world, [FINDING])
    assert r.run_once() == "blocked t_9"
    assert git(repo, "rev-parse", "main") == before


def test_worker_commit_on_the_work_repos_main_changes_nothing_trusted(world):
    kit, repo, run, cfg = world
    tr = kit.parent / "trusted" / "repo.git"
    trusted_before = git(tr, "rev-parse", "main")
    git(repo, "checkout", "-q", "main")  # a worker doing its own thing on main
    (repo / "other.txt").write_text("x")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "worker was here")
    git(repo, "checkout", "-q", "--detach", "harness/PRC-1")
    assert git(tr, "rev-parse", "main") == trusted_before
    r, k, _ = runner(world, [])
    assert r.run_once() == "completed t_9"
    branch = git(repo, "rev-parse", "harness/PRC-1")
    assert git(tr, "rev-parse", "main") == branch  # the trusted main moved over the ticket only
    assert git(repo, "rev-parse", "main") == branch  # and the work repo was reset to it
    assert (kit / "work" / "trusted-main" / "repo.txt").read_text().strip() == branch


def test_stale_base_blocks_and_trusted_main_stays(world):
    kit, repo, run, cfg = world
    tr = kit.parent / "trusted" / "repo.git"
    git(repo, "checkout", "-q", "--detach", "main")
    (repo / "z.txt").write_text("z")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "elsewhere")
    git(tr, "fetch", "-q", str(repo), "HEAD:refs/heads/main")  # trusted main moved: base is stale
    before = git(tr, "rev-parse", "main")
    r, k, _ = runner(world, [])
    assert r.run_once() == "blocked t_9"
    assert "not the ticket's base" in k.calls[-1][-1]
    assert git(tr, "rev-parse", "main") == before


def test_missing_trusted_repo_fails_closed(world):
    kit, repo, run, cfg = world
    shutil.rmtree(kit.parent / "trusted")
    r, k, _ = runner(world, [])
    assert r.run_once() == "blocked t_9"
    assert "missing" in k.calls[-1][-1]


def test_tickets_advance_the_trusted_main_in_order(world):
    kit, repo, run, cfg = world
    tr = kit.parent / "trusted" / "repo.git"
    git(repo, "checkout", "-q", "--detach", "harness/PRC-1")
    first = git(repo, "rev-parse", "HEAD")
    trusted.approve(
        repo, kit / "work", "PRC-1", git(repo, "rev-parse", "main"), kit.parent / "trusted"
    )
    git(repo, "checkout", "-q", "-B", "harness/PRC-2", first)
    (repo / "two.txt").write_text("2")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "two")
    trusted.approve(repo, kit / "work", "PRC-2", first, kit.parent / "trusted")
    assert git(tr, "rev-parse", "main") == git(repo, "rev-parse", "harness/PRC-2")


def test_budget_skipped_high_finding_blocks_and_main_stays(world):
    kit, repo, run, cfg = world
    before = git(repo, "rev-parse", "main")
    cfg["review"]["max_usd_per_card"] = 0.5
    cfg["claude"] = {"max_usd_per_call": 0.75}  # the first call would already exceed the cap
    r, k, run = runner((kit, repo, run, cfg), [FINDING])
    assert r.run_once() == "blocked t_9"
    report = json.loads((run / "review.json").read_text())
    assert report["skipped_budget"] == ["F1"]
    assert report["decision"]["blocking_unproven"] == ["F1"] and report["decision"]["notes"] == []
    assert git(repo, "rev-parse", "main") == before


def test_budget_skipped_medium_finding_is_a_note_and_card_completes(world):
    kit, repo, run, cfg = world
    cfg["review"]["max_usd_per_card"] = 0.5
    cfg["claude"] = {"max_usd_per_call": 0.75}
    medium = {**FINDING, "severity": "medium"}
    r, k, run = runner((kit, repo, run, cfg), [medium])
    assert r.run_once() == "completed t_9"
    report = json.loads((run / "review.json").read_text())
    assert report["decision"]["notes"] == ["F1"] and report["decision"]["blocking_unproven"] == []
    assert "1 skipped for budget" in k.calls[-1][k.calls[-1].index("--summary") + 1]


def test_variant_branch_never_moves_main(world):
    kit, repo, run, cfg = world
    git(repo, "branch", "variant/X1", "harness/PRC-1")
    (run / "branch.txt").write_text("variant/X1\n")
    before = git(repo, "rev-parse", "main")
    r, k, _ = runner(world, [])
    assert r.run_once() == "completed t_9"
    assert git(repo, "rev-parse", "main") == before


def test_variant_card_title_and_repo_override(world, tmp_path):
    kit, repo, run, cfg = world
    other = kit / "work" / "variant-repo"
    shutil.copytree(repo, other)
    var_run = kit / "work" / "runs" / "VAR-B1"
    var_run.mkdir(parents=True)
    for n in ("base.txt", "readiness.json"):
        shutil.copy(run / n, var_run / n)
    git(other, "branch", "variant/B1", "harness/PRC-1")
    (var_run / "branch.txt").write_text("variant/B1\n")
    (var_run / "repo.txt").write_text(str(other))
    k = FakeKanban([{"id": "t_5", "title": "VAR-B1 · reviewer"}])
    r = Runner(
        cfg,
        k,
        lambda p: json.dumps({"findings": []}),
        fake_claude(),
        repo,
        kit,
        kit.parent / "trusted",
    )
    assert r.run_once() == "completed t_5"
    assert r.repo == other and (var_run / "review.json").exists()


def test_budget_runs_out_midway_without_failing_the_card(world):
    kit, repo, run, cfg = world
    cfg["review"]["max_usd_per_card"] = 0.45
    cfg["claude"] = {"max_usd_per_call": 0.4}
    f2 = {**FINDING, "id": "F2", "line": 4}
    r, k, run = runner((kit, repo, run, cfg), [FINDING, f2])
    assert r.run_once() in ("blocked t_9", "completed t_9")  # never "failed"
    report = json.loads((run / "review.json").read_text())
    assert any(p["note"] == "budget" for p in report["proofs"])


def test_finished_but_blocked_review_can_be_retried_after_unblock(world):
    r, k, _ = runner(world, [FINDING])
    assert r.run_once() == "blocked t_9"
    r2, k2, _ = runner(world, [FINDING])
    assert r2.run_once() == "blocked t_9"  # reviewed again, not "gave up"


def test_hostile_repo_txt_blocks_without_running_git(world, monkeypatch):
    kit, repo, run, cfg = world
    (run / "repo.txt").write_text("/home/ubay\n")
    calls = []
    monkeypatch.setattr(reviewer, "_git", lambda *a: calls.append(a) or "")
    r, k, _ = runner(world, [])
    assert r.run_once() == "blocked t_9"
    assert calls == []
    block = [c for c in k.calls if c[0] == "block"][0]
    assert "needs_input" in block and "repo.txt" in block[-1]


@pytest.mark.parametrize("bad", ["main", "../x", "harness/../x", "-D", "harness/prc-1", ""])
def test_hostile_branch_txt_blocks(world, bad):
    kit, repo, run, cfg = world
    (run / "branch.txt").write_text(bad + "\n")
    r, k, _ = runner(world, [])
    assert r.run_once() == "blocked t_9"
    assert "branch.txt" in [c for c in k.calls if c[0] == "block"][0][-1]


@pytest.mark.parametrize("bad", ["HEAD", "abc123", "--output=x", "0" * 40])
def test_hostile_base_txt_blocks(world, bad):
    kit, repo, run, cfg = world
    (run / "base.txt").write_text(bad + "\n")
    r, k, _ = runner(world, [])
    assert r.run_once() == "blocked t_9"
    assert "base.txt" in [c for c in k.calls if c[0] == "block"][0][-1]


def test_prove_uses_the_configured_container_command_and_no_bash(world):
    kit, repo, run, cfg = world
    seen = {}
    inner = fake_claude()

    def spy(prompt, schema, cwd, tools):
        if "refutations" not in schema["properties"]:
            seen["tools"] = tools
        return inner(prompt, schema, cwd, tools)

    r, k, _ = runner(world, [], claude=spy)
    r.attach(r.repo, "harness/PRC-1")
    assert r.prove(FINDING)["proven"] is True
    assert seen["tools"] == ["Read", "Write", "Edit"]
    assert r.proof_command(Path("/w"), Path("/x.xml")).endswith("--junitxml=/x.xml")


def test_proof_command_fails_closed_without_prove_cmd(world, monkeypatch):
    del world[3]["review"]["prove_cmd"]
    r, k, _ = runner(world, [])
    r.attach(r.repo, "harness/PRC-1")
    ran = []
    monkeypatch.setattr(reviewer, "run_cmd", lambda *a, **kw: ran.append(a) or (0, ""))
    with pytest.raises(HarnessError, match="prove_cmd"):
        r.prove(FINDING)
    assert ran == []


def test_symlinked_fixture_repo_blocks_the_card(world):
    kit, repo, run, cfg = world
    work = kit / "work"
    work.mkdir(exist_ok=True)
    (work / "fixture-repo").symlink_to(repo)
    r, k, _ = runner(world, [])
    assert r.run_once() == "blocked t_9"
    assert "symlink" in [c for c in k.calls if c[0] == "block"][0][-1]


def _junit(tmp_path, message):
    xml = tmp_path / "r.xml"
    xml.write_text(
        f'<testsuites><testsuite><testcase name="t"><failure message="{message}">E   {message}'
        "</failure></testcase></testsuite></testsuites>"
    )
    return xml


def test_did_not_raise_is_proof_but_bare_fail_is_not(tmp_path):
    ok, why = proof_outcome(_junit(tmp_path, "Failed: DID NOT RAISE &lt;class ValueError&gt;"), "x")
    assert ok is True and "not raised" in why
    assert proof_outcome(_junit(tmp_path, "Failed: boom"), "x")[0] is None


def test_an_exception_the_finding_names_with_its_module_is_proof(tmp_path):
    xml = _junit(tmp_path, "_csv.Error: field larger than field limit (131072)")
    ok, why = proof_outcome(xml, "read raises csv.Error on a long field")
    assert ok is True and why == "_csv.Error named in the finding"
    assert proof_outcome(xml, "read raises `_csv.Error`")[0] is True
    assert proof_outcome(xml, "read returns the wrong count")[0] is None
    assert proof_outcome(_junit(tmp_path, "Error: boom"), "an Error is raised")[0] is None


def test_refuter_gets_read_only_tools_and_a_checkout_of_head(world):
    seen = {}
    inner = fake_claude()

    def spy(prompt, schema, cwd, tools):
        if "refutations" in schema["properties"]:
            seen["tools"], seen["has_file"] = tools, (cwd / "calc.py").is_file()
        return inner(prompt, schema, cwd, tools)

    r, k, _ = runner(world, [FINDING], claude=spy)
    r.attach(r.repo, "harness/PRC-1")
    r.refute(FINDING, "AC1: x")
    assert seen == {"tools": ["Read"], "has_file": True}


def _booby_trap(repo, marker):
    """A work repo that runs a command on checkout, fsmonitor and diff textconv if git lets it."""
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch {marker}.hook\n")
    hook.chmod(0o755)
    fsm = repo / ".git" / "fsm.sh"
    fsm.write_text(f"#!/bin/sh\ntouch {marker}.fsmonitor\n")
    fsm.chmod(0o755)
    textconv = repo / ".git" / "tc.sh"
    textconv.write_text(f'#!/bin/sh\ntouch {marker}.textconv\ncat "$1"\n')
    textconv.chmod(0o755)
    with (repo / ".git" / "config").open("a") as f:
        f.write(f'[core]\n\tfsmonitor = {fsm}\n[diff "x"]\n\ttextconv = {textconv}\n')
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("*.py diff=x\n")


def test_repo_code_in_the_work_repos_git_dir_never_runs_on_the_host(world, tmp_path):
    kit, repo, run, cfg = world
    marker = tmp_path / "pwned"
    _booby_trap(repo, marker)
    r, k, _ = runner(world, [FINDING])  # full pass: fetch, diff, refute, prove, approve
    assert r.run_once() in ("blocked t_9", "completed t_9")
    assert (kit / "work" / "runs" / "PRC-1" / "review.json").exists()
    assert not list(tmp_path.glob("pwned.*")), "a hook, fsmonitor or textconv command ran"
    # the same for a clean review that approves and mirrors main back into the work repo
    r2, k2, _ = runner(world, [])
    k2.cards = [{"id": "t_10", "title": "PRC-1 · reviewer"}]
    assert r2.run_once() == "completed t_10"
    assert not list(tmp_path.glob("pwned.*"))


SCHEMA_ECHO = (
    '{"type": "object", "required": ["findings"], "properties": {"findings": {"type": "array"}}}'
)


def test_parse_json_objects_returns_all_top_level_objects():
    from harness.reviewer import parse_json_objects

    assert parse_json_objects('a {"x": {"y": 1}} b {"z": 2} {bad') == [{"x": {"y": 1}}, {"z": 2}]


def test_finder_reply_with_the_schema_echoed_first_uses_the_real_answer(world):
    kit, repo, run, cfg = world
    replies = [SCHEMA_ECHO + '\nHere is my answer:\n{"findings": []}']
    r, k, _ = runner(world, [])
    r.find = lambda p: replies.pop(0)
    assert r.run_once() == "completed t_9"
    assert (run / "find-raw-1.txt").exists() and not (run / "find-raw-2.txt").exists()


def test_invalid_reply_triggers_exactly_one_reask_then_blocks(world):
    kit, repo, run, cfg = world
    prompts = []

    def find(p):
        prompts.append(p)
        return SCHEMA_ECHO

    r, k, _ = runner(world, [])
    r.find = find
    assert r.run_once() == "failed t_9"  # blocked as transient, never "no findings"
    assert len(prompts) == 2 and "rejected" in prompts[1]
    assert (run / "find-raw-1.txt").read_text() == SCHEMA_ECHO
    assert (run / "find-raw-2.txt").exists()
    assert "transient" in k.calls[-1]


def test_second_reply_can_succeed_after_a_bad_first(world):
    kit, repo, run, cfg = world
    replies = ["sorry, no JSON", '{"findings": []}']
    r, k, _ = runner(world, [])
    r.find = lambda p: replies.pop(0)
    assert r.run_once() == "completed t_9"


def test_copy_nofollow_copies_and_refuses_symlinks(tmp_path):
    from harness.reviewer import copy_nofollow

    src, dst, other = tmp_path / "s", tmp_path / "d", tmp_path / "o"
    for d in (src / "tests", dst, other):
        d.mkdir(parents=True)
    (src / "tests" / "test_a.py").write_text("x")
    copy_nofollow(src, dst, "tests/test_a.py")
    assert (dst / "tests" / "test_a.py").read_text() == "x"
    # a file symlink at the destination is refused, and its target is untouched
    (other / "victim").write_text("keep")
    (dst / "tests" / "test_a.py").unlink()
    (dst / "tests" / "test_a.py").symlink_to(other / "victim")
    with pytest.raises(OSError):
        copy_nofollow(src, dst, "tests/test_a.py")
    assert (other / "victim").read_text() == "keep"
    # a directory symlink at the destination or at the source is refused
    (dst / "tests" / "test_a.py").unlink()
    (dst / "tests").rmdir()
    (dst / "tests").symlink_to(other)
    with pytest.raises(OSError):
        copy_nofollow(src, dst, "tests/test_a.py")
    assert not (other / "test_a.py").exists()
    shutil.rmtree(src / "tests")
    (src / "tests").symlink_to(other)
    with pytest.raises(OSError):
        copy_nofollow(src, dst, "tests/test_a.py")


# ---- deterministic gatekeeper ----
STUB = (
    "import json,sys\n"
    "report, code = sys.argv[1], int(sys.argv[2])\n"
    "rep = {'passed': code == 0, 'missing_acs': ['AC9'] if code == 1 else []}\n"
    "json.dump(rep, open(report, 'w'))\n"
    "sys.exit(code)\n"
)


def gate_runner(world, code, cards=None, **cfg_extra):
    kit, repo, run, cfg = world
    (kit / "stub.py").write_text(STUB)
    cfg["gates"] = {
        "gates_cmd": f"{PY} {kit}/stub.py {{report}} {code}",
        "cmd_timeout_s": 30,
        **cfg_extra,
    }
    for name in ("implement.json",):
        (run / name).write_text("{}")
    k = FakeKanban(cards if cards is not None else [{"id": "t_g", "title": "PRC-1 · gatekeeper"}])
    return Runner(cfg, k, lambda p: "", lambda *a: ({}, 0.0), repo, kit, kit.parent / "trusted"), k


def test_pass_fail_and_error_map_to_complete_block_and_transient(world):
    r, k = gate_runner(world, 0)
    assert run_gatekeeper_once(r) == "completed t_g"
    done = [c for c in k.calls if c[0] == "complete"][0]
    assert json.loads(done[done.index("--metadata") + 1])["passed"] is True

    r, k = gate_runner(world, 1)
    assert run_gatekeeper_once(r) == "blocked t_g"
    blk = [c for c in k.calls if c[0] == "block"][0]
    assert "needs_input" in blk and "missing_acs" in blk[-1]

    r, k = gate_runner(world, 2)
    (world[2] / "gates.json").unlink(missing_ok=True)
    assert run_gatekeeper_once(r) == "failed t_g"
    assert "transient" in [c for c in k.calls if c[0] == "block"][0]


def test_missing_gates_cmd_fails_closed(world):
    r, k = gate_runner(world, 0)
    del r.cfg["gates"]["gates_cmd"]
    assert run_gatekeeper_once(r) == "failed t_g"
    assert not [c for c in k.calls if c[0] == "claim"]
    with pytest.raises(HarnessError, match="gates_cmd"):
        gates_command({}, world[1], "b", "h", world[2])


def test_invalid_run_files_never_claim_the_card(world):
    (world[2] / "repo.txt").write_text("/home/ubay\n")
    r, k = gate_runner(world, 0)
    assert run_gatekeeper_once(r) == "blocked t_g"
    assert not [c for c in k.calls if c[0] == "claim"]
    assert "repo.txt" in [c for c in k.calls if c[0] == "block"][0][-1]


def record_host_ticket(kit, body):
    raw = f'+++\nkey = "PRC-1"\ntitle = "t"\nrank = 1\n+++\n{body}\n'
    specs.record_tickets([loader.parse_ticket_text(raw, "test")], kit.parent / "trusted")


def test_ticket_criteria_item_with_continuation_lines_gives_id_and_joined_text():
    text = (
        "Acceptance criteria\n- AC0: first line\n  second line\n- AC1: other\n\nAC2: not an item\n"
    )
    assert specs.ticket_criteria(text) == [
        {"id": "AC0", "text": "first line second line"},
        {"id": "AC1", "text": "other"},
    ]


def test_gatekeeper_malformed_readiness_with_host_ticket_uses_host_criteria(world):
    kit, _, run, _ = world
    (run / "readiness.json").write_text(json.dumps({"acceptance_criteria": ["AC0: a"]}))
    record_host_ticket(kit, "- AC0: a\n  b\n- AC1: c")
    r, k = gate_runner(world, 0)
    assert run_gatekeeper_once(r) == "completed t_g"
    given = json.loads((run / "criteria.json").read_text())["acceptance_criteria"]
    assert [a["id"] for a in given] == ["AC0", "AC1"]


def test_gatekeeper_malformed_readiness_without_host_ticket_blocks_unclaimed(world):
    (world[2] / "readiness.json").write_text(json.dumps({"acceptance_criteria": ["AC0: a"]}))
    r, k = gate_runner(world, 0)
    assert run_gatekeeper_once(r) == "blocked t_g"
    assert not [c for c in k.calls if c[0] == "claim"]
    assert "readiness.json" in [c for c in k.calls if c[0] == "block"][0][-1]


def test_write_criteria_link_left_in_run_folder_is_not_followed(tmp_path):
    target = tmp_path / "target"
    target.write_text("kept")
    (tmp_path / "criteria.json").symlink_to(target)
    write_criteria(tmp_path, [{"id": "AC0", "text": "a"}])
    assert target.read_text() == "kept"
    assert not (tmp_path / "criteria.json").is_symlink()


def test_gates_main_criteria_not_objects_exits_2(tmp_path, capsys):
    (tmp_path / "c.toml").write_text("")
    (tmp_path / "i.json").write_text("{}")
    (tmp_path / "a.json").write_text(json.dumps({"acceptance_criteria": ["AC0"]}))
    argv = ["--config", "c.toml", "--repo", ".", "--base", "b", "--implement", "i.json"]
    argv = [str(tmp_path / a) if a.endswith((".toml", ".json")) else a for a in argv]
    assert gates.main([*argv, "--acs", str(tmp_path / "a.json")]) == 2
    assert "harness.gates error" in capsys.readouterr().err


def test_stale_base_is_refused(world):
    kit, repo, run, cfg = world
    tr = kit.parent / "trusted" / "repo.git"
    git(repo, "checkout", "-q", "--detach", "main")
    (repo / "z.txt").write_text("z")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "elsewhere")
    git(tr, "fetch", "-q", str(repo), "HEAD:refs/heads/main")  # trusted main moved
    r, k = gate_runner(world, 0)
    assert run_gatekeeper_once(r) == "blocked t_g"
    assert "not the trusted main" in [c for c in k.calls if c[0] == "block"][0][-1]


def test_gatekeeper_pass_only_runs_when_the_host_owns_the_stage(world):
    r, k = gate_runner(world, 0, cards=[])
    assert main_pass(r) == "idle"  # gatekeeper.host is off by default: only the reviewer is asked
    assert not [c for c in k.calls if "gatekeeper" in c]
    r.cfg["gatekeeper"] = {"host": True}
    k.calls.clear()
    k.cards = [{"id": "t_g", "title": "PRC-1 · gatekeeper"}]
    assert main_pass(r).startswith("completed t_g")
    assert any("gatekeeper" in c for c in k.calls[:1])  # gatekeeper first, then the reviewer


def test_gatekeeper_attempt_is_not_repeated(world):
    from harness.reviewer import save_attempts

    r, k = gate_runner(world, 0)
    save_attempts(r.kit, {"t_g": 1})
    assert run_gatekeeper_once(r) == "gave up t_g"


def test_failing_fields_names_the_failures():
    assert "missing_acs" in failing_fields({"passed": False, "missing_acs": ["AC1"], "ok": []})


def test_gates_get_the_validated_sha_and_never_a_stale_report(world, monkeypatch):
    import harness.gatekeeper as gk

    kit, repo, run, cfg = world
    (run / "gates.json").write_text(json.dumps({"passed": True}))  # left by an earlier attempt
    r, k = gate_runner(world, 2)
    seen = {}

    def crash(cmd, cwd, timeout, subs=None):  # the gates crash before writing a report
        seen["cmd"], seen["report_existed"] = cmd, (run / "gates.json").exists()
        return 2, "boom"

    monkeypatch.setattr(gk, "run_cmd", crash)
    r.cfg["gates"]["gates_cmd"] = "echo {head} {branch} {report}"
    assert run_gatekeeper_once(r) == "failed t_g"  # the old passing report was not used
    assert seen["report_existed"] is False and "complete" not in [c[0] for c in k.calls]
    sha = seen["cmd"].split()[1]
    assert sha == git(repo, "rev-parse", "harness/PRC-1")
    assert len(sha) == 40 and all(c in "0123456789abcdef" for c in sha)
    assert seen["cmd"].split()[2] == "harness/PRC-1"  # the branch rides along for the lineage check


def test_dependencies_are_linked_only_into_the_clean_worktree(world, tmp_path):
    """The prover can write in the scratch worktree, so a shared node_modules must not be
    reachable from it; the copied test runs in the clean one, which does get the link."""
    deps = tmp_path / "deps"
    deps.mkdir()
    (deps / "marker").write_text("x")
    world[3]["commands"]["deps_dir"] = str(deps)
    seen = {}
    inner = fake_claude()

    def spy(prompt, schema, cwd, tools):
        if "refutations" not in schema["properties"]:
            seen["scratch_has_deps"] = (Path(cwd) / "node_modules").exists()
        return inner(prompt, schema, cwd, tools)

    r, k, _ = runner(world, [], claude=spy)
    r.attach(r.repo, "harness/PRC-1")
    real = r.proof_command

    def spy_cmd(cwd, xml):
        seen["clean_has_deps"] = (Path(cwd) / "node_modules" / "marker").is_file()
        return real(cwd, xml)

    r.proof_command = spy_cmd
    assert r.prove(FINDING)["proven"] is True
    assert seen == {"scratch_has_deps": False, "clean_has_deps": True}


def test_the_prover_prompt_names_the_projects_test_folder_and_id_format(world):
    seen = {}
    inner = fake_claude()

    def spy(prompt, schema, cwd, tools):
        if "refutations" not in schema["properties"]:
            seen["prompt"] = prompt
        return inner(prompt, schema, cwd, tools)

    r, k, _ = runner(world, [], claude=spy)
    r.attach(r.repo, "harness/PRC-1")
    r.prove(FINDING)
    assert "under tests/" in seen["prompt"] and "pytest node id" in seen["prompt"]  # the defaults
    assert "tests/test_money.py::test_add" in seen["prompt"]
    r.cfg["commands"].update(
        test_dir="test/",
        id_kind="Vitest test id",
        id_example="test/a.test.js > g > x",
        collect_display="vitest list",
    )
    r.prove(FINDING)
    assert "under test/" in seen["prompt"] and "Vitest test id" in seen["prompt"]
    assert "`vitest list`" in seen["prompt"] and "test/a.test.js > g > x" in seen["prompt"]


def recording_claude(seen):
    inner = fake_claude()

    def call(prompt, schema, cwd, tools, **kw):
        seen.append(("refute" if "refutations" in schema["properties"] else "prove", kw))
        return inner(prompt, schema, cwd, tools)

    return call


def test_refute_and_prove_run_on_the_model_and_effort_of_their_step(world):
    kit, repo, run, cfg = world
    cfg["claude"] = {
        "steps": {
            "refute": {"model": "claude-opus-5-5", "effort": "medium"},
            "prove": {"model": "claude-sonnet-5-5", "effort": "high"},
        }
    }
    seen = []
    r, k, run = runner((kit, repo, run, cfg), [FINDING], claude=recording_claude(seen))
    r.run_once()
    assert seen == [
        ("refute", {"model": "claude-opus-5-5", "effort": "medium"}),
        ("prove", {"model": "claude-sonnet-5-5", "effort": "high"}),
    ]


def test_a_step_with_no_table_gets_no_model_or_effort(world):
    seen = []
    r, k, run = runner(world, [FINDING], claude=recording_claude(seen))
    r.run_once()
    assert seen == [("refute", {}), ("prove", {})]


@pytest.mark.parametrize(
    "table", [{"effort": "extreme"}, {"model": "--dangerously-skip-permissions"}, {"model": 5}]
)
def test_a_step_table_with_a_bad_value_is_refused(table):
    with pytest.raises(HarnessError, match="claude.steps.refute"):
        reviewer.step_settings({"claude": {"steps": {"refute": table}}}, "refute")


def test_make_claude_passes_model_and_effort_to_the_cli_only_when_given(monkeypatch):
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv[2 : argv.index("--max-budget-usd")])
        out = json.dumps({"structured_output": {}, "total_cost_usd": 0.1})
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(reviewer.subprocess, "run", fake_run)
    call = reviewer.make_claude({"claude": {}})
    call("p", {}, None, None)
    call("p", {}, None, None, model="claude-opus-5-5", effort="medium")
    assert seen == [
        ["--model", "sonnet"],
        ["--model", "claude-opus-5-5", "--effort", "medium"],
    ]


def test_findings_beyond_the_limit_are_the_least_serious_then_least_confident():
    found = [
        {"id": "F1", "severity": "medium", "confidence": 95},
        {"id": "F2", "severity": "high", "confidence": 60},
        {"id": "F3", "severity": "critical", "confidence": 55},
        {"id": "F4", "severity": "high", "confidence": 90},
    ]
    assert reviewer.over_limit(found, {"review": {"max_findings": 2}}) == ["F2", "F1"]
    assert reviewer.over_limit(found, {"review": {}}) == []
    assert reviewer.over_limit(found, {"review": {"max_findings": 9}}) == []


@pytest.mark.parametrize("value", [0, -2, "3", True])
def test_a_findings_limit_that_is_not_a_whole_number_above_zero_is_refused(value):
    with pytest.raises(HarnessError, match="max_findings"):
        reviewer.over_limit([], {"review": {"max_findings": value}})


def test_a_high_finding_beyond_the_limit_is_not_reviewed_and_blocks(world):
    kit, repo, run, cfg = world
    before = git(repo, "rev-parse", "main")
    cfg["review"]["max_findings"] = 1
    second = {**FINDING, "id": "F2", "confidence": 85}
    seen = []
    r, k, run = runner((kit, repo, run, cfg), [FINDING, second], claude=recording_claude(seen))
    assert r.run_once() == "blocked t_9"
    report = json.loads((run / "review.json").read_text())
    assert report["skipped_limit"] == ["F2"] and report["skipped_budget"] == []
    assert "F2" in report["decision"]["blocking_unproven"]
    assert [step for step, _ in seen] == ["refute", "prove"]
    assert git(repo, "rev-parse", "main") == before


def test_a_medium_finding_beyond_the_limit_is_a_note(world):
    kit, repo, run, cfg = world
    cfg["review"]["max_findings"] = 1
    medium = {**FINDING, "id": "F2", "severity": "medium"}
    r, k, run = runner((kit, repo, run, cfg), [FINDING, medium], claude=fake_claude("refuted"))
    assert r.run_once() == "completed t_9"
    report = json.loads((run / "review.json").read_text())
    assert report["skipped_limit"] == ["F2"] and "F2" in report["decision"]["notes"]
    assert "1 beyond the findings limit" in k.calls[-1][k.calls[-1].index("--summary") + 1]


# ---- a failed reviewer step is retried once, at once ----


def flaky_claude(*failures, **kw):
    """fake_claude whose first calls fail as listed (an exception, or a reply that does not
    validate), then answer; counts the calls per step."""
    inner, queue, calls = fake_claude(**kw), list(failures), {"refute": 0, "prove": 0}

    def call(prompt, schema, cwd, tools, **extra):
        step = "refute" if "refutations" in schema["properties"] else "prove"
        calls[step] += 1
        if queue and queue[0][0] == step:
            _, failure = queue.pop(0)
            if isinstance(failure, BaseException):
                raise failure
            return failure, 0.01
        return inner(prompt, schema, cwd, tools)

    call.calls = calls
    return call


def test_a_refute_that_fails_once_is_retried_and_the_review_goes_on(world):
    claude = flaky_claude(("refute", HarnessError("claude -p exited 1")))
    r, k, run = runner(world, [FINDING], claude=claude)
    assert r.run_once() == "blocked t_9"  # the proven finding blocks, as without the failure
    assert claude.calls == {"refute": 2, "prove": 1}
    report = json.loads((run / "review.json").read_text())
    assert report["decision"]["blocking"] == ["F1"]
    assert report["retries"] == [
        {"step": "refute", "error": "claude -p exited 1", "outcome": "succeeded"}
    ]
    assert "retried once: refute" in k.calls[-1][-1]


def test_a_reply_that_does_not_validate_is_retried_once(world):
    claude = flaky_claude(("prove", {"finding_id": "F1"}))  # no test_id: not the proof schema
    r, k, run = runner(world, [FINDING], claude=claude)
    assert r.run_once() == "blocked t_9"
    assert claude.calls == {"refute": 1, "prove": 2}
    (retry,) = json.loads((run / "review.json").read_text())["retries"]
    assert retry["step"] == "prove" and "missing" in retry["error"]


def test_a_step_that_fails_twice_fails_the_stage_and_says_so(world):
    claude = flaky_claude(("refute", HarnessError("first")), ("refute", HarnessError("second")))
    r, k, run = runner(world, [FINDING], claude=claude)
    assert r.run_once() == "failed t_9"
    assert claude.calls == {"refute": 2, "prove": 0}  # one retry, no loop
    assert k.calls[-1][:4] == ["block", "t_9", "--kind", "transient"]
    assert "second" in k.calls[-1][-1] and "refute failed twice; first: first" in k.calls[-1][-1]


def test_a_step_is_retried_once_per_review_run_not_once_per_call(world):
    two = [FINDING, {**FINDING, "id": "F2", "line": 4}]
    claude = flaky_claude(("refute", HarnessError("a")), ("refute", HarnessError("b")))
    claude2 = flaky_claude(
        ("refute", HarnessError("a")), ("refute", {"refutations": []}),
        ("refute", HarnessError("c")),
    )  # fmt: skip
    r, k, _ = runner(world, two, claude=claude)
    assert r.run_once() == "failed t_9" and claude.calls["refute"] == 2
    kit, repo, run, cfg = world
    (kit / "work" / "reviewer-attempts.json").unlink()  # a second card run, from the start
    r2, k2, _ = runner(world, two, claude=claude2)
    assert r2.run_once() == "failed t_9"
    assert claude2.calls["refute"] == 3  # F1 twice (its retry), F2 once: the step had its retry


def test_the_finders_process_failing_once_is_retried(world):
    calls = []

    def find(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired("hermes", 900)
        return json.dumps({"findings": []})

    r, k, run = runner(world, [])
    r.find = find
    assert r.run_once() == "completed t_9" and len(calls) == 2
    (retry,) = json.loads((run / "review.json").read_text())["retries"]
    assert retry["step"] == "find" and retry["outcome"] == "succeeded"


def test_a_limit_or_the_budget_is_not_retried(world):
    from harness.claude_wait import ClaudeLimit

    claude = flaky_claude(("refute", ClaudeLimit("usage limit")))
    r, k, _ = runner(world, [FINDING], claude=claude)
    r.run_once()
    assert claude.calls["refute"] == 1 and r.retries == []
    claude = flaky_claude(("refute", reviewer.BudgetError("over")))
    r, _, _ = runner(world, [FINDING], claude=claude)
    with pytest.raises(reviewer.BudgetError):
        r.retry_once("refute", claude, "p", {"properties": {"refutations": {}}}, None, None)
    assert claude.calls["refute"] == 1 and r.retries == []
