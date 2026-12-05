"""M3 acceptance tests for gates.py (mutation excluded), on throwaway git repos."""

import subprocess
import sys
from pathlib import Path

import pytest

from harness import HarnessError
from harness.gates import main as gates_main
from harness.gates import run_gates as _run_gates

PY = sys.executable


def run_gates(cfg, repo, base, head, implement, acs=None):
    """Criteria default to the ones named in the implement map (or AC1) unless given."""
    names = acs or [e["ac"] for e in implement["ac_tests"]] or ["AC1"]
    return _run_gates(cfg, repo, base, head, implement, names)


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


def test_criterion_left_out_by_implementer_is_missing(repo, cfg):
    r, base = repo
    head = commit(
        r,
        {
            "calc.py": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n",
            "tests/test_sub.py": "from calc import sub\n\ndef test_sub():\n    assert sub(3, 1) == 2\n",  # noqa: E501
        },
        "head",
    )
    only_ac1 = impl(("AC1", ["tests/test_sub.py::test_sub"]))
    rep = run_gates(cfg, r, base, head, only_ac1, acs=["AC1", "AC2"])
    assert rep["missing_acs"] == ["AC2"]
    assert rep["passed"] is False


def test_empty_ac_map_makes_every_criterion_missing(repo, cfg):
    r, base = repo
    head = commit(r, {"README.md": "x\n"}, "head")
    rep = run_gates(cfg, r, base, head, {"ac_tests": [], "extra_tests": []}, acs=["AC1", "AC2"])
    assert rep["missing_acs"] == ["AC1", "AC2"]
    assert rep["passed"] is False


def test_no_criteria_is_an_error(repo, cfg):
    r, base = repo
    head = commit(r, {"README.md": "x\n"}, "head")
    with pytest.raises(HarnessError, match="no acceptance criteria"):
        _run_gates(cfg, r, base, head, impl(), [])


def test_collection_error_on_base_is_an_error_not_no_tests(tmp_path, cfg):
    r = tmp_path / "broken"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    base = commit(
        r,
        {"calc.py": "def add(a, b):\n    return a + b\n", "tests/test_old.py": "def test_old(:\n"},
        "base",
    )
    head = commit(
        r,
        {
            "tests/test_old.py": "from calc import add\n\ndef test_old():\n    assert add(1, 1) == 2\n"  # noqa: E501
        },
        "head",
    )
    with pytest.raises(HarnessError, match=r"collecting tests failed on base"):
        run_gates(cfg, r, base, head, impl(("AC1", ["tests/test_old.py::test_old"])))


def test_collection_error_on_head_is_an_error(repo, cfg):
    r, base = repo
    head = commit(r, {"tests/test_new.py": "def test_x(:\n"}, "head")
    with pytest.raises(HarnessError, match=r"collecting tests failed on head"):
        run_gates(cfg, r, base, head, impl())


def test_cli_exits_2_on_collection_error_and_missing_acs_flag(repo, tmp_path, cfg):
    r, base = repo
    head = commit(r, {"tests/test_new.py": "def test_x(:\n"}, "head")
    toml = tmp_path / "h.toml"
    c = cfg["commands"]
    toml.write_text(
        "[commands]\n"
        + "".join(f"{k} = {v!r}\n".replace("'", '"') for k, v in c.items() if isinstance(v, str))
        + f'test_globs = ["tests/*"]\n[tests]\nmax_per_ac = 3\n[gates]\ncmd_timeout_s = 60\n'  # noqa: F541
    )
    imp = tmp_path / "i.json"
    imp.write_text('{"ac_tests": [], "extra_tests": []}')
    ready = tmp_path / "r.json"
    ready.write_text('{"acceptance_criteria": [{"id": "AC1", "text": "t"}]}')
    base_args = ["--config", str(toml), "--repo", str(r), "--base", base, "--head", head]
    assert gates_main([*base_args, "--implement", str(imp), "--acs", str(ready)]) == 2
    with pytest.raises(SystemExit) as exc:
        gates_main([*base_args, "--implement", str(imp)])
    assert exc.value.code == 2


def test_bare_test_name_resolves_when_it_matches_exactly_one_test(repo, cfg):
    r, base = repo
    head = commit(
        r,
        {
            "calc.py": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n",
            "tests/test_sub.py": "from calc import sub\n\ndef test_sub():\n    assert sub(3, 1) == 2\n",  # noqa: E501
        },
        "head",
    )
    rep = run_gates(cfg, r, base, head, impl(("AC1", ["test_sub"])))
    assert rep["resolved_ids"] == {"test_sub": "tests/test_sub.py::test_sub"}
    assert rep["missing_acs"] == [] and rep["unmapped"] == [] and rep["passed"] is True


def test_partial_file_form_resolves_too(repo, cfg):
    r, base = repo
    head = commit(
        r,
        {
            "calc.py": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n",
            "tests/test_sub.py": "from calc import sub\n\ndef test_sub():\n    assert sub(3, 1) == 2\n",  # noqa: E501
        },
        "head",
    )
    rep = run_gates(cfg, r, base, head, impl(("AC1", ["test_sub.py::test_sub"])))
    assert rep["resolved_ids"] == {"test_sub.py::test_sub": "tests/test_sub.py::test_sub"}
    assert rep["passed"] is True


def test_ambiguous_or_unknown_short_names_stay_strict(repo, cfg):
    r, base = repo
    head = commit(
        r,
        {
            "calc.py": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n",
            "tests/test_a.py": "from calc import sub\n\ndef test_same():\n    assert sub(3, 1) == 2\n",  # noqa: E501
            "tests/test_b.py": "from calc import sub\n\ndef test_same():\n    assert sub(4, 1) == 3\n",  # noqa: E501
        },
        "head",
    )
    rep = run_gates(cfg, r, base, head, impl(("AC1", ["test_same"]), ("AC2", ["test_nope"])))
    assert rep["resolved_ids"] == {}
    assert rep["missing_acs"] == ["AC1", "AC2"] and rep["passed"] is False


def test_branch_stacked_on_another_ticket_fails(repo, cfg):
    r, base = repo
    git(r, "checkout", "-q", "-b", "harness/PRC-3")
    commit(r, {"other.py": "x = 1\n"}, "prc-3 work")
    git(r, "checkout", "-q", "-b", "harness/PRC-5")  # forked from the current HEAD, not main
    head = commit(
        r,
        {"tests/test_new.py": "def test_new():\n    assert True\n"},
        "prc-5 work",
    )
    with pytest.raises(HarnessError, match="stacked on another ticket"):
        run_gates(cfg, r, base, "harness/PRC-5", impl(("AC1", ["tests/test_new.py::test_new"])))
    assert head


def test_branch_from_base_with_own_commits_only_is_accepted(repo, cfg):
    r, base = repo
    git(r, "checkout", "-q", "-b", "harness/PRC-5", base)
    commit(r, {"tests/test_new.py": "def test_new():\n    assert False\n"}, "prc-5 work")
    rep = run_gates(cfg, r, base, "harness/PRC-5", impl(("AC1", ["tests/test_new.py::test_new"])))
    assert "passed" in rep  # no lineage error; the gates themselves judge the test


def test_head_not_descending_from_base_fails(repo, cfg):
    r, base = repo
    git(r, "checkout", "-q", "-b", "harness/PRC-9")
    later = commit(r, {"a.py": "a = 1\n"}, "later")
    git(r, "checkout", "-q", "main")
    with pytest.raises(HarnessError, match="does not descend"):
        run_gates(cfg, r, later, base, impl(("AC1", ["x::y"])))


def test_base_that_is_not_the_trusted_main_fails_closed(repo, cfg, tmp_path):
    r, base = repo
    work = tmp_path / "work"
    work.mkdir()
    cfg["project"] = {"work_dir": str(work)}
    cfg["gates"]["require_trusted_main"] = True
    git(r, "checkout", "-q", "-b", "harness/PRC-5", base)
    commit(r, {"tests/test_new.py": "def test_new():\n    assert True\n"}, "work")
    args = (cfg, r, base, "harness/PRC-5", impl(("AC1", ["tests/test_new.py::test_new"])))
    with pytest.raises(HarnessError, match="is missing"):  # deleting the copy fails, not skips
        run_gates(*args)
    copy = work / "trusted-main" / f"{r.name}.txt"
    copy.parent.mkdir()
    copy.write_text("a" * 40 + "\n")
    with pytest.raises(HarnessError, match="outside the reviewer runner"):
        run_gates(*args)
    copy.write_text(base + "\n")
    assert "passed" in run_gates(*args)
    del cfg["project"]
    with pytest.raises(HarnessError, match="work_dir"):
        run_gates(*args)


def two_repos_one_work_dir(tmp_path):
    """recon-desk and fix-lens, loaded by the host into one work folder (as on the host)."""
    from harness import trusted

    work, root, out = tmp_path / "work", tmp_path / "trusted", {}
    for name in ("recon-desk", "fix-lens"):
        r = tmp_path / name
        r.mkdir()
        git(r, "init", "-q", "-b", "main")
        out[name] = (r, commit(r, {f"{name}.txt": "1\n"}, "base"))
        trusted.init_or_sync(r, work, root)
    cfg = {"project": {"work_dir": str(work)}, "gates": {"require_trusted_main": True}}
    return cfg, work, root, out


def test_approving_one_repository_leaves_anothers_trusted_main_copy_alone(tmp_path):
    from harness import trusted
    from harness.gates import check_trusted_main

    cfg, work, root, repos = two_repos_one_work_dir(tmp_path)
    (rd, rd_base), (fl, fl_base) = repos["recon-desk"], repos["fix-lens"]
    git(fl, "checkout", "-q", "-b", "harness/FXL-70")
    fl_new = commit(fl, {"b.txt": "2\n"}, "FXL-70")
    trusted.approve(fl, work, "FXL-70", fl_base, root)
    trusted.init_or_sync(fl, work, root)  # and fix-lens loaded again
    check_trusted_main(cfg, rd_base, rd)  # recon-desk's early check still reads its own main
    check_trusted_main(cfg, fl_new, fl)
    assert (work / "trusted-main" / "recon-desk.txt").read_text().strip() == rd_base
    assert (work / "trusted-main" / "fix-lens.txt").read_text().strip() == fl_new


def test_a_base_that_is_not_its_own_repositorys_trusted_main_still_fails(tmp_path):
    from harness.gates import check_trusted_main

    cfg, work, _, repos = two_repos_one_work_dir(tmp_path)
    (rd, rd_base), (fl, fl_base) = repos["recon-desk"], repos["fix-lens"]
    with pytest.raises(HarnessError, match="outside the reviewer runner"):
        check_trusted_main(cfg, fl_base, rd)  # another repository's main is not this one's
    with pytest.raises(HarnessError, match="outside the reviewer runner"):
        check_trusted_main(cfg, "a" * 40, rd)
    (work / "trusted-main" / "recon-desk.txt").unlink()
    with pytest.raises(HarnessError, match="is missing"):  # still fails closed
        check_trusted_main(cfg, rd_base, rd)
    check_trusted_main(cfg, fl_base, fl)  # the other repository's copy is untouched


def test_sha_head_with_its_own_branch_name_is_accepted(repo, cfg):
    """The host gatekeeper passes the validated sha as --head and the branch as --branch."""
    r, base = repo
    git(r, "checkout", "-q", "-b", "harness/PRC-5", base)
    head = commit(r, {"tests/test_new.py": "def test_new():\n    assert True\n"}, "prc-5 work")
    sha = git(r, "rev-parse", head).strip()
    impl_map = impl(("AC1", ["tests/test_new.py::test_new"]))
    with pytest.raises(HarnessError, match="stacked on another ticket"):
        run_gates(cfg, r, base, sha, impl_map)  # without the branch name it looks stacked
    rep = _run_gates(cfg, r, base, sha, impl_map, ["AC1"], branch="harness/PRC-5")
    assert "passed" in rep  # no lineage error; the gates themselves judge the test


def test_sha_head_still_fails_when_another_branch_has_the_commits(repo, cfg):
    r, base = repo
    git(r, "checkout", "-q", "-b", "harness/PRC-3", base)
    commit(r, {"other.py": "x = 1\n"}, "prc-3 work")
    git(r, "checkout", "-q", "-b", "harness/PRC-5")
    head = commit(r, {"tests/test_new.py": "def test_new():\n    assert True\n"}, "prc-5 work")
    sha = git(r, "rev-parse", head).strip()
    with pytest.raises(HarnessError, match="stacked on another ticket"):
        _run_gates(cfg, r, base, sha, impl(("AC1", ["x"])), ["AC1"], branch="harness/PRC-5")
