"""D2: risk tiers pick the review depth from touched paths and (host-only) ticket labels."""

import json
from types import SimpleNamespace

import pytest
from test_reviewer import FINDING, fake_claude, runner, world  # noqa: F401

from harness import HarnessError, reviewer, risk

MEDIUM = {**FINDING, "severity": "medium"}


def cfg(**risk_cfg):
    return {"risk": risk_cfg}


# ---- classification ----


@pytest.mark.parametrize(
    "path",
    [
        "package.json",
        "web/package.json",
        "package-lock.json",
        "vitest.config.ts",
        "apps/web/vitest.config.mjs",
        "conftest.py",
        "tests/conftest.py",
        "pyproject.toml",
    ],
)
def test_test_runner_and_dependency_config_is_high_risk_by_default(path):
    assert risk.classify({}, ["docs/a.md", path], [])["tier"] == "high"


def test_project_globs_extend_the_defaults_and_cannot_drop_them():
    c = cfg(high_risk_globs=["pricing/money.py", "billing/*"])
    assert risk.classify(c, ["pricing/money.py"], [])["tier"] == "high"
    assert risk.classify(c, ["billing/x.py"], [])["tier"] == "high"
    assert risk.classify(c, ["package.json"], [])["tier"] == "high"  # defaults stay


def test_a_slash_pattern_matches_the_whole_path_not_the_file_name():
    assert risk.matches("a/b/c.py", "a/*")
    assert not risk.matches("x/a/b.py", "a/*")
    assert risk.matches("deep/dir/package.json", "package.json")


def test_high_risk_label_makes_a_ticket_high_even_for_docs():
    c = cfg(high_risk_labels=["security"])
    assert risk.classify(c, ["docs/a.md"], ["security"])["tier"] == "high"


def test_low_tier_needs_docs_only_paths_or_a_low_label():
    assert risk.classify({}, ["docs/a.md", "README.md"], [])["tier"] == "low"
    assert risk.classify({}, ["docs/a.md", "src/x.py"], [])["tier"] == "standard"
    c = cfg(low_risk_labels=["chore"])
    assert risk.classify(c, ["src/x.py"], ["chore"])["tier"] == "low"
    assert risk.classify(c, ["src/x.py"], [])["tier"] == "standard"  # missing labels never lower it
    assert risk.classify({}, [], [])["tier"] == "standard"  # an empty diff is not "docs only"


def test_a_low_label_never_beats_a_high_risk_path():
    c = cfg(low_risk_labels=["chore"])
    assert risk.classify(c, ["package.json"], ["chore"])["tier"] == "high"


def test_only_the_low_tier_skips_the_refuter_and_only_without_serious_findings():
    assert risk.skip_refuter("low", [MEDIUM])
    assert risk.skip_refuter("low", [])
    assert not risk.skip_refuter("low", [MEDIUM, FINDING])
    assert not risk.skip_refuter("low", [{**FINDING, "severity": "critical"}])
    assert not risk.skip_refuter("standard", [MEDIUM])
    assert not risk.skip_refuter("high", [MEDIUM])


# ---- the label store ----


def test_labels_merge_across_loads_and_live_outside_the_kit(tmp_path):
    root = tmp_path / "state" / "trusted"
    risk.record_labels([SimpleNamespace(key="A-1", labels=["security"])], root)
    risk.record_labels([SimpleNamespace(key="B-1", labels=["chore"])], root)
    assert risk.read_labels(root) == {"A-1": ["security"], "B-1": ["chore"]}
    assert risk.labels_path(root) == tmp_path / "state" / "labels.json"


def test_a_corrupt_label_store_fails_closed(tmp_path):
    root = tmp_path / "state" / "trusted"
    risk.labels_path(root).parent.mkdir(parents=True)
    risk.labels_path(root).write_text("{oops")
    with pytest.raises(HarnessError, match="corrupt"):
        risk.read_labels(root)
    assert risk.read_labels(tmp_path / "none" / "trusted") == {}  # only a missing file is empty


# ---- the review follows the tier ----


class Counting:
    """fake_claude that counts how often the refuter and the prover are called."""

    def __init__(self, **kw):
        self.inner = fake_claude(**kw)
        self.refutes = self.proofs = 0

    def __call__(self, prompt, schema, cwd, tools):
        if "refutations" in schema["properties"]:
            self.refutes += 1
        else:
            self.proofs += 1
        return self.inner(prompt, schema, cwd, tools)


def review(world, findings, **risk_cfg):
    world[3]["risk"] = {"enabled": True, **risk_cfg}
    claude = Counting()
    r, k, run = runner(world, findings, claude=claude)
    report = r.review("PRC-1", run)
    return report, claude


LOW = {"low_risk_globs": ["calc.py"]}  # in the fixture the branch changes calc.py


def test_low_tier_with_only_a_medium_finding_skips_the_refuter(world):
    report, claude = review(world, [MEDIUM], **LOW)
    assert claude.refutes == 0 and claude.proofs == 0
    assert report["risk"]["tier"] == "low" and report["risk"]["refuter_skipped"] is True
    assert report["decision"]["notes"] == ["F1"] and report["decision"]["blocking"] == []


def test_low_tier_with_a_high_finding_gets_the_full_review(world):
    report, claude = review(world, [FINDING], **LOW)
    assert claude.refutes == 1 and claude.proofs == 1
    assert report["risk"]["tier"] == "low" and report["risk"]["refuter_skipped"] is False
    assert report["decision"]["blocking"] == ["F1"]


def test_standard_tier_refutes_even_a_medium_finding(world):
    report, claude = review(world, [MEDIUM])
    assert claude.refutes == 1
    assert report["risk"]["tier"] == "standard" and report["risk"]["refuter_skipped"] is False


def test_a_high_risk_glob_always_gets_the_full_review_even_when_also_low(world):
    report, claude = review(world, [MEDIUM], high_risk_globs=["calc.py"], **LOW)
    assert claude.refutes == 1 and report["risk"]["tier"] == "high"
    assert "calc.py" in report["risk"]["reason"]


def test_a_high_risk_label_from_host_state_forces_the_full_review(world):
    kit = world[0]
    risk.record_labels([SimpleNamespace(key="PRC-1", labels=["security"])], kit.parent / "trusted")
    report, claude = review(world, [MEDIUM], high_risk_labels=["security"], **LOW)
    assert claude.refutes == 1 and report["risk"]["tier"] == "high"


def test_a_low_label_from_host_state_can_lower_the_tier(world):
    kit = world[0]
    risk.record_labels([SimpleNamespace(key="PRC-1", labels=["chore"])], kit.parent / "trusted")
    report, claude = review(world, [MEDIUM], low_risk_labels=["chore"])
    assert claude.refutes == 0 and report["risk"]["tier"] == "low"


def test_a_label_in_the_run_folder_is_ignored(world):
    (world[2] / "ticket.json").write_text(json.dumps({"labels": ["chore"]}))
    report, claude = review(world, [MEDIUM], low_risk_labels=["chore"])
    assert report["risk"]["tier"] == "standard" and claude.refutes == 1  # only host state counts


def test_tiers_are_off_by_default_so_a_low_change_is_still_fully_reviewed(world):
    world[3]["risk"] = {**LOW}  # no `enabled`
    claude = Counting()
    r, k, run = runner(world, [MEDIUM], claude=claude)
    report = r.review("PRC-1", run)
    assert claude.refutes == 1 and report["risk"]["tier"] == "low"
    assert report["risk"]["refuter_skipped"] is False


# ---- every path the diff touches (deletes and renames), and agent/CI files ----


def git_repo(tmp_path):
    import subprocess

    r = tmp_path / "g"
    r.mkdir()

    def git(*a):
        subprocess.run(
            ["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@e.invalid", *a],
            check=True,
            capture_output=True,
        )

    git("init", "-q", "-b", "main")
    for name, text in {
        "README.md": "a\n",
        "conftest.py": "x = 1\n",
        "vitest.config.js": "export default {}\n",
        "src/a.py": "a = 1\n",
    }.items():
        (r / name).parent.mkdir(exist_ok=True)
        (r / name).write_text(text)
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    return r, git


def head_of(r):
    import subprocess

    return subprocess.run(
        ["git", "-C", str(r), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()


def test_changed_paths_lists_deletes_and_both_sides_of_a_rename(tmp_path):
    from harness.reviewer import changed_paths

    r, git = git_repo(tmp_path)
    base = head_of(r)
    (r / "README.md").write_text("b\n")
    (r / "conftest.py").unlink()
    (r / "docs").mkdir()
    (r / "vitest.config.js").rename(r / "docs" / "old.js")
    git("add", "-A")
    git("commit", "-q", "-m", "head")
    paths = changed_paths(r, base, head_of(r))
    assert sorted(paths) == ["README.md", "conftest.py", "docs/old.js", "vitest.config.js"]
    assert risk.classify({}, paths, [])["tier"] == "high"


def test_deleting_the_runner_config_beside_a_docs_change_is_high():
    assert risk.classify({}, ["README.md", "conftest.py"], [])["tier"] == "high"


def test_renaming_the_runner_config_into_docs_is_high():
    paths = ["docs/old.js", "vitest.config.js"]  # --no-renames: both names appear
    assert risk.classify({}, paths, [])["tier"] == "high"
    assert risk.classify({}, ["docs/old.js"], [])["tier"] == "low"  # the new name alone looks docs


def test_deleting_a_source_file_in_a_docs_ticket_is_not_low():
    assert risk.classify({}, ["README.md", "src/a.py"], [])["tier"] == "standard"


@pytest.mark.parametrize(
    "path",
    [
        "CLAUDE.md",
        "sub/CLAUDE.md",
        "AGENTS.md",
        "SKILL.md",
        ".claude/settings.json",
        ".claude/skills/x/SKILL.md",
        ".gitlab-ci.yml",
        ".github/workflows/ci.yml",
        "Dockerfile",
        "docker/Dockerfile.lab",
        "Makefile",
        "harness.toml",
    ],
)
def test_agent_instruction_and_build_files_are_high_even_though_md_is_low(path):
    assert risk.classify({}, ["docs/a.md", path], [])["tier"] == "high"
    assert risk.classify({}, [path], [])["tier"] == "high"


def test_a_plain_markdown_file_is_still_low():
    assert risk.classify({}, ["docs/guide.md", "NOTES.md"], [])["tier"] == "low"


def test_review_classifies_a_deleted_file_by_its_old_path(world):
    from test_reviewer import git

    repo = world[1]
    git(repo, "checkout", "-q", "harness/PRC-1")
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("doc\n")
    (repo / "calc.py").unlink()
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "delete calc and add docs")
    git(repo, "checkout", "-q", "--detach")
    report, claude = review(world, [], high_risk_globs=["calc.py"], low_risk_globs=["docs/*"])
    assert report["risk"]["tier"] == "high" and "calc.py" in report["risk"]["reason"]
    report, _ = review(world, [], low_risk_globs=["docs/*"])
    assert report["risk"]["tier"] == "standard"  # a deleted source file is not docs-only


@pytest.mark.parametrize(
    "path",
    [
        "auth/login.py",
        "src/auth/login.py",
        "payments/x.py",
        "a/b/migrations/001.sql",
        "infra/main.tf",
    ],
)
def test_the_projects_configured_sensitive_paths_are_high(path):
    import tomllib
    from pathlib import Path

    cfg = tomllib.loads((Path(__file__).parent.parent / "harness.host.toml").read_text())
    assert risk.classify(cfg, [path], [])["tier"] == "high"
    assert risk.classify(cfg, ["src/ordinary.py"], [])["tier"] == "standard"


def test_a_diff_over_the_line_limit_is_high_and_the_limit_itself_is_not():
    c = cfg(high_diff_lines=500)
    assert risk.classify(c, ["src/a.py"], [], 501)["tier"] == "high"
    assert "501 lines" in risk.classify(c, ["src/a.py"], [], 501)["reason"]
    assert risk.classify(c, ["src/a.py"], [], 500)["tier"] == "standard"
    assert risk.classify(c, ["docs/a.md"], [], 900)["tier"] == "high"  # size beats "docs only"
    assert risk.classify({}, ["src/a.py"], [], 10_000)["tier"] == "standard"  # no limit configured


def test_changed_line_count_adds_added_and_deleted_lines(tmp_path):
    from harness.reviewer import changed_line_count

    r, git = git_repo(tmp_path)
    base = head_of(r)
    (r / "src" / "a.py").write_text("a = 2\nb = 2\nc = 3\n")  # 1 deleted, 3 added
    (r / "new.txt").write_text("1\n2\n")  # 2 added
    git("add", "-A")
    git("commit", "-q", "-m", "head")
    assert changed_line_count(r, base, head_of(r)) == 6


def test_review_goes_high_on_a_large_diff(world):
    report, claude = review(world, [MEDIUM], high_diff_lines=2, **LOW)
    assert report["risk"]["tier"] == "high" and claude.refutes == 1


# ---- a first pass that edits or deletes a base test is high ----


def test_editing_or_deleting_a_test_on_base_is_a_high_risk_signal():
    out = risk.classify({}, ["docs/a.md"], [], 0, ["tests/test_old.py"])
    assert out["tier"] == "high" and "tests/test_old.py" in out["reason"]
    assert risk.classify({}, ["docs/a.md"], [], 0, [])["tier"] == "low"  # nothing touched


def test_touched_base_tests_reads_modified_and_deleted_not_added_files(tmp_path):
    from harness.reviewer import touched_base_tests

    r, git = git_repo(tmp_path)
    (r / "tests").mkdir(exist_ok=True)
    for n in ("a", "b", "c"):
        (r / "tests" / f"test_{n}.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "tests")
    base = head_of(r)
    (r / "tests" / "test_a.py").write_text("x = 2\n")  # edited
    (r / "tests" / "test_b.py").unlink()  # deleted
    (r / "tests" / "test_d.py").write_text("x = 1\n")  # added: not on base
    git("add", "-A")
    git("commit", "-q", "-m", "head")
    got = touched_base_tests(r, base, head_of(r), ["tests/*"])
    assert got == ["tests/test_a.py", "tests/test_b.py"]


def test_review_goes_high_when_the_branch_edits_a_base_test(world, monkeypatch):
    monkeypatch.setattr(reviewer, "touched_base_tests", lambda *a, **k: ["tests/test_old.py"])
    report, claude = review(world, [MEDIUM], **LOW)
    assert report["risk"]["tier"] == "high" and claude.refutes == 1
