"""M3 acceptance tests for gates.py (mutation excluded), on throwaway git repos."""

import subprocess
import sys
from pathlib import Path

import pytest

from harness.gates import run_gates

PY = sys.executable


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, body in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def cfg() -> dict:
    return {
        "commands": {
            "lint": "",
            "typecheck": "",
            "test_full": f"{PY} -m pytest -q",
            "test_affected": "",
            "test_one": f"{PY} -m pytest -q {{id}}",
            "collect": f"{PY} -m pytest --collect-only -q",
            "collect_regex": r"^\S+::\S+",
            "test_globs": ["tests/*"],
        },
        "tests": {"max_per_ac": 3},
        "gates": {"cmd_timeout_s": 60},
    }


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    base = commit(
        r,
        {
            "calc.py": "def add(a, b):\n    return a + b\n",
            "tests/test_old.py": "from calc import add\n\ndef test_old():\n    assert add(1, 1) == 2\n",  # noqa: E501
        },
        "base",
    )
    return r, base


def impl(*pairs: tuple[str, list[str]], extra: list[str] | None = None) -> dict:
    return {
        "ac_tests": [{"ac": ac, "test_ids": ids} for ac, ids in pairs],
        "extra_tests": [{"id": i, "reason": "x"} for i in extra or []],
    }


def test_valid_new_test_passes(repo, cfg):
    r, base = repo
    head = commit(
        r,
        {
            "calc.py": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n",
            "tests/test_sub.py": "from calc import sub\n\ndef test_sub():\n    assert sub(3, 1) == 2\n",  # noqa: E501
        },
        "head",
    )
    rep = run_gates(cfg, r, base, head, impl(("AC1", ["tests/test_sub.py::test_sub"])))
    assert rep["passed"] is True
    assert rep["valid_tests"] == ["tests/test_sub.py::test_sub"]
    assert rep["passes_on_base"] == [] and rep["critic_needed"] is False


def test_new_test_passing_on_base_is_flagged(repo, cfg):
    r, base = repo
    head = commit(
        r,
        {
            "tests/test_new.py": "from calc import add\n\ndef test_trivial():\n    assert add(1, 2) == 3\n"  # noqa: E501
        },
        "head",
    )
    tid = "tests/test_new.py::test_trivial"
    rep = run_gates(cfg, r, base, head, impl(("AC1", [tid])))
    assert rep["passes_on_base"] == [tid]
    assert rep["critic_needed"] is True
    assert rep["missing_acs"] == ["AC1"]  # not a valid test, so the criterion is uncovered


def test_new_test_failing_on_head_fails_gate(repo, cfg):
    r, base = repo
    head = commit(
        r,
        {
            "tests/test_bad.py": "from calc import add\n\ndef test_bad():\n    assert add(1, 2) == 99\n"  # noqa: E501
        },
        "head",
    )
    tid = "tests/test_bad.py::test_bad"
    rep = run_gates(cfg, r, base, head, impl(("AC1", [tid])))
    assert rep["fails_on_head"] == [tid]
    assert rep["passed"] is False


def test_criterion_without_valid_test_is_missing(repo, cfg):
    r, base = repo
    head = commit(
        r,
        {
            "calc.py": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n",
            "tests/test_sub.py": "from calc import sub\n\ndef test_sub():\n    assert sub(3, 1) == 2\n",  # noqa: E501
        },
        "head",
    )
    rep = run_gates(cfg, r, base, head, impl(("AC1", ["tests/test_sub.py::test_sub"]), ("AC2", [])))
    assert rep["missing_acs"] == ["AC2"]
    assert rep["passed"] is False


def test_breaking_existing_test_fails_pass_to_pass(repo, cfg):
    r, base = repo
    head = commit(
        r,
        {
            "calc.py": "def add(a, b):\n    return a - b\n\ndef sub(a, b):\n    return a - b\n",
            "tests/test_sub.py": "from calc import sub\n\ndef test_sub():\n    assert sub(3, 1) == 2\n",  # noqa: E501
        },
        "head",
    )
    rep = run_gates(cfg, r, base, head, impl(("AC1", ["tests/test_sub.py::test_sub"])))
    assert rep["pass_to_pass"]["passed"] is False
    assert rep["passed"] is False


def test_over_budget_and_unmapped(repo, cfg):
    r, base = repo
    body = "from calc import sub\n\n" + "".join(
        f"def test_s{i}():\n    assert sub({i + 2}, 1) == {i + 1}\n\n" for i in range(4)
    )
    body += "def test_stray():\n    assert sub(5, 1) == 4\n"
    head = commit(
        r,
        {
            "calc.py": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n",
            "tests/test_sub.py": body,
        },
        "head",
    )
    ids = [f"tests/test_sub.py::test_s{i}" for i in range(4)]
    rep = run_gates(cfg, r, base, head, impl(("AC1", ids)))
    assert rep["over_budget"] == [{"ac": "AC1", "valid_tests": 4, "max": 3}]
    assert rep["unmapped"] == ["tests/test_sub.py::test_stray"]
    assert rep["critic_needed"] is True
    assert rep["passed"] is True  # budget issues go to the critic, not a failure


def test_existing_test_modified_sets_flag(repo, cfg):
    r, base = repo
    head = commit(
        r,
        {
            "tests/test_old.py": "from calc import add\n\ndef test_old():\n    assert add(2, 2) == 4\n"  # noqa: E501
        },
        "head",
    )
    rep = run_gates(cfg, r, base, head, impl())
    assert rep["existing_tests_touched"] is True


def test_worktrees_are_cleaned_up(repo, cfg):
    r, base = repo
    head = commit(r, {"README.md": "x\n"}, "head")
    run_gates(cfg, r, base, head, impl())
    assert "worktree" not in git(r, "worktree", "list").replace(str(r), "").replace("main", "")
    assert len(git(r, "worktree", "list").splitlines()) == 1
