import json

from harness.loader import Ticket
from harness.queue import relink_bounced, write_queue


class Board:
    def __init__(self, cards, parents):
        self.cards, self.parents, self.calls = cards, parents, []

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "list":
            return json.dumps(self.cards)
        if args[0] == "show":
            return json.dumps({"parents": self.parents[args[1]]})
        return ""


def card(key, stage, status):
    return {"id": f"{key}-{stage}", "title": f"{key} · {stage}", "status": status}


def setup(tmp_path, tickets, cards, parents):
    write_queue(tickets, tmp_path / "trusted")
    return Board(cards, parents)


def T(key, blocked_by=()):
    return Ticket(key=key, title=key, rank=0, blocked_by=list(blocked_by))


def test_independent_later_ticket_proceeds_after_a_bounce(tmp_path):
    cards = [
        card("A-1", "triage", "done"), card("A-1", "scribe", "done"),
        card("B-2", "triage", "blocked"), card("B-2", "scribe", "todo"),
        card("C-3", "triage", "todo"), card("C-3", "scribe", "todo"),
    ]  # fmt: skip
    b = setup(
        tmp_path,
        [T("A-1"), T("B-2"), T("C-3")],
        cards,
        {"C-3-triage": ["C-3-ticket", "B-2-scribe"]},
    )
    log = relink_bounced(b, tmp_path / "trusted")
    assert ["unlink", "B-2-scribe", "C-3-triage"] in b.calls
    assert ["link", "A-1-scribe", "C-3-triage"] in b.calls
    assert len(log) == 1 and "B-2 bounced" in log[0]


def test_dependent_ticket_keeps_waiting(tmp_path):
    cards = [
        card("B-2", "triage", "blocked"), card("B-2", "scribe", "todo"),
        card("C-3", "triage", "todo"),
    ]  # fmt: skip
    b = setup(tmp_path, [T("B-2"), T("C-3", ["B-2"])], cards, {"C-3-triage": ["B-2-scribe"]})
    assert relink_bounced(b, tmp_path / "trusted") == []
    assert not [c for c in b.calls if c[0] in ("link", "unlink")]


def test_nothing_happens_without_a_bounce_or_a_queue(tmp_path):
    assert relink_bounced(Board([], {}), tmp_path / "trusted") == []  # no queue file
    cards = [
        card("A-1", "triage", "done"),
        card("A-1", "scribe", "todo"),
        card("B-2", "triage", "todo"),
    ]
    b = setup(tmp_path, [T("A-1"), T("B-2")], cards, {"B-2-triage": ["A-1-scribe"]})
    assert relink_bounced(b, tmp_path / "trusted") == []
