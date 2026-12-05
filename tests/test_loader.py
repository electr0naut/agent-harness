"""Ticket loader: parsing, ordering, card graph."""

import json
from pathlib import Path

import pytest

from harness import HarnessError
from harness.loader import STAGES, Ticket, load, order, parse_ticket

FIXTURE = Path(__file__).parent.parent / "eval" / "fixture" / "tickets"


def ticket(key, rank, blocked_by=()):
    return Ticket(key=key, title=f"t {key}", rank=rank, blocked_by=list(blocked_by), body="body")


def test_parse_fixture_ticket():
    t = parse_ticket(FIXTURE / "PRC-1.md")
    assert (t.key, t.rank, t.blocked_by) == ("PRC-1", 1, [])
    assert "Acceptance criteria" in t.body


def test_parse_rejects_missing_front_matter(tmp_path):
    p = tmp_path / "x.md"
    p.write_text("no front matter")
    with pytest.raises(HarnessError, match="front matter"):
        parse_ticket(p)


def test_order_respects_blockers_then_rank():
    got = [t.key for t in order([ticket("B", 1, ["C"]), ticket("C", 3), ticket("A", 2)])]
    assert got == ["A", "C", "B"]


def test_cycle_names_the_keys():
    with pytest.raises(HarnessError, match="A, B"):
        order([ticket("A", 1, ["B"]), ticket("B", 2, ["A"]), ticket("C", 3)])


def test_unknown_blocker_is_an_error():
    with pytest.raises(HarnessError, match="unknown ticket 'Z'"):
        order([ticket("A", 1, ["Z"])])


class FakeKanban:
    def __init__(self):
        self.calls = []
        self.n = 0

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "create":
            self.n += 1
            return json.dumps({"id": f"t_{self.n}"})
        return ""


def test_card_graph(tmp_path):
    k = FakeKanban()
    cards = load(
        [ticket("PRC-2", 2, ["PRC-1"]), ticket("PRC-1", 1)], k, Path("/repo"), kit=tmp_path
    )
    assert list(cards) == ["PRC-1", "PRC-2"]
    creates = [c for c in k.calls if c[0] == "create"]
    assert len(creates) == 14  # (ticket + 6 stages) x 2
    assert [c for c in k.calls if c[0] == "complete"][0][1] == cards["PRC-1"]["ticket"]
    stage_cards = [c for c in creates if "--assignee" in c]
    assert [c[c.index("--assignee") + 1] for c in stage_cards[:6]] == STAGES
    first = stage_cards[0]
    assert first[first.index("--idempotency-key") + 1] == "PRC-1:triage"
    assert first[first.index("--workspace") + 1] == "dir:/repo"
    # chain: each stage waits on the previous card
    impl = stage_cards[2]
    assert impl[impl.index("--parent") + 1] == cards["PRC-1"]["planner"]
    # cross-ticket: PRC-2's triage also waits on PRC-1's scribe
    tri2 = stage_cards[6]
    parents = [tri2[i + 1] for i, a in enumerate(tri2) if a == "--parent"]
    assert parents == [cards["PRC-2"]["ticket"], cards["PRC-1"]["scribe"]]
    assert (tmp_path / "work" / "cards" / "PRC-1" / "gatekeeper.md").exists()


def test_reviewer_card_is_reserved_for_the_host_runner(tmp_path):
    load([ticket("PRC-1", 1)], FakeKanban(), Path("/repo"), kit=tmp_path)
    body = (tmp_path / "work" / "cards" / "PRC-1" / "reviewer.md").read_text()
    assert "host reviewer runner" in body


def test_dry_run_creates_nothing(tmp_path, capsys):
    k = FakeKanban()
    load([ticket("PRC-1", 1)], k, Path("/repo"), kit=tmp_path, dry_run=True)
    assert k.calls == []
    assert "PRC-1" in capsys.readouterr().out


def test_cli_exits_2_on_unreadable_ticket(tmp_path):
    from harness.loader import main

    assert main([str(tmp_path / "missing.md")]) == 2


def test_load_writes_the_whole_ticket_where_the_card_text_says_it_is(tmp_path):
    from dataclasses import replace

    from harness.loader import ticket_text

    t = replace(ticket("PRC-1", 1), body="\n".join(f"line {n} " + "x" * 90 for n in range(80)))
    load([t], FakeKanban(), Path("/repo"), kit=tmp_path)
    path = tmp_path / "work" / "runs" / "PRC-1" / "ticket.md"
    assert len(t.body) > 4096 and path.read_text() == ticket_text(t)
    assert str(path) in (tmp_path / "work" / "cards" / "PRC-1" / "triage.md").read_text()


def test_planner_and_implementer_cards_demand_full_node_ids(tmp_path):
    load([ticket("PRC-1", 1)], FakeKanban(), Path("/repo"), kit=tmp_path)
    for stage in ("planner", "implementer"):
        body = (tmp_path / "work" / "cards" / "PRC-1" / f"{stage}.md").read_text()
        assert "full pytest node id" in body and "never a bare" in body


def test_notify_subscribes_every_stage_card_passively(tmp_path):
    k = FakeKanban()
    cards = load([ticket("PRC-1", 1)], k, Path("/repo"), kit=tmp_path, notify_chat="-100123")
    subs = [c for c in k.calls if c[0] == "notify-subscribe"]
    assert [c[1] for c in subs] == [cards["PRC-1"][s] for s in STAGES]
    for c in subs:
        assert c[c.index("--delivery-mode") + 1] == "notify"  # never notify+wake: no model turn
        assert c[c.index("--chat-type") + 1] == "group"
    k2 = FakeKanban()
    load([ticket("PRC-1", 1)], k2, Path("/repo"), kit=tmp_path / "b")
    assert not [c for c in k2.calls if c[0] == "notify-subscribe"]


def test_implementer_card_uses_checkout_B_from_the_base_sha(tmp_path):
    load([ticket("PRC-1", 1)], FakeKanban(), Path("/repo"), kit=tmp_path)
    body = (tmp_path / "work" / "cards" / "PRC-1" / "implementer.md").read_text()
    assert "checkout -B harness/PRC-1 <that sha>" in body and "checkout --detach" in body


_REAL = load


@pytest.fixture(autouse=True)
def _no_trusted(request, monkeypatch, tmp_path_factory):
    state = tmp_path_factory.mktemp("state") / "trusted"
    monkeypatch.setattr("harness.queue.TRUSTED_ROOT", state)
    monkeypatch.setattr("harness.risk.TRUSTED_ROOT", state)  # labels.json and tickets/ too
    if "creates_the_trusted" not in request.node.name:
        monkeypatch.setattr("harness.loader.trusted.init_or_sync", lambda *a, **k: None)


def test_load_creates_the_trusted_repo_and_resets_the_work_repo(tmp_path):
    import subprocess as sp

    def g(repo, *a):
        return sp.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.invalid", *a],
            check=True, capture_output=True, text=True,
        ).stdout.strip()  # fmt: skip

    repo = tmp_path / "r"
    repo.mkdir()
    g(repo, "init", "-q", "-b", "main")
    g(repo, "commit", "-q", "--allow-empty", "-m", "b")
    base = g(repo, "rev-parse", "main")
    kit, root = tmp_path / "kit", tmp_path / "trusted"
    real_load(kit, root, repo)
    assert g(root / "r.git", "rev-parse", "main") == base
    assert (kit / "work" / "trusted-main" / "r.txt").read_text().strip() == base
    g(repo, "checkout", "-q", "--detach")
    g(repo, "commit", "-q", "--allow-empty", "-m", "worker")  # a worker moves main: reset on load
    g(repo, "branch", "-f", "main", "HEAD")
    real_load(kit, root, repo)
    assert g(repo, "rev-parse", "main") == base


def real_load(kit, root, repo):
    _REAL(  # noqa: SLF001
        [ticket("PRC-1", 1)], FakeKanban(), repo, kit=kit, trusted_root=root
    )


def test_gatekeeper_command_is_exactly_the_planned_one(tmp_path):
    load([ticket("PRC-1", 1)], FakeKanban(), Path("/repo"), kit=tmp_path)
    body = (tmp_path / "work" / "cards" / "PRC-1" / "gatekeeper.md").read_text()
    run = tmp_path / "work" / "runs" / "PRC-1"
    cmd = (
        f"{tmp_path}/.venv-container/bin/python -m harness.gates --config {tmp_path}/harness.toml "
        f"--repo /repo --base <sha> --head harness/PRC-1 --implement {run}/implement.json "
        f"--acs {run}/readiness.json --report {run}/gates.json"
    )
    assert cmd + " (the command ends at gates.json" in body
    assert "gates.json ." not in body


def _triage_parents(k, title_index):
    creates = [c for c in k.calls if c[0] == "create" and "--assignee" in c]
    c = creates[title_index]
    return [c[i + 1] for i, a in enumerate(c) if a == "--parent"]


def test_independent_tickets_never_overlap(tmp_path):
    k = FakeKanban()
    cards = load([ticket("A-1", 1), ticket("B-2", 2)], k, Path("/repo"), kit=tmp_path)
    assert cards["A-1"]["scribe"] in _triage_parents(k, 6)  # B-2's triage waits on A-1's scribe


def test_dependent_ticket_waits_on_its_blockers_scribe_once(tmp_path):
    k = FakeKanban()
    cards = load([ticket("A-1", 1), ticket("B-2", 2, ["A-1"])], k, Path("/repo"), kit=tmp_path)
    parents = _triage_parents(k, 6)
    assert parents.count(cards["A-1"]["scribe"]) == 1


def test_partial_reload_finds_the_blockers_scribe_on_the_board(tmp_path):
    class Board(FakeKanban):
        def __call__(self, args):
            if args[0] == "list":
                return json.dumps(
                    [
                        {"id": "t_old", "title": "A-1 · scribe", "status": "done"},
                        {"id": "t_gone", "title": "A-1 · scribe", "status": "archived"},
                    ]
                )
            return super().__call__(args)

    k = Board()
    load([ticket("B-2", 2, ["A-1"])], k, Path("/repo"), kit=tmp_path)
    assert "t_old" in _triage_parents(k, 0)
    with pytest.raises(HarnessError, match="no scribe card"):
        load([ticket("C-3", 3, ["Z-9"])], FakeKanban2(), Path("/repo"), kit=tmp_path / "x")


class FakeKanban2(FakeKanban):
    def __call__(self, args):
        return "[]" if args[0] == "list" else super().__call__(args)


# ---- D8: the card text states the real write rule ----

OLD_LINE = "Write files with the file-writing tool, never with shell redirection or heredocs."


def test_every_stage_body_carries_the_real_write_rule_and_none_the_old_line():
    from pathlib import Path

    from harness.loader import STAGES, Ticket, stage_body

    for stage in STAGES:
        body = stage_body(stage, Ticket("K-1", "t", 1), Path("/r"), Path("/k"))
        assert OLD_LINE not in body, stage
        assert "`write_file` works only under /opt/data" in body, stage
        assert f"/opt/data/profiles/{stage}/cache/scratch/" in body, stage  # that profile's folder
        assert "run it with the terminal tool" in body and "Never use `execute_code`" in body, stage
        assert "/srv/lab/agent-harness/work" in body, stage


def test_the_fix_pass_body_carries_the_rule_too():
    from pathlib import Path

    from harness import fixloop

    body = fixloop.implementer_body("K-1", 1, Path("/r"), Path("/k/work/runs/K-1"), Path("/k"))
    assert OLD_LINE not in body and "never with shell redirection" not in body.split("Finish by")[0]
    assert "`write_file` works only under /opt/data" in body
    assert "/opt/data/profiles/implementer/cache/scratch/" in body
    assert "Never use `execute_code`, shell redirection or heredocs." in body


def test_the_rule_points_at_a_folder_the_safe_root_allows():
    from harness.loader import write_rule

    assert "/opt/data/profiles/planner/cache/scratch/" in write_rule("planner")
    assert (
        write_rule("planner").count("/opt/data") >= 2
    )  # the root and the scratch folder inside it


def test_a_real_load_records_each_tickets_full_text_on_the_host(tmp_path):
    root = tmp_path / "state" / "trusted"
    repo = tmp_path / "repo"
    kit = tmp_path / "kit"
    t = ticket("PRC-1", 1)
    t.raw = "+++\nkey = 'PRC-1'\n+++\nfull text\n"
    k = FakeKanban()
    try:
        load([t], k, repo, kit=kit, trusted_root=root)
    except Exception:  # the fake repo may not be a git repo: the record happens before any card
        pass
    assert (tmp_path / "state" / "tickets" / "PRC-1.md").read_text() == t.raw
