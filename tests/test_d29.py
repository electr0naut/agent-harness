"""D29: a report too large for one command-line argument is cut before it goes on the card, and a
card the board refuses to complete is blocked with the reason."""

import json

from test_reviewer import gate_runner, run_gatekeeper_once, runner, world  # noqa: F401

from harness.reviewer import CARD_METADATA_BYTES, card_metadata


def refuse_complete(k):
    """Make the fake board refuse `complete`, as the real one did on an oversized argument."""
    plain = type(k).__call__

    def call(args):
        if args[0] == "complete":
            k.calls.append(args)
            raise OSError(7, "Argument list too long: 'docker'")
        return plain(k, args)

    return call


def survivor(n, tests):
    return {"mutant": f"src/a.js:{n}:X#{n}", "file": "src/a.js", "line": n, "original": "a",
            "mutated": "b", "tests": [f"test/t.test.js > case {i}" for i in range(tests)],
            "acs": ["AC1"]}  # fmt: skip


def test_a_small_report_goes_on_the_card_whole():
    report = {"passed": True, "mutation": {"survived": 1, "survivors": [survivor(1, 3)]}}
    assert json.loads(card_metadata(report)) == report


def test_a_large_gate_report_loses_the_survivors_test_lists_and_says_so():
    survivors = [survivor(n, 300) for n in range(30)]
    report = {"passed": True, "head": "abc", "mutation": {"survived": 30, "survivors": survivors}}
    assert len(json.dumps(report).encode()) > 131_072
    text = card_metadata(report)
    card = json.loads(text)
    assert len(text.encode()) <= CARD_METADATA_BYTES
    assert card["passed"] is True and card["mutation"]["survived"] == 30
    assert [s["mutant"] for s in card["mutation"]["survivors"]] == [
        s["mutant"] for s in report["mutation"]["survivors"]
    ]
    assert all("tests" not in s for s in card["mutation"]["survivors"])
    assert card["left_out_of_card_bytes"]["mutation.survivors[].tests"] > 131_072 - 60_000
    assert "survivors" in report["mutation"] and "tests" in report["mutation"]["survivors"][0]


def test_any_other_oversized_field_is_left_out_by_name_and_the_rest_stays():
    report = {"decision": {"blocking": False}, "findings": ["x" * 1000] * 200, "cost_usd": 1.5}
    text = card_metadata(report)
    card = json.loads(text)
    assert len(text.encode()) <= CARD_METADATA_BYTES
    assert card["decision"] == {"blocking": False} and card["cost_usd"] == 1.5
    assert "findings" not in card and card["left_out_of_card_bytes"]["findings"] > 200_000


def test_the_gatekeeper_blocks_the_card_when_the_board_refuses_the_complete(world):  # noqa: F811
    r, k = gate_runner(world, 0)
    r.kanban = refuse_complete(k)
    assert run_gatekeeper_once(r) == "blocked t_g"
    block = [c for c in k.calls if c[0] == "block"][-1]
    assert (
        "needs_input" in block and "gates passed, but the card could not be completed" in block[-1]
    )
    assert "Argument list too long" in block[-1]


def test_the_reviewer_blocks_the_card_when_the_board_refuses_the_complete(world):  # noqa: F811
    r, k, _ = runner(world, [])
    r.kanban = refuse_complete(k)
    assert r.run_once() == "blocked t_9"
    block = [c for c in k.calls if c[0] == "block"][-1]
    assert "needs_input" in block and "could not be completed" in block[-1]
