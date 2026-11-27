# ruff: noqa: F811
"""D13: a person's approval of one fix-pass edit to base tests, recorded in the ledger."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_fixloop import ledger_entry, ledger_root  # noqa: F401 (fixtures)

import harness.fixloop as fl
from harness import HarnessError, fixloop

PY = sys.executable
BASE, FIRST, FIX = "b" * 40, "1" * 40, "7" * 40
EDITED = ["test/framing-f1.test.js", "test/framing.test.js"]


@pytest.fixture
def edits(monkeypatch):
    """The fix pass edited EDITED plus one more file; the git side is stubbed out."""
    monkeypatch.setattr(
        fl, "base_tests_changed", lambda tr, b, first, head, globs: [*EDITED, "test/other.test.js"]
    )


def violations(head=FIX, key="FXL-1B", base=BASE):
    return fixloop.fix_pass_test_violations(SimpleNamespace(cfg={}, tr=None), key, base, head)


def start_attempt():
    fixloop.write_ledger([ledger_entry(key="FXL-1B", trigger="review", base=BASE, head=FIRST)])


def approve(files=None, head=FIX, base=BASE, reason="FXL-1B-review6"):
    return fixloop.record_test_edit_approval(
        "FXL-1B", base, head, files or [EDITED[0], EDITED[1]], reason
    )


def test_the_approved_files_at_the_approved_head_pass(ledger_root, edits):
    start_attempt()
    assert violations() == [*EDITED, "test/other.test.js"]  # blocks before the approval
    approve()
    assert violations() == ["test/other.test.js"]  # only the approved two are let through


def test_the_same_files_at_another_head_block(ledger_root, edits):
    start_attempt()
    approve()
    assert violations(head="8" * 40) == [*EDITED, "test/other.test.js"]


def test_another_file_blocks(ledger_root, edits):
    start_attempt()
    approve(files=[EDITED[0]])
    assert violations() == [EDITED[1], "test/other.test.js"]


def test_another_base_or_key_does_not_match(ledger_root, edits):
    start_attempt()
    approve(base="c" * 40)
    assert violations() == [*EDITED, "test/other.test.js"]
    assert fixloop.approved_test_files("FXL-2B", BASE, FIX) == set()


def test_a_missing_reason_files_or_sha_is_refused(ledger_root):
    for bad in (
        dict(reason=" "),
        dict(files=[]),
        dict(head="abc"),
        dict(base=""),
    ):
        args = dict(files=EDITED, head=FIX, base=BASE, reason="r") | bad
        with pytest.raises(HarnessError):
            fixloop.record_test_edit_approval(
                "FXL-1B", args["base"], args["head"], args["files"], args["reason"]
            )
    assert fixloop.read_ledger() == []  # nothing written


def test_an_approval_is_not_a_pass(ledger_root):
    start_attempt()
    approve()
    assert fixloop.passes_used("FXL-1B") == 1
    assert [e["trigger"] for e in fixloop.attempt_entries("FXL-1B", BASE)] == ["review"]
    assert fixloop.kind_used("FXL-1B", BASE, "review") == 1  # no KeyError on the approval entry


def test_the_tool_writes_the_entry_with_the_trusted_main_as_base(tmp_path):
    root = tmp_path / "state" / "trusted"
    repo = root / "fix-lens.git"
    repo.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "--allow-empty", "-m", "i"],
        check=True,
    )  # fmt: skip
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "main"], capture_output=True, text=True
    ).stdout.strip()
    top = Path(__file__).parent.parent
    env = {"PYTHONPATH": str(top / "src"), "PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"]}

    def run(*a):
        return subprocess.run(
            [PY, str(top / "tools" / "approve_test_edit.py"), *a, "--trusted-root", str(root)],
            capture_output=True, text=True, env=env,
        )  # fmt: skip

    assert run("FXL-1B", "--head", FIX, "--files", *EDITED).returncode != 0  # no --reason
    assert run("FXL-1B", "--head", FIX, "--files", *EDITED, "--reason", " ").returncode == 2
    ok = run("FXL-1B", "--head", FIX, "--files", *EDITED, "--reason", "FXL-1B-review6")
    assert ok.returncode == 0, ok.stderr
    (e,) = json.loads((root.parent / "fix-ledger.json").read_text())
    assert e["approved_test_edit"] is True and e["base"] == sha and e["head"] == FIX
    assert e["files"] == sorted(EDITED) and e["reason"] == "FXL-1B-review6" and e["at"]
