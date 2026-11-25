"""D1: one bounded fix pass, with a fake board that remembers cards, links and statuses."""

import json
from pathlib import Path

import pytest
from test_reviewer import (  # noqa: F401 (world is a fixture)
    FINDING,
    STUB,
    fake_claude,
    world,
)

from harness import HarnessError, fixloop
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
            gate_runner(world, b), "PRC-1", gid, "gates", {"failing": {}}, world[1]
        )
    assert len(fixloop.read_ledger()) == 1 and len(b.cards) == before


def test_disabled_or_gateway_gatekeeper_blocks_as_today(world):
    b = Board()
    assert run_gatekeeper_once(gate_runner(world, b)) == f"blocked {b.old['gatekeeper']}"
    assert fixloop.read_ledger() == [] and len(b.cards) == 4
    enable(world[3], host=False)  # a model-run gatekeeper cannot be trusted with the retry gates
    b = Board()
    r = gate_runner(world, b)
    r.cfg["gatekeeper"] = {"host": False}
    assert not fixloop.request_fix(r, "PRC-1", b.old["gatekeeper"], "gates", {}, world[1])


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
        fixloop.request_fix(r, "PRC-1", b.old["gatekeeper"], "gates", {"failing": {}}, world[1])
    assert len(fixloop.read_ledger()) == 1
    assert not fixloop.request_fix(r, "PRC-1", b.old["gatekeeper"], "gates", {}, world[1])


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


def test_a_pass_after_the_retry_completes_the_ticket_and_moves_main(world):
    enable(world[3])
    kit, repo, run, cfg = world
    b = Board()
    b.cards[b.old["reviewer"]]["status"] = "ready"
    r = review_runner(world, [FINDING], fake_claude(), b)
    assert r.run_once().startswith("fix requested")
    # the retry: the implementer fixed the branch, the new reviewer card finds nothing
    new_rev = next(i for i, c in b.cards.items() if c["title"] == "PRC-1 · reviewer (fix 1)")
    b.cards[new_rev]["status"] = "ready"
    r2 = review_runner(world, [], fake_claude(), b)
    assert r2.run_once() == f"completed {new_rev}"
    assert b.cards[new_rev]["status"] == "done"
    assert len(fixloop.read_ledger()) == 1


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
    assert fixloop.request_fix(r, "PRC-1", b.old["gatekeeper"], "gates", {"failing": {}}, world[1])
    assert b.cards[b.old["gatekeeper"]]["status"] == "archived" and len(fixloop.read_ledger()) == 1
