import subprocess
import sys

import pytest

from harness import HarnessError, trusted
from harness.score import parse_junit, score

PY = sys.executable


def g(repo, *a):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.i", *a],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def test_score_runs_hidden_tests_against_the_trusted_main_only(tmp_path):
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
    (repo / "m.py").write_text("def two():\n    return 3\n")  # a worker edits the work repo only
    g(repo, "commit", "-qam", "tamper")
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "test_h.py").write_text(
        "from m import two\n\ndef test_two():\n    assert two() == 2\n"
    )
    cfg = {
        "review": {
            "prove_cmd": f"{PY} -m pytest -q {{{{id}}}} --junitxml={{xml}} -p no:cacheprovider"
        }
    }
    sha, rows, names = score(cfg, repo, hidden, kit, root)
    assert sha == g(root / "r.git", "rev-parse", "main")
    assert dict(rows)["tests/test_h.py::test_two"] == "pass"  # trusted code, not the tampered one
    assert names == {"test_h.py"}


def test_score_refuses_without_prove_cmd(tmp_path):
    with pytest.raises(HarnessError):
        score({}, tmp_path, tmp_path, tmp_path, tmp_path)


def test_parse_junit(tmp_path):
    x = tmp_path / "r.xml"
    x.write_text(
        '<testsuite><testcase classname="tests.test_a" name="t1"/>'
        '<testcase classname="tests.test_a" name="t2"><failure message="m"/></testcase></testsuite>'
    )
    assert parse_junit(x) == [("tests/test_a.py::t1", "pass"), ("tests/test_a.py::t2", "fail")]
