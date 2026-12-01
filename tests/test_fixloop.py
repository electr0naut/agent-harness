"""D1: one bounded fix pass, with a fake board that remembers cards, links and statuses."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_reviewer import (  # noqa: F401 (world is a fixture)
    FINDING,
    STUB,
    fake_claude,
    world,
)

from harness import HarnessError, fixloop, reviewer
from harness.gatekeeper import run_gatekeeper_once
from harness.reviewer import Runner

PY = __import__("sys").executable


class Board:
    """list/create/link/unlink/block/archive/claim/complete on a dict of cards."""

    def __init__(self, key="PRC-1"):
        self.cards, self.calls, self.n = {}, [], 0
        self.links: set[tuple[str, str]] = set()
        for stage in ("implementer", "gatekeeper", "reviewer", "scribe"):
            self.add(f"{key} · {stage}", stage, "done" if stage == "implementer" else "ready")
        self.old = {c["title"].split(" · ")[1]: i for i, c in self.cards.items()}
        self.links.add((self.old["reviewer"], self.old["scribe"]))

    def add(self, title, assignee, status="todo"):
        self.n += 1
        cid = f"t_{self.n}"
        self.cards[cid] = {"id": cid, "title": title, "assignee": assignee, "status": status}
        return cid

    def __call__(self, args):
        self.calls.append(args)
        cmd = args[0]
        if cmd == "list":
            out = [c for c in self.cards.values() if c["status"] != "archived"]
            if "--assignee" in args:
                want = args[args.index("--assignee") + 1]
                out = [c for c in out if c["assignee"] == want]
            if "--status" in args:
                want = args[args.index("--status") + 1]
                out = [c for c in out if c["status"] == want]
            return json.dumps(out)
        if cmd == "create":
            assignee = args[args.index("--assignee") + 1]
            cid = self.add(args[1], assignee)
            for i, a in enumerate(args):
                if a == "--parent":
                    self.links.add((args[i + 1], cid))
            return json.dumps({"id": cid})
        if cmd == "link":
            self.links.add((args[1], args[2]))
        elif cmd == "unlink":
            self.links.discard((args[1], args[2]))
        elif cmd in ("block", "archive", "complete", "claim"):
            self.cards[args[1]]["status"] = {
                "block": "blocked", "archive": "archived", "complete": "done", "claim": "running"
            }[cmd]  # fmt: skip
        return ""

    def parents(self, cid):
        return {p for p, c in self.links if c == cid}


def enable(cfg, host=True, **extra):
    cfg["fixloop"] = {"enabled": True, **extra}
    cfg["gatekeeper"] = {"host": host}


@pytest.fixture(autouse=True)
def ledger_root(tmp_path, monkeypatch):
    monkeypatch.setattr(fixloop, "TRUSTED_ROOT", tmp_path / "state" / "trusted")


def gate_runner(world, board, code=1):
    kit, repo, run, cfg = world
    (kit / "stub.py").write_text(STUB)
    cfg["gates"] = {"gates_cmd": f"{PY} {kit}/stub.py {{report}} {code}", "cmd_timeout_s": 30}
    (run / "implement.json").write_text("{}")
    return Runner(cfg, board, lambda p: "", lambda *a: ({}, 0.0), repo, kit, kit.parent / "trusted")


def test_gate_failure_sends_one_fix_pass_to_the_implementer(world):
    enable(world[3])
    b = Board()
    r = gate_runner(world, b)
    assert run_gatekeeper_once(r) == f"fix requested for {b.old['gatekeeper']}"
    titles = {c["title"]: c for c in b.cards.values()}
    impl = titles["PRC-1 · implementer (fix 1)"]
    gate = titles["PRC-1 · gatekeeper (fix 1)"]
    rev = titles["PRC-1 · reviewer (fix 1)"]
    assert b.parents(impl["id"]) == {b.old["implementer"]}  # same ticket, after the first attempt
    assert b.parents(gate["id"]) == {impl["id"]} and b.parents(rev["id"]) == {gate["id"]}
    assert b.parents(b.old["scribe"]) == {rev["id"]}  # scribe waits for the retry's review
    assert b.cards[b.old["gatekeeper"]]["status"] == "archived"
    assert b.cards[b.old["reviewer"]]["status"] == "archived"  # would never have run
    run = world[2]
    fix = json.loads((run / "fix-1.json").read_text())
    assert fix["trigger"] == "gates" and fix["feedback"]["failing"]["missing_acs"] == ["AC9"]
    assert (run / "gates-1.json").exists() and not (run / "gates.json").exists()
    body = (world[0] / "work" / "cards" / "PRC-1" / "implementer-fix1.md").read_text()
    assert "harness/PRC-1" in body and "fix-1.json" in body and "never change `main`" in body
    ledger = fixloop.read_ledger()
    assert len(ledger) == 1 and ledger[0]["key"] == "PRC-1" and ledger[0]["trigger"] == "gates"
    assert ledger[0]["cards"]["reviewer"] == rev["id"]


def test_second_gate_failure_blocks_and_there_is_never_a_third_pass(world):
    enable(world[3])
    b = Board()
    assert run_gatekeeper_once(gate_runner(world, b)).startswith("fix requested")
    # the retry's gatekeeper card fails too: blocked as today, no new cards
    gid = next(i for i, c in b.cards.items() if c["title"] == "PRC-1 · gatekeeper (fix 1)")
    b.cards[gid]["status"] = "ready"
    before = len(b.cards)
    assert run_gatekeeper_once(gate_runner(world, b)) == f"blocked {gid}"
    assert b.cards[gid]["status"] == "blocked" and len(b.cards) == before
    for _ in range(3):  # asking again never creates a third attempt
        assert not fixloop.request_fix(
            gate_runner(world, b),
            "PRC-1", gid, "gates", {"failing": {}}, world[1],
            base=fixloop.read_ledger()[0]["base"],
        )  # fmt: skip
    assert len(fixloop.read_ledger()) == 1 and len(b.cards) == before


def test_disabled_or_gateway_gatekeeper_blocks_as_today(world):
    b = Board()
    assert run_gatekeeper_once(gate_runner(world, b)) == f"blocked {b.old['gatekeeper']}"
    assert fixloop.read_ledger() == [] and len(b.cards) == 4
    enable(world[3], host=False)  # a model-run gatekeeper cannot be trusted with the retry gates
    b = Board()
    r = gate_runner(world, b)
    r.cfg["gatekeeper"] = {"host": False}
    assert not fixloop.request_fix(r, "PRC-1", b.old["gatekeeper"], "gates", {}, world[1], base="")


def test_the_ledger_is_outside_anything_the_container_can_write(world, tmp_path):
    assert fixloop.ledger_path() == tmp_path / "state" / "fix-ledger.json"
    assert world[0] not in fixloop.ledger_path().parents


def test_a_crash_while_creating_cards_still_uses_up_the_pass(world):
    enable(world[3])
    b = Board()
    r = gate_runner(world, b)

    def boom(args):
        if args[0] == "create":
            raise RuntimeError("board down")
        return b(args)

    r.kanban = boom
    with pytest.raises(RuntimeError):
        fixloop.request_fix(
            r, "PRC-1", b.old["gatekeeper"], "gates", {"failing": {}}, world[1], base=""
        )
    assert len(fixloop.read_ledger()) == 1
    assert not fixloop.request_fix(r, "PRC-1", b.old["gatekeeper"], "gates", {}, world[1], base="")


# ---- review side ----


def review_runner(world, findings, claude, board):
    kit, repo, run, cfg = world
    find = lambda prompt: json.dumps({"findings": findings})  # noqa: E731
    return Runner(cfg, board, find, claude, repo, kit, kit.parent / "trusted")


def test_proven_finding_sends_one_fix_pass_with_the_failing_proof_test(world):
    enable(world[3])
    b = Board()
    b.cards[b.old["reviewer"]]["status"] = "ready"
    b.cards[b.old["gatekeeper"]]["status"] = "done"
    r = review_runner(world, [FINDING], fake_claude(), b)
    assert r.run_once() == f"fix requested for {b.old['reviewer']}"
    fix = json.loads((world[2] / "fix-1.json").read_text())
    proven = fix["feedback"]["proven"][0]
    assert proven["finding"]["id"] == "F1"
    assert proven["proof_test"]["test_file"] == "tests/test_proof.py"
    assert "assert False" in proven["proof_test"]["test_source"]
    assert (world[2] / "review-1.json").exists()
    assert fixloop.read_ledger()[0]["trigger"] == "review"
    assert b.cards[b.old["gatekeeper"]]["status"] == "done"  # the first gates result stays
    new_rev = next(i for i, c in b.cards.items() if c["title"] == "PRC-1 · reviewer (fix 1)")
    assert b.parents(b.old["scribe"]) == {new_rev}


def test_unproven_findings_block_without_a_retry(world):
    enable(world[3])
    b = Board()
    b.cards[b.old["reviewer"]]["status"] = "ready"
    body = "def test_half():\n    raise ValueError('setup broke')\n"  # an error, not an assertion
    r = review_runner(world, [FINDING], fake_claude(body=body), b)
    assert r.run_once() == f"blocked {b.old['reviewer']}"
    review = json.loads((world[2] / "review.json").read_text())
    assert review["decision"]["blocking"] == [] and review["decision"]["blocking_unproven"] == [
        "F1"
    ]
    assert fixloop.read_ledger() == [] and len(b.cards) == 4 and b.parents(b.old["scribe"])


PROOF_BODY = "from calc import half\n\n\ndef test_half():\n    assert half(3) == 1\n"


def first_pass(world, board, body=PROOF_BODY):
    """A proven finding (half(3) must be 1) sends one fix pass; returns the retry reviewer card."""
    enable(world[3])
    board.cards[board.old["reviewer"]]["status"] = "ready"
    r = review_runner(world, [FINDING], fake_claude(body=body), board)
    assert r.run_once().startswith("fix requested")
    new_rev = next(i for i, c in board.cards.items() if c["title"] == "PRC-1 · reviewer (fix 1)")
    board.cards[new_rev]["status"] = "ready"
    return new_rev


def fix_branch(world, code):
    """What the implementer's fix pass does: a new commit on harness/PRC-1."""
    from test_reviewer import git

    repo = world[1]
    git(repo, "checkout", "-q", "harness/PRC-1")
    (repo / "calc.py").write_text(code)
    git(repo, "commit", "-qam", "fix")
    git(repo, "checkout", "-q", "--detach")


FIXED = "def div(a, b):\n    return a / b\n\ndef half(a):\n    return a // 2\n"


def test_a_pass_after_the_retry_completes_the_ticket_and_moves_main(world):
    b = Board()
    new_rev = first_pass(world, b)
    fix_branch(world, FIXED)  # the stored proof now passes
    r2 = review_runner(world, [], fake_claude(), b)  # and the fresh finder finds nothing
    assert r2.run_once() == f"completed {new_rev}"
    assert b.cards[new_rev]["status"] == "done" and len(fixloop.read_ledger()) == 1


def test_a_stored_proof_that_still_fails_blocks_even_when_the_finder_finds_nothing(world):
    b = Board()
    new_rev = first_pass(world, b)
    # the implementer changed nothing that matters; the (non-deterministic) finder misses the bug
    fix_branch(world, "def div(a, b):\n    return a / b\n\ndef half(a):\n    return a / 2  # ok\n")
    out = review_runner(world, [], fake_claude(), b).run_once()
    assert out == f"blocked {new_rev}"
    blk = [c for c in b.calls if c[0] == "block" and c[1] == new_rev][-1]
    assert "needs_input" in blk and "still fails" in blk[-1]
    assert len(fixloop.read_ledger()) == 1 and "complete" not in [c[0] for c in b.calls[-5:]]


def test_a_stored_proof_that_errors_blocks(world):
    b = Board()
    new_rev = first_pass(world, b)
    fix_branch(world, "def div(a, b):\n    return a / b\n")  # half is gone: the proof cannot run
    out = review_runner(world, [], fake_claude(), b).run_once()
    assert out == f"blocked {new_rev}"
    blk = [c for c in b.calls if c[0] == "block" and c[1] == new_rev][-1]
    assert "could not be run" in blk[-1]


def test_proofs_come_from_host_state_not_from_the_run_folder(world):
    b = Board()
    new_rev = first_pass(world, b)
    (world[2] / "fix-1.json").write_text('{"feedback": {"proven": []}}')  # the container edits it
    for f in (world[2]).glob("fix-*.json"):
        f.write_text("{}")
    fix_branch(world, "def div(a, b):\n    return a / b\n\ndef half(a):\n    return a / 2  # x\n")
    assert review_runner(world, [], fake_claude(), b).run_once() == f"blocked {new_rev}"
    stored = list(fixloop.proofs_dir("PRC-1", 1).glob("*.json"))
    assert len(stored) == 1 and "half(3) == 1" in json.loads(stored[0].read_text())["test_source"]
    assert world[0] not in fixloop.proofs_dir("PRC-1", 1).parents


def test_missing_stored_proofs_block_the_retry(world):
    import shutil

    b = Board()
    new_rev = first_pass(world, b)
    shutil.rmtree(fixloop.proofs_dir("PRC-1", 1))
    fix_branch(world, FIXED)
    assert review_runner(world, [], fake_claude(), b).run_once() == f"blocked {new_rev}"


def test_mixed_proven_and_unproven_findings_block_without_a_retry(world, monkeypatch):
    enable(world[3])
    b = Board()
    b.cards[b.old["reviewer"]]["status"] = "ready"
    real = reviewer.decide

    def mixed(*a, **kw):
        d = real(*a, **kw)
        return {**d, "blocking": ["F1"], "blocking_unproven": ["F2"]}

    monkeypatch.setattr(reviewer, "decide", mixed)
    out = review_runner(world, [FINDING], fake_claude(), b).run_once()
    assert out == f"blocked {b.old['reviewer']}"
    assert fixloop.read_ledger() == [] and len(b.cards) == 4


def test_a_corrupt_or_unreadable_ledger_fails_closed_and_is_left_alone(world):
    enable(world[3])
    path = fixloop.ledger_path()
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    b = Board()
    out = run_gatekeeper_once(gate_runner(world, b))
    assert out == f"blocked {b.old['gatekeeper']}" and len(b.cards) == 4  # no pass, no cards
    assert path.read_text() == "{not json"  # never rewritten
    with pytest.raises(HarnessError, match="corrupt"):
        fixloop.read_ledger()
    path.write_text("[]")
    path.chmod(0)
    try:
        if path.read_text:  # root can read a mode-0 file; then there is nothing to test
            try:
                path.read_text()
                return
            except OSError:
                pass
        with pytest.raises(HarnessError, match="unreadable"):
            fixloop.read_ledger()
    finally:
        path.chmod(0o600)


def test_a_second_proven_finding_blocks_as_today(world):
    enable(world[3])
    b = Board()
    b.cards[b.old["reviewer"]]["status"] = "ready"
    assert review_runner(world, [FINDING], fake_claude(), b).run_once().startswith("fix requested")
    new_rev = next(i for i, c in b.cards.items() if c["title"] == "PRC-1 · reviewer (fix 1)")
    b.cards[new_rev]["status"] = "ready"
    n_cards = len(b.cards)
    out = review_runner(world, [FINDING], fake_claude(), b).run_once()
    assert out == f"blocked {new_rev}" and b.cards[new_rev]["status"] == "blocked"
    assert len(b.cards) == n_cards and len(fixloop.read_ledger()) == 1


def test_feedback_is_clipped_not_unbounded(world):
    big = {"failing": {"x": "y" * 50000}}
    assert fixloop._clip(big)["truncated"] is True
    assert len(fixloop._clip(big)["text"]) <= fixloop.MAX_FEEDBACK_CHARS
    assert Path(fixloop.__file__).name == "fixloop.py"


def test_a_card_that_cannot_be_blocked_does_not_undo_the_pass(world):
    enable(world[3])
    b = Board()
    r = gate_runner(world, b)

    def strict(args):
        if args[0] == "block":
            raise HarnessError("cannot block")
        return b(args)

    r.kanban = strict
    assert fixloop.request_fix(
        r, "PRC-1", b.old["gatekeeper"], "gates", {"failing": {}}, world[1], base=""
    )
    assert b.cards[b.old["gatekeeper"]]["status"] == "archived" and len(fixloop.read_ledger()) == 1


def test_stored_proof_is_written_without_following_a_symlinked_directory(
    world, tmp_path, monkeypatch
):
    from test_reviewer import git

    b = Board()
    new_rev = first_pass(world, b)
    outside = tmp_path / "outside"
    outside.mkdir()
    repo = world[1]
    git(repo, "checkout", "-q", "harness/PRC-1")
    (repo / "tests").symlink_to(outside)  # the worker swaps tests/ for a link out of the worktree
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "link")
    git(repo, "checkout", "-q", "--detach")
    # the path check passed before the swap: only the nofollow write stands in the way
    monkeypatch.setattr(reviewer, "safe_rel_path", lambda root, rel, globs: root / rel)
    out = review_runner(world, [], fake_claude(), b).run_once()
    assert out == f"blocked {new_rev}"
    blk = [c for c in b.calls if c[0] == "block" and c[1] == new_rev][-1]
    assert "needs_input" in blk and "could not write it safely" in blk[-1]
    assert list(outside.iterdir()) == []  # nothing was written through the link


def test_write_nofollow_refuses_symlinks_in_the_path_and_as_the_file(tmp_path):
    root, other = tmp_path / "root", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    reviewer.write_nofollow(root, "tests/test_a.py", "x")
    assert (root / "tests" / "test_a.py").read_text() == "x"
    (root / "d").symlink_to(other)
    with pytest.raises(OSError):
        reviewer.write_nofollow(root, "d/test_b.py", "y")
    (root / "tests" / "link.py").symlink_to(other / "t.py")
    with pytest.raises(OSError):
        reviewer.write_nofollow(root, "tests/link.py", "z")
    assert list(other.iterdir()) == []


def test_a_proven_finding_without_a_proof_source_refuses_the_pass_and_keeps_it(world):
    enable(world[3])
    b = Board()
    b.cards[b.old["reviewer"]]["status"] = "ready"
    r = review_runner(world, [], fake_claude(), b)
    bad = {
        "proven": [
            {
                "finding": {"id": "F1"},
                "proof_test": {
                    "test_file": "tests/t.py",
                    "test_id": "tests/t.py::t",
                    "test_source": None,
                },
            }
        ]
    }  # noqa: E501
    n_cards = len(b.cards)
    assert not fixloop.request_fix(r, "PRC-1", b.old["reviewer"], "review", bad, world[1], base="")
    assert fixloop.read_ledger() == [] and len(b.cards) == n_cards  # the one pass is not used up
    assert not fixloop.request_fix(
        r, "PRC-1", b.old["reviewer"], "review", {"proven": []}, world[1], base=""
    )
    assert fixloop.read_ledger() == []


# ---- a fix pass may not edit or delete a test that exists on base ----


def two_heads(tmp_path):
    """base with tests/test_old.py; first head adds tests/test_new.py; returns repo and shas."""
    from test_risk import git_repo, head_of

    r, git = git_repo(tmp_path)
    (r / "tests").mkdir(exist_ok=True)
    (r / "tests" / "test_old.py").write_text("def test_old():\n    assert True\n")
    git("add", "-A")
    git("commit", "-q", "-m", "base tests")
    base = head_of(r)
    (r / "tests" / "test_new.py").write_text("def test_new():\n    assert True\n")
    git("add", "-A")
    git("commit", "-q", "-m", "first attempt")
    return r, git, base, head_of(r)


def test_a_fix_pass_that_deletes_or_edits_a_base_test_is_detected(tmp_path):
    from test_risk import head_of

    r, git, base, first = two_heads(tmp_path)
    (r / "tests" / "test_old.py").unlink()  # the cheapest way to make a failing check green
    git("add", "-A")
    git("commit", "-q", "-m", "fix")
    assert fixloop.base_tests_changed(r, base, first, head_of(r), ["tests/*"]) == [
        "tests/test_old.py"
    ]
    git("checkout", "-q", first)
    (r / "tests" / "test_old.py").write_text("def test_old():\n    assert 1 == 1\n")  # an edit
    git("commit", "-qam", "edit")
    assert fixloop.base_tests_changed(r, base, first, head_of(r), ["tests/*"]) == [
        "tests/test_old.py"
    ]


def test_a_fix_pass_may_add_tests_after_the_end_of_a_base_test_file(tmp_path):
    from test_risk import head_of

    r, git, base, first = two_heads(tmp_path)
    old = r / "tests" / "test_old.py"
    old.write_text(old.read_text() + "\n\ndef test_more():\n    assert True\n")
    git("commit", "-qam", "fix")
    assert fixloop.base_tests_changed(r, base, first, head_of(r), ["tests/*"]) == []


def test_a_fix_pass_that_adds_a_line_inside_a_base_test_is_detected(tmp_path):
    from test_risk import head_of

    r, git, base, first = two_heads(tmp_path)
    old = r / "tests" / "test_old.py"
    old.write_text("def test_old():\n    return\n    assert True\n")  # nothing removed, test off
    git("commit", "-qam", "fix")
    assert fixloop.base_tests_changed(r, base, first, head_of(r), ["tests/*"]) == [
        "tests/test_old.py"
    ]
    git("checkout", "-q", first)
    old.write_text(
        "import pytest\ndef test_old():\n    assert True\n"
    )  # a line before the old text
    git("commit", "-qam", "top")
    assert fixloop.base_tests_changed(r, base, first, head_of(r), ["tests/*"]) == [
        "tests/test_old.py"
    ]


def test_a_fix_pass_may_fix_a_test_the_first_attempt_added(tmp_path):
    from test_risk import head_of

    r, git, base, first = two_heads(tmp_path)
    (r / "tests" / "test_new.py").write_text("def test_new():\n    assert 2 == 2\n")
    (r / "src.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "fix")
    assert fixloop.base_tests_changed(r, base, first, head_of(r), ["tests/*"]) == []
    (r / "tests" / "test_new.py").unlink()  # even deleting the ticket's own new test is fine
    git("add", "-A")
    git("commit", "-q", "-m", "drop")
    assert fixloop.base_tests_changed(r, base, first, head_of(r), ["tests/*"]) == []


def run_pass_gate(world, monkeypatch, touched, with_ledger=True):
    """A gates PASS on a ticket that has used its fix pass; `touched` is what the helper reports."""
    enable(world[3])
    b = Board()
    if with_ledger:
        fixloop.write_ledger([{"key": "PRC-1", "retry": 1, "trigger": "gates", "head": "f" * 40}])
    r = gate_runner(world, b, code=0)
    seen = []
    monkeypatch.setattr(fixloop, "base_tests_changed", lambda *a, **k: (seen.append(a), touched)[1])
    return run_gatekeeper_once(r), b, seen


def test_a_passing_retry_that_touched_base_tests_blocks_for_a_human(world, monkeypatch):
    out, b, seen = run_pass_gate(world, monkeypatch, ["tests/test_marker.py"])
    gid = b.old["gatekeeper"]
    assert out == f"blocked {gid}" and b.cards[gid]["status"] == "blocked"
    blk = [c for c in b.calls if c[0] == "block"][-1]
    assert (
        "needs_input" in blk
        and "tests/test_marker.py" in blk[-1]
        and "a person must decide" in blk[-1]
    )
    assert not [c for c in b.calls if c[0] == "complete"]  # it never reaches the review
    assert seen[0][2] == "f" * 40  # compared with the first attempt's head


def test_a_passing_retry_that_touched_no_base_test_completes(world, monkeypatch):
    out, b, _ = run_pass_gate(world, monkeypatch, [])
    assert out == f"completed {b.old['gatekeeper']}"


def test_a_first_pass_is_not_blocked_by_the_fix_pass_rule(world, monkeypatch):
    out, b, seen = run_pass_gate(world, monkeypatch, ["tests/test_marker.py"], with_ledger=False)
    assert out == f"completed {b.old['gatekeeper']}" and seen == []  # no ledger entry: not a retry


def test_an_unreadable_ledger_blocks_a_passing_gate(world, monkeypatch):
    enable(world[3])
    path = fixloop.ledger_path()
    path.parent.mkdir(parents=True)
    path.write_text("{oops")
    b = Board()
    out = run_gatekeeper_once(gate_runner(world, b, code=0))
    assert out == f"blocked {b.old['gatekeeper']}"
    assert "corrupt" in [c for c in b.calls if c[0] == "block"][-1][-1]


# ---- D7: the budget is per kind and per attempt ----


def base_of(world):
    return (world[2] / "base.txt").read_text().strip()


def ledger_entry(key="PRC-1", trigger="gates", base="b" * 40, **kw):
    return {"key": key, "retry": 1, "trigger": trigger, "base": base, "head": "f" * 40, **kw}


def stage_cards(b, key="PRC-1"):
    return {c["title"]: c["id"] for c in b.cards.values() if c["status"] != "archived"}


def test_a_gate_pass_then_proven_findings_get_a_review_pass(world):
    enable(world[3])
    b = Board()
    assert run_gatekeeper_once(gate_runner(world, b)).startswith("fix requested")  # gate pass
    live = stage_cards(b)
    rev = live["PRC-1 · reviewer (fix 1)"]
    b.cards[rev]["status"] = "ready"  # the retry's gates passed; now its review proves a bug
    r = review_runner(world, [FINDING], fake_claude(body=PROOF_BODY), b)
    # the retry's review (same base) is granted the review-triggered pass
    assert r.run_once() == f"fix requested for {rev}"
    assert [e["trigger"] for e in fixloop.read_ledger()] == ["gates", "review"]
    live = stage_cards(b)
    assert "PRC-1 · implementer (fix 2)" in live and "PRC-1 · reviewer (fix 2)" in live
    assert b.parents(b.old["scribe"]) == {
        live["PRC-1 · reviewer (fix 2)"]
    }  # scribe follows the newest
    impl2 = live["PRC-1 · implementer (fix 2)"]
    assert b.parents(impl2) == {live["PRC-1 · implementer (fix 1)"]}  # chained on the last fix


def test_a_second_review_failure_blocks_and_so_does_a_second_gate_failure(world):
    enable(world[3])
    b = Board()
    base = base_of(world)
    fixloop.write_ledger(
        [
            ledger_entry(trigger="gates", base=base),
            ledger_entry(trigger="review", base=base, retry=2),
        ]
    )
    r = gate_runner(world, b)
    assert not fixloop.request_fix(
        r, "PRC-1", b.old["gatekeeper"], "gates", {"failing": {}}, world[1], base=base
    )
    assert not fixloop.request_fix(
        r, "PRC-1", b.old["gatekeeper"], "review", {"proven": []}, world[1], base=base
    )
    assert len(fixloop.read_ledger()) == 2  # never a third pass, of either kind


def test_there_are_never_three_passes_in_one_attempt(world):
    enable(world[3])
    b = Board()
    base = base_of(world)
    r = gate_runner(world, b)
    assert run_gatekeeper_once(r).startswith("fix requested")
    live = stage_cards(b)
    rev = live["PRC-1 · reviewer (fix 1)"]
    b.cards[rev]["status"] = "ready"
    assert (
        review_runner(world, [FINDING], fake_claude(body=PROOF_BODY), b)
        .run_once()
        .startswith("fix requested")
    )
    for trigger in ("gates", "review", "gates", "review"):
        assert not fixloop.request_fix(
            r,
            "PRC-1",
            stage_cards(b)["PRC-1 · reviewer (fix 2)"],
            trigger,
            {"failing": {}, "proven": [{"finding": {}, "proof_test": {}}]},
            world[1],
            base=base,
        )
    assert len(fixloop.read_ledger()) == 2


def test_a_new_base_gets_a_fresh_budget_and_the_same_base_does_not(world):
    enable(world[3])
    b = Board()
    base = base_of(world)
    fixloop.write_ledger([ledger_entry(trigger="gates", base=base)])
    r = gate_runner(world, b)
    gid = b.old["gatekeeper"]
    assert not fixloop.request_fix(
        r, "PRC-1", gid, "gates", {"failing": {}}, world[1], base=base
    )  # same base
    assert fixloop.request_fix(
        r, "PRC-1", gid, "gates", {"failing": {}}, world[1], base="c" * 40
    )  # new base
    entries = fixloop.read_ledger()
    assert [e["base"] for e in entries] == [base, "c" * 40] and entries[1]["retry"] == 2
    # card numbers keep counting across attempts: a rerun never reuses an old idempotency key
    assert "PRC-1 · implementer (fix 2)" in stage_cards(b)


def test_a_legacy_entry_without_a_base_counts_against_every_base(world):
    enable(world[3])
    b = Board()
    legacy = {"key": "PRC-1", "retry": 1, "trigger": "gates", "head": "f" * 40}  # written before D7
    fixloop.write_ledger([legacy])
    r = gate_runner(world, b)
    gid = b.old["gatekeeper"]
    for base in (base_of(world), "d" * 40, ""):
        assert not fixloop.request_fix(
            r, "PRC-1", gid, "gates", {"failing": {}}, world[1], base=base
        )
    assert (
        fixloop.kind_used("PRC-1", "anything", "gates") == 1
    )  # fails safe: it can only cost budget
    assert fixloop.kind_used("PRC-1", "anything", "review") == 0  # and only for its own kind


def test_stored_proofs_and_the_test_rule_use_this_attempts_entries_only(world):
    base = base_of(world)
    fixloop.write_ledger([
        ledger_entry(trigger="review", base="e" * 40, head="1" * 40),
        ledger_entry(trigger="gates", base=base, head="2" * 40, retry=2),
        ledger_entry(trigger="review", base=base, head="3" * 40, retry=3),
    ])  # fmt: skip
    mine = fixloop.attempt_entries("PRC-1", base)
    assert [e["head"] for e in mine] == ["2" * 40, "3" * 40]  # the old attempt's entry is not ours
    seen = {}

    def spy(tr, b, first_head, head, globs):
        seen["first"] = first_head
        return []

    import harness.fixloop as fl

    orig = fl.base_tests_changed
    fl.base_tests_changed = spy
    try:
        fl.fix_pass_test_violations(SimpleNamespace(cfg={}, tr=None), "PRC-1", base, "9" * 40)
    finally:
        fl.base_tests_changed = orig
    assert seen["first"] == "2" * 40  # compared with the attempt's FIRST head, not the latest


def test_the_ledger_still_fails_closed_for_the_budget_too(world):
    enable(world[3])
    path = fixloop.ledger_path()
    path.parent.mkdir(parents=True)
    path.write_text("[oops")
    b = Board()
    r = gate_runner(world, b)
    assert not fixloop.request_fix(
        r, "PRC-1", b.old["gatekeeper"], "gates", {"failing": {}}, world[1], base="a" * 40
    )
    assert path.read_text() == "[oops" and len(b.cards) == 4


def test_the_config_names_the_per_kind_budget():
    import tomllib

    cfg = tomllib.loads((Path(__file__).parent.parent / "harness.host.toml").read_text())
    assert cfg["fixloop"]["max_per_kind"] == 1 and "max_retries" not in cfg["fixloop"]
    assert fixloop.settings({"fixloop": {"enabled": True, "max_retries": 1}}) == (
        True,
        1,
    )  # old key still read


def test_base_is_a_required_argument_of_request_fix(world):
    import inspect

    p = inspect.signature(fixloop.request_fix).parameters["base"]
    assert p.default is inspect.Parameter.empty and p.kind is inspect.Parameter.KEYWORD_ONLY
    enable(world[3])
    b = Board()
    with pytest.raises(
        TypeError
    ):  # a caller that forgets it fails loudly instead of matching no base
        fixloop.request_fix(
            gate_runner(world, b), "PRC-1", b.old["gatekeeper"], "gates", {}, world[1]
        )


# ---- migrating pre-D7 ledger entries ----


def migration_world(tmp_path):
    """A work repo with a trusted repo, branch harness/K1 forked from main, and its run folder."""
    import subprocess

    from harness import trusted

    kit = tmp_path / "kit"
    repo = kit / "work" / "fixture-repo"
    repo.mkdir(parents=True)

    def git(*a, cwd=repo):
        return subprocess.run(
            ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@e.invalid", *a],
            check=True, capture_output=True, text=True,
        ).stdout.strip()  # fmt: skip

    git("init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    troot = tmp_path / "state" / "trusted"
    trusted.init_or_sync(repo, kit / "work", troot)
    git("checkout", "-q", "-b", "harness/K1")
    (repo / "b.txt").write_text("b")
    git("add", "-A")
    git("commit", "-q", "-m", "first attempt")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "--detach")
    tr = trusted.ensure(repo, troot)
    trusted.fetch_branch(tr, repo, "harness/K1")
    run = kit / "work" / "runs" / "K1"
    run.mkdir(parents=True)
    (run / "base.txt").write_text(base + "\n")
    (run / "repo.txt").write_text(f"{repo}\n")
    entry = {
        "key": "K1",
        "retry": 1,
        "trigger": "gates",
        "head": head,
        "feedback_file": str(run / "fix-1.json"),
    }
    return kit, troot, base, head, entry


def test_a_legacy_entry_gets_the_merge_base_with_the_trusted_main_and_a_backup(tmp_path):
    kit, troot, base, head, entry = migration_world(tmp_path)
    fixloop.write_ledger([entry])
    out = fixloop.migrate_legacy_bases(kit, trusted_root=troot)
    assert out["changed"] == [{"key": "K1", "retry": 1, "base": base}] and out["left_alone"] == []
    assert fixloop.read_ledger()[0]["base"] == base
    bak = fixloop.ledger_path().with_name("fix-ledger.json.bak")
    assert bak.exists() and "base" not in json.loads(bak.read_text())[0]  # the old file, untouched
    # idempotent: a second run changes nothing and writes no second backup
    before = bak.read_text()
    assert fixloop.migrate_legacy_bases(kit, trusted_root=troot)["changed"] == []
    assert bak.read_text() == before


def test_an_entry_that_cannot_be_resolved_is_left_alone(tmp_path):
    kit, troot, base, head, entry = migration_world(tmp_path)
    unknown = {**entry, "key": "K2", "head": "0" * 40}  # not in the trusted repo
    nohead = {k: v for k, v in entry.items() if k != "head"} | {"key": "K3"}
    badrepo = {**entry, "key": "K4"}
    (kit / "work" / "runs" / "K4").mkdir(parents=True)
    (kit / "work" / "runs" / "K4" / "base.txt").write_text(base + "\n")
    (kit / "work" / "runs" / "K4" / "repo.txt").write_text("/home/ubay\n")  # not an allowed repo
    badrepo["feedback_file"] = str(kit / "work" / "runs" / "K4" / "fix-1.json")
    fixloop.write_ledger([unknown, nohead, badrepo])
    out = fixloop.migrate_legacy_bases(kit, trusted_root=troot)
    assert out["changed"] == [] and len(out["left_alone"]) == 3
    assert all(
        "base" not in e for e in fixloop.read_ledger()
    )  # fails safe: they still count everywhere
    assert (
        not fixloop.ledger_path().with_name("fix-ledger.json.bak").exists()
    )  # nothing changed, no backup


def test_entries_that_already_have_a_base_are_not_touched_and_dry_run_writes_nothing(tmp_path):
    kit, troot, base, head, entry = migration_world(tmp_path)
    done = {**entry, "key": "K9", "base": "a" * 40}
    fixloop.write_ledger([done, entry])
    text = fixloop.ledger_path().read_text()
    out = fixloop.migrate_legacy_bases(kit, trusted_root=troot, dry_run=True)
    assert out["dry_run"] and len(out["changed"]) == 1 and fixloop.ledger_path().read_text() == text
    fixloop.migrate_legacy_bases(kit, trusted_root=troot)
    entries = fixloop.read_ledger()
    assert entries[0]["base"] == "a" * 40 and entries[1]["base"] == base


def test_a_corrupt_ledger_stops_the_migration_untouched(tmp_path):
    kit, troot, *_ = migration_world(tmp_path)
    path = fixloop.ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{oops")
    with pytest.raises(HarnessError, match="corrupt"):
        fixloop.migrate_legacy_bases(kit, trusted_root=troot)
    assert path.read_text() == "{oops"


def test_the_migrated_entry_no_longer_counts_against_a_new_base(tmp_path):
    kit, troot, base, head, entry = migration_world(tmp_path)
    fixloop.write_ledger([entry])
    assert fixloop.kind_used("K1", "n" * 40, "gates") == 1  # legacy: counts against every base
    fixloop.migrate_legacy_bases(kit, trusted_root=troot)
    assert fixloop.kind_used("K1", "n" * 40, "gates") == 0  # a rerun on a newer base has its budget
    assert fixloop.kind_used("K1", base, "gates") == 1  # the original attempt still counts
