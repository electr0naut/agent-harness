"""D10: the hidden acceptance suite and its never-regress rule."""

import json
import subprocess
import sys

import pytest

from harness import HarnessError, acceptance, score, trusted

PY = sys.executable
CFG = {
    "review": {"prove_cmd": f"{PY} -m pytest -q {{{{id}}}} --junitxml={{xml}} -p no:cacheprovider"}
}


def g(repo, *a):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.i", *a],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


@pytest.fixture
def world(tmp_path, monkeypatch):
    # these tests are about the history rules: the scoring itself is stubbed with a host command
    # (D20's isolated scoring has its own tests)
    kit_dir = tmp_path / "kit"
    monkeypatch.setattr(
        acceptance.isolated,
        "score",
        lambda cfg, repo, hidden, root=None: score.score(cfg, repo, hidden, kit_dir, root),
    )
    repo = tmp_path / "r"
    repo.mkdir()
    g(repo, "init", "-q", "-b", "main")
    (repo / "m.py").write_text("def two():\n    return 2\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_base.py").write_text("def test_base():\n    assert True\n")
    g(repo, "add", "-A")
    g(repo, "commit", "-qm", "base")
    kit, root = tmp_path / "kit", tmp_path / "t"
    trusted.init_or_sync(repo, kit / "work", root)
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "test_two.py").write_text(
        "from m import two\n\ndef test_two():\n    assert two() == 2\n"
    )
    (hidden / "test_later.py").write_text(
        "from later import f\n\ndef test_f():\n    assert f() == 1\n"
    )
    return repo, kit, root, hidden, tmp_path / "state" / "history.json"


def advance(repo, kit, root, text):
    (repo / "m.py").write_text(text)
    g(repo, "commit", "-qam", "next")
    # the trusted main moves only by approval; the test moves it directly on the host repo
    tr = root / "r.git"
    g(tr, "fetch", "-q", str(repo), "+refs/heads/main:refs/heads/main")


def test_first_run_reports_per_file_results_and_no_regression(world):
    repo, kit, root, hidden, hist = world
    s = acceptance.run(CFG, repo, hidden, hist, "T-1", kit, root)
    by = {f["file"]: f for f in s["files"]}
    assert by["test_two.py"]["passed"] == 1 and by["test_later.py"]["passed"] == 0
    assert by["test_later.py"]["import_error"] is True  # a feature not built yet: fine
    assert s["regressions"] == [] and s["passed"] == 1 and s["total"] == 2
    assert json.loads(hist.read_text())["passed"] == ["tests/test_two.py::test_two"]


def test_a_parametrised_file_counts_every_result_in_its_total(world):
    repo, kit, root, hidden, hist = world
    (hidden / "test_two.py").write_text(
        "import pytest\nfrom m import two\n\n\n@pytest.mark.parametrize('n', [1, 2, 3])\n"
        "def test_two(n):\n    assert two() == 2\n"
    )
    s = acceptance.run(CFG, repo, hidden, hist, "T-1", kit, root)
    by = {f["file"]: f for f in s["files"]}
    assert by["test_two.py"]["passed"] == 3 and by["test_two.py"]["total"] == 3
    assert s["passed"] == 3 and s["total"] == 4


def test_a_test_that_passed_and_now_fails_is_a_regression_and_stays_flagged(world):
    repo, kit, root, hidden, hist = world
    acceptance.run(CFG, repo, hidden, hist, "T-1", kit, root)
    advance(repo, kit, root, "def two():\n    return 3\n")
    s = acceptance.run(CFG, repo, hidden, hist, "T-2", kit, root)
    assert s["regressions"] == ["tests/test_two.py::test_two"]
    again = acceptance.run(CFG, repo, hidden, hist, "T-3", kit, root)
    assert again["regressions"] == ["tests/test_two.py::test_two"]  # still flagged until it passes
    advance(repo, kit, root, "def two():\n    return 2\n")
    assert acceptance.run(CFG, repo, hidden, hist, "T-4", kit, root)["regressions"] == []
    assert "REGRESSIONS" in acceptance.markdown(s) and "No regressions" in acceptance.markdown(
        acceptance.run(CFG, repo, hidden, hist, "T-5", kit, root)
    )


def test_a_test_that_disappears_counts_as_a_regression(world):
    repo, kit, root, hidden, hist = world
    acceptance.run(CFG, repo, hidden, hist, "T-1", kit, root)
    (hidden / "test_two.py").write_text("def test_other():\n    assert True\n")
    s = acceptance.run(CFG, repo, hidden, hist, "T-2", kit, root)
    assert s["regressions"] == ["tests/test_two.py::test_two"]


def test_a_corrupt_history_fails_closed(world):
    repo, kit, root, hidden, hist = world
    hist.parent.mkdir(parents=True)
    hist.write_text("{not json")
    with pytest.raises(HarnessError):
        acceptance.run(CFG, repo, hidden, hist, "T-1", kit, root)
    hist.write_text(json.dumps({"passed": "x"}))
    with pytest.raises(HarnessError):
        acceptance.run(CFG, repo, hidden, hist, "T-1", kit, root)


def test_an_empty_hidden_folder_is_an_error_not_a_pass(world, tmp_path):
    repo, kit, root, _, hist = world
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(HarnessError):
        acceptance.run(CFG, repo, empty, hist, "T-1", kit, root)
