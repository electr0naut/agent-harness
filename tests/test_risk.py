"""D2: risk tiers pick the review depth from touched paths and (host-only) ticket labels."""

import json
from types import SimpleNamespace

import pytest
from test_reviewer import FINDING, fake_claude, runner, world  # noqa: F401

from harness import HarnessError, risk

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
