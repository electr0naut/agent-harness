"""D28: how long the gates run and each review took, kept in the records and shown in evidence."""

from test_d20 import w  # noqa: F401  (the pipeline world fixture)
from test_reviewer import gate_runner, run_gatekeeper_once, runner, world  # noqa: F401

from harness import evidence, pipeline, records, trusted


def kept(kit, kind):
    return records.load("PRC-1", kind, 0.0, kit.parent / "trusted")


def test_the_gatekeeper_keeps_how_long_the_gates_run_took(world):  # noqa: F811
    r, _ = gate_runner(world, 0)
    assert run_gatekeeper_once(r) == "completed t_g"
    (record,) = kept(world[0], "gates")
    assert record["data"]["passed"] is True and record["data"]["seconds"] >= 0


def test_the_reviewer_keeps_how_long_the_review_took(world):  # noqa: F811
    r, _, _ = runner(world, [])
    assert r.run_once() == "completed t_9"
    (record,) = kept(world[0], "review")
    assert record["data"]["seconds"] >= 0 and "decision" in record["data"]


def test_the_evidence_shows_each_step_and_the_time_before_the_first_gates_run(w):  # noqa: F811
    w.load("FXL-9")
    start = w.entry("FXL-9")["loaded_at"]
    head = trusted.trusted_main(w.root / "fix-lens.git")
    gate = {"passed": True, "head": head, "seconds": 240.0, "mutation": {"seconds": 180.4}}
    records.save("FXL-9", "gates", gate, w.root, start + 900)
    records.save("FXL-9", "review", {"decision": {}, "seconds": 300.0}, w.root, start + 1200)
    times = evidence._times(
        start,
        start + 1500,
        records.load("FXL-9", "gates", start, w.root)
        + records.load("FXL-9", "review", start, w.root),
        [{"at": start + 1201}],
    )
    rows = [x.split(" | ") for x in times.splitlines() if x.startswith("| ")][1:]
    assert [(x[0], x[2]) for x in rows] == [
        ("| the ticket could start", " |"),
        ("| gates run 1", "240 s (mutation 180 s) |"),
        ("| review run 1", "300 s |"),
        ("| approval", " |"),
        ("| scribe done", " |"),
    ]
    assert "implementation): 660 s. Whole ticket: 1500 s." in times


def test_the_evidence_says_not_recorded_for_an_older_record(w):  # noqa: F811
    w.load("FXL-9")
    w.land("FXL-9")
    pipeline.finish_pass(w.ctx())
    md, _ = evidence.ticket_report(w.ctx(), w.entry("FXL-9"))
    times = md.split("## Times\n")[1].split("\n## ")[0]
    assert "| gates run 1 |" in times and times.count("| not recorded |") == 2
    assert "implementation): not recorded." in times
