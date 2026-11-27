# ruff: noqa: F811
"""D11: full collection output, a bad card never stops the runner, one key pattern, resets."""

import json
import os
import subprocess
import sys

import pytest
from test_fixloop import (  # noqa: F401 (fixtures)
    Board,
    enable,
    gate_runner,
    ledger_root,
    review_runner,
)
from test_reviewer import FINDING, fake_claude, world  # noqa: F401

from harness import HarnessError, fixloop, keys, loader
from harness.gatekeeper import run_gatekeeper_once
from harness.gates import collect_ids, run_collect

PY = sys.executable
SHA = "a" * 40


# ---- 1. collection keeps the whole output ----


def lister(tmp_path, n, width=120):
    script = tmp_path / "lister.py"
    script.write_text(
        f"for i in range({n}):\n"
        f"    print('test/f%d.test.js > suite > ' % (i // 10) + 'x' * {width} + str(i))\n"
    )
    return f"{PY} {script}"


def test_500_collected_ids_are_all_seen(tmp_path):
    ids = collect_ids(lister(tmp_path, 500), r"^\S+ > .+", tmp_path, 30, "x")
    assert len(ids) == 500  # about 70 KB: the old 4000-character cut kept ~30 of them
    assert ids[0].startswith("test/f0.test.js") and ids[-1].endswith("499")


def test_output_over_the_limit_is_a_harness_error_not_a_short_list(tmp_path):
    cmd = lister(tmp_path, 500)
    with pytest.raises(HarnessError, match="max_collect_bytes"):
        collect_ids(cmd, r"^\S+ > .+", tmp_path, 30, "x", max_bytes=10_000)
    with pytest.raises(HarnessError, match="partial test list"):
        run_collect(cmd, tmp_path, 30, 10_000)


def test_the_limit_comes_from_the_gates_config():
    from harness import gates

    assert gates.DEFAULT_MAX_COLLECT_BYTES == 5_000_000
    for name in ("harness.toml", "harness.host.toml"):
        import tomllib
        from pathlib import Path

        cfg = tomllib.loads((Path(__file__).parent.parent / name).read_text())
        assert cfg["gates"]["max_collect_bytes"] == 5_000_000


# ---- 2. one bad card never stops the runner ----


def bad_first(board, stage):
    bad = {
        "id": "t_bad",
        "title": f"FXL-1b · {stage}",
        "assignee": stage,
        "status": "ready",
    }
    board.cards = {"t_bad": bad, **board.cards}
    return bad


def test_an_unreadable_gatekeeper_title_blocks_that_card_and_the_pass_goes_on(world):
    enable(world[3])
    b = Board()
    bad_first(b, "gatekeeper")
    out = run_gatekeeper_once(gate_runner(world, b))
    assert out == f"fix requested for {b.old['gatekeeper']}"  # the valid card was processed
    blocks = [c for c in b.calls if c[0] == "block" and c[1] == "t_bad"]
    assert len(blocks) == 1 and "needs_input" in blocks[0]
    assert "cannot read the ticket key from card title 'FXL-1b · gatekeeper'" in blocks[0][-1]


def test_an_unreadable_reviewer_title_blocks_that_card_and_the_pass_goes_on(world):
    enable(world[3])
    b = Board()
    b.cards[b.old["reviewer"]]["status"] = "ready"
    b.cards[b.old["gatekeeper"]]["status"] = "done"
    bad_first(b, "reviewer")
    out = review_runner(world, [FINDING], fake_claude(), b).run_once()
    assert out == f"fix requested for {b.old['reviewer']}"
    assert [c for c in b.calls if c[0] == "block" and c[1] == "t_bad"]


def test_only_bad_cards_are_all_blocked_and_the_runner_still_returns(world):
    b = Board()
    b.cards = {}
    bad_first(b, "gatekeeper")
    out = run_gatekeeper_once(gate_runner(world, b))
    assert out == "blocked t_bad"
    assert run_gatekeeper_once(gate_runner(world, b)) in ("idle", "blocked t_bad")


# ---- 3. one key pattern, enforced at load ----


def ticket_file(tmp_path, key, deps=""):
    p = tmp_path / f"{key}.md"
    p.write_text(f'+++\nkey = "{key}"\ntitle = "t"\nrank = 1\nblocked_by = [{deps}]\n+++\nbody\n')
    return p


def test_loading_a_lower_case_key_fails_and_names_the_allowed_form(tmp_path):
    with pytest.raises(HarnessError, match=r"'FXL-1b' is not allowed: use .*upper-case"):
        loader.parse_ticket(ticket_file(tmp_path, "FXL-1b"))
    with pytest.raises(HarnessError, match="blocked_by key 'FXL-1b'"):
        loader.parse_ticket(ticket_file(tmp_path, "FXL-2", '"FXL-1b"'))
    assert loader.parse_ticket(ticket_file(tmp_path, "FXL-1B")).key == "FXL-1B"


def test_every_reader_uses_the_one_pattern():
    assert keys.key_from_title("FXL-1B · gatekeeper (fix 1)") == "FXL-1B"
    for bad in ("FXL-1b · gatekeeper", "hold · x", "fxl-1 · x", ""):
        with pytest.raises(HarnessError, match="cannot read the ticket key"):
            keys.key_from_title(bad)
    from harness import reviewer, specs, trusted

    assert reviewer._BRANCH is keys.BRANCH_RE and trusted._BRANCH is keys.BRANCH_RE
    assert specs._key_ok("FXL-1B") and not specs._key_ok("FXL-1b")
    src = (__import__("pathlib").Path(keys.__file__).parent).glob("*.py")
    for f in src:  # no second copy of the pattern anywhere else
        if f.name != "keys.py":
            assert "A-Z][A-Z0-9]*-" not in f.read_text(), f.name


# ---- 5. a recorded reset ----


def entry(key, base, trigger, n):
    return {"key": key, "retry": n, "base": base, "trigger": trigger, "head": "h"}


def test_passes_before_a_reset_do_not_count_and_passes_after_it_do(tmp_path):
    root = tmp_path / "state" / "trusted"
    fixloop.write_ledger([entry("FXL-1B", SHA, "gate", 1), entry("FXL-1B", SHA, "review", 2)], root)
    assert fixloop.kind_used("FXL-1B", SHA, "gate", root) == 1
    fixloop.record_reset("FXL-1B", SHA, "gates saw truncated test list", root)
    assert fixloop.attempt_entries("FXL-1B", SHA, root) == []
    assert fixloop.kind_used("FXL-1B", SHA, "gate", root) == 0
    fixloop.write_ledger([*fixloop.read_ledger(root), entry("FXL-1B", SHA, "gate", 3)], root)
    assert fixloop.kind_used("FXL-1B", SHA, "gate", root) == 1  # counted again, after the reset
    assert fixloop.passes_used("FXL-1B", root) == 3  # numbering: every pass, never the reset


def test_a_reset_touches_only_its_key_and_base(tmp_path):
    root = tmp_path / "state" / "trusted"
    other = "b" * 40
    fixloop.write_ledger(
        [entry("FXL-1B", SHA, "gate", 1), entry("FXL-1B", other, "gate", 2),
         entry("FXL-2B", SHA, "gate", 1), {"key": "FXL-1B", "retry": 9, "trigger": "gate"}],
        root,
    )  # fmt: skip
    fixloop.record_reset("FXL-1B", SHA, "reason", root)
    # another base: its own pass stays, and the legacy entry (no base) still counts against it
    assert fixloop.kind_used("FXL-1B", other, "gate", root) == 2
    assert fixloop.kind_used("FXL-2B", SHA, "gate", root) == 1  # another key
    assert fixloop.kind_used("FXL-1B", SHA, "gate", root) == 0  # a legacy entry (no base) cleared


def test_a_reset_needs_a_reason_and_a_real_base(tmp_path):
    root = tmp_path / "state" / "trusted"
    for reason in ("", "   ", None):
        with pytest.raises(HarnessError, match="needs a reason"):
            fixloop.record_reset("FXL-1B", SHA, reason, root)
    with pytest.raises(HarnessError, match="40-character"):
        fixloop.record_reset("FXL-1B", "main", "r", root)
    with pytest.raises(HarnessError, match="not allowed"):
        fixloop.record_reset("FXL-1b", SHA, "r", root)
    assert fixloop.read_ledger(root) == []  # a refused reset writes nothing


def test_the_reset_is_visible_in_the_ledger_and_the_tool_runs(tmp_path):
    root = tmp_path / "state" / "trusted"
    repo = root / "fix-lens.git"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "--allow-empty", "-m", "i"],
        check=True,
    )  # fmt: skip
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "main"], capture_output=True, text=True
    ).stdout.strip()
    tool = __import__("pathlib").Path(__file__).parent.parent / "tools" / "reset_attempt.py"
    src = __import__("pathlib").Path(__file__).parent.parent / "src"
    env = {"PYTHONPATH": str(src), "PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"]}
    run = lambda *a: subprocess.run(  # noqa: E731
        [PY, str(tool), *a, "--trusted-root", str(root)], capture_output=True, text=True, env=env
    )
    refused = run("FXL-1B")  # no --reason
    assert refused.returncode != 0
    assert run("FXL-1B", "--reason", " ").returncode == 2
    ok = run("FXL-1B", "--reason", "gates saw truncated test list (D11 item 1)")
    assert ok.returncode == 0, ok.stderr
    (e,) = json.loads((root.parent / "fix-ledger.json").read_text())
    assert e["reset"] is True and e["base"] == sha and e["key"] == "FXL-1B"
    assert "truncated" in e["reason"] and e["at"]


# ---- 4. stall alerts ----


def notify_module():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "harness_notify", Path(__file__).parent.parent / "tools" / "harness_notify.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def board_of(*statuses):
    return [
        {"id": f"t_{i}", "title": f"T · c{i}", "status": s, "assignee": "x"}
        for i, s in enumerate(statuses)
    ]


def test_no_change_for_45_minutes_with_active_cards_pings_once():
    n = notify_module()
    state, b = {}, board_of("ready", "todo")
    assert n.stall_message(b, state, 1000) is None  # first sight: starts the clock
    assert n.stall_message(b, state, 1000 + 44 * 60) is None
    msg = n.stall_message(b, state, 1000 + 45 * 60)
    assert msg and "45 min" in msg and "T · c0" in msg
    assert n.stall_message(b, state, 1000 + 90 * 60) is None  # once per stall


def test_a_state_change_resets_the_clock_and_rearms_the_ping():
    n = notify_module()
    state = {}
    n.stall_message(board_of("ready"), state, 0)
    assert n.stall_message(board_of("ready"), state, 46 * 60)
    assert n.stall_message(board_of("running"), state, 47 * 60) is None  # changed: clock restarts
    assert n.stall_message(board_of("running"), state, 47 * 60 + 44 * 60) is None
    assert n.stall_message(board_of("running"), state, 47 * 60 + 45 * 60)  # a new stall pings


def test_an_idle_board_is_not_a_stall():
    n = notify_module()
    state, b = {}, board_of("done", "blocked", "todo")
    n.stall_message(b, state, 0)
    assert n.stall_message(b, state, 10 * 3600) is None  # nothing ready or running


def test_runner_failures_ping_at_five_in_a_row_once():
    from harness import runner_status

    n = notify_module()
    state = {}
    work = __import__("pathlib").Path
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        w = work(d)
        for i in range(4):
            st = runner_status.record(w, False, "boom", now=f"t{i}")
            assert n.runner_message(st, state) is None
        st = runner_status.record(w, False, "cannot read the ticket key", now="t4")
        assert st["consecutive_failures"] == 5 and st["failing_since"] == "t0"
        assert "5 passes in a row" in n.runner_message(st, state)
        st = runner_status.record(w, False, "boom", now="t5")
        assert n.runner_message(st, state) is None  # the same streak pings once
        st = runner_status.record(w, True, now="t6")  # a good pass resets the count
        assert st["consecutive_failures"] == 0 and n.runner_message(st, state) is None
        for i in range(5):
            st = runner_status.record(w, False, "again", now=f"u{i}")
        assert n.runner_message(st, state)  # a new streak pings again


def test_the_old_state_file_format_still_loads(tmp_path):
    n = notify_module()
    p = tmp_path / "s.json"
    p.write_text(json.dumps(["blocked:t_1"]))
    assert n.load_state(str(p)) == {"seen": ["blocked:t_1"]}
    assert n.load_state(str(tmp_path / "none.json")) is None


def test_notify_messages_are_plain_ascii():
    import ast
    from pathlib import Path

    path = Path(__file__).parent.parent / "tools" / "harness_notify.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    bad = [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        # the middle dot is the board's own title separator, matched but never sent
        and not node.value.replace("·", "").isascii()
    ]
    assert not bad, f"non-ASCII string literals: {bad}"


def test_the_runner_records_each_pass_and_a_skipped_pass_records_nothing(tmp_path, monkeypatch):
    from harness import reviewer

    monkeypatch.setattr(reviewer, "KIT", tmp_path)
    monkeypatch.setattr(reviewer, "_pass", lambda argv: (2, "error: boom"))
    assert reviewer.main([]) == 2 and reviewer.main([]) == 2
    st = json.loads((tmp_path / "work" / "runner-status.json").read_text())
    assert st["consecutive_failures"] == 2 and st["message"] == "error: boom"
    monkeypatch.setattr(reviewer, "_pass", lambda argv: (0, "skipped"))
    assert reviewer.main([]) == 0
    assert json.loads((tmp_path / "work" / "runner-status.json").read_text()) == st
    monkeypatch.setattr(reviewer, "_pass", lambda argv: (0, ""))
    assert reviewer.main([]) == 0
    st = json.loads((tmp_path / "work" / "runner-status.json").read_text())
    assert st["consecutive_failures"] == 0
