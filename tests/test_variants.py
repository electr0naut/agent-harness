"""Review variants: edit application, bug lines, branch construction, scoring."""

import json
import shutil
from pathlib import Path

import pytest

from harness import HarnessError
from harness.variants import (
    apply_edits,
    bug_lines,
    create_card,
    load_variants,
    prepare,
    score,
)

KIT_SRC = Path(__file__).parent.parent


@pytest.fixture
def kit(tmp_path):
    k = tmp_path / "kit"
    shutil.copytree(KIT_SRC / "eval", k / "eval")
    return k


def test_every_variant_applies_exactly_once_to_its_reference_file():
    variants = load_variants(KIT_SRC)
    assert sorted(variants) == ["B1", "B2", "B3", "B4", "B5", "B6", "C1", "C2", "C3", "C4"]
    for v in variants.values():
        ref = (KIT_SRC / "eval/fixture/reference" / v["file"]).read_text()
        assert apply_edits(v, ref) != ref


def test_an_edit_that_matches_twice_or_never_names_the_variant():
    v = {"id": "X9", "edit": [{"find": "zzz", "replace": "y"}]}
    with pytest.raises(HarnessError, match="X9 edit 0"):
        apply_edits(v, "no match here")


def test_bug_lines_cover_replaced_and_deleted_lines():
    ref = "a\nb\nc\nd\n"
    assert bug_lines(ref, "a\nB\nc\nd\n") == [2]
    assert bug_lines(ref, "a\nb\nd\n") == [2, 3]  # c deleted: the lines around the gap


def test_prepare_builds_base_and_head_without_tests_and_leaves_main_alone(kit, tmp_path):
    repo = tmp_path / "vrepo"
    info = prepare("B1", kit, repo)
    from harness.variants import _git

    assert info["kind"] == "bug" and info["bug_lines"]
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    files = _git(repo, "diff", "--name-only", f"variant-base/B1", "variant/B1").splitlines()  # noqa: F541
    assert files == ["pricing/tiers.py"]  # only the variant's file; no tests in the diff
    base_files = _git(repo, "ls-tree", "-r", "--name-only", "variant-base/B1").splitlines()
    assert {"pricing/money.py", "pricing/pricelist.py", "pricing/discount.py"} <= set(base_files)
    assert "pricing/tiers.py" not in base_files  # the variant's own ticket comes in the head
    main_files = _git(repo, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "pricing/money.py" not in main_files
    run = kit / "work" / "runs" / "VAR-B1"
    assert (run / "branch.txt").read_text().strip() == "variant/B1"
    assert json.loads((run / "readiness.json").read_text())["acceptance_criteria"][0]["id"] == "AC1"


def test_card_is_created_for_the_reviewer_only(kit):
    calls = []

    def fake(args):
        calls.append(args)
        return json.dumps({"id": "t_1"})

    assert create_card("B1", kit, fake) == "t_1"
    args = calls[0]
    assert args[args.index("--assignee") + 1] == "reviewer" and args[1] == "VAR-B1 · reviewer"


def test_score_catches_and_false_blocks(kit, tmp_path):
    run = kit / "work" / "runs"
    for vid, kind, bug in (("B1", "bug", [10]), ("C1", "clean", [])):
        d = run / f"VAR-{vid}"
        d.mkdir(parents=True)
        (d / "variant.json").write_text(
            json.dumps({"id": vid, "kind": kind, "file": "pricing/tiers.py", "bug_lines": bug})
        )
    finding = {
        "id": "F1",
        "severity": "high",
        "confidence": 90,
        "file": "pricing/tiers.py",
        "line": 12,
    }
    review = {
        "findings": [finding],
        "decision": {"blocking": ["F1"], "blocking_unproven": [], "notes": []},
        "cost_usd": 0.1,
    }
    for vid in ("B1", "C1"):
        (run / f"VAR-{vid}" / "review.json").write_text(json.dumps(review))
    assert score("B1", kit)["caught"] is True
    assert score("C1", kit)["false_block"] is True
    far = {**review, "findings": [{**finding, "line": 40}]}
    (run / "VAR-B1" / "review.json").write_text(json.dumps(far))
    assert score("B1", kit)["caught"] is False


def test_ensure_repo_works_from_a_read_only_kit(tmp_path):
    import os
    import shutil
    import stat

    from harness import variants

    kit = tmp_path / "kit"
    shutil.copytree(Path(__file__).parent.parent / "eval", kit / "eval")
    for root, dirs, files in os.walk(kit):  # what a root-owned kit looks like to the worker
        for n in [*dirs, *files]:
            p = Path(root) / n
            p.chmod(p.stat().st_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    repo = tmp_path / "repo"
    variants.ensure_repo(kit, repo)
    assert (repo / ".git").exists() and os.access(repo, os.W_OK)
    for n in [*kit.rglob("*"), kit]:  # let pytest clean up
        n.chmod(n.stat().st_mode | stat.S_IWUSR)
