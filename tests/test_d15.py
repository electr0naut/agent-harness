"""D15: the runner applies the reviewer's decision files."""

import json
import subprocess

import pytest

from harness import HarnessError, decisions, fixloop, reviewer, trusted

BRANCH, FOLDER = "review", "docs/agent-harness/decisions"
HEAD = "7" * 40


def git(cwd, *a):
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *a],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


class Board:
    def __init__(self):
        self.cards = {}
        self.calls = []
        self.shown = {}
        for cid, title, status in (
            ("t_aaaa1111", "FXL-1B · gatekeeper", "blocked"),
            ("t_bbbb2222", "FXL-1B · reviewer", "todo"),
            ("t_cccc3333", "FXL-4 · triage", "todo"),
        ):
            self.cards[cid] = {"id": cid, "title": title, "status": status}

    def __call__(self, args):
        verb = args[0]
        if verb == "list":
            return json.dumps(list(self.cards.values()))
        if verb == "show":
            return json.dumps(self.shown.get(args[1], {"parents": []}))
        self.calls.append(args)
        if verb == "unblock":
            self.cards[args[1]]["status"] = "ready"
        elif verb == "create":
            cid = f"t_dddd{len(self.cards):04d}"
            self.cards[cid] = {"id": cid, "title": args[1], "status": "ready"}
            return json.dumps({"id": cid})
        elif verb == "complete":
            self.cards[args[1]]["status"] = "done"
        return ""

    def verbs(self):
        return [c[0] for c in self.calls]


class World:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.origin = tmp_path / "origin"
        subprocess.run(["git", "init", "-q", "-b", BRANCH, str(self.origin)], check=True)
        git(self.origin, "commit", "-q", "--allow-empty", "-m", "i")
        self.root = tmp_path / "state" / "trusted"
        tr = self.root / "fix-lens.git"
        tr.parent.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(tr)], check=True)
        git(tr, "commit", "-q", "--allow-empty", "-m", "base")
        self.base = trusted.trusted_main(tr)
        self.board = Board()
        self.cleared, self.posted, self.logged = [], [], []
        self.s = decisions.Settings(str(self.origin), BRANCH, FOLDER, "fix-lens", 47, "o/r")

    def write(self, name, content):
        path = self.origin / FOLDER / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-q", "-m", name)

    def decide(self, did, action, key="FXL-1B", reason="D15 test", **kw):
        self.write(f"{did}.json", dict(id=did, action=action, key=key, reason=reason, **kw))

    def run(self, post=None):
        applier = decisions.Applier(
            self.board, self.tmp / "kit", self.s, self.cleared.append, root=self.root
        )
        return [
            line
            for _, line in decisions.run_pass(
                applier, post or self.posted.append, self.logged.append
            )
        ]


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def test_unblock_once_clears_the_attempt_then_unblocks_once(w):
    w.decide("D-20261126-1", "unblock_once", card="t_aaaa1111")
    (line,) = w.run()
    assert line.startswith("applied D-20261126-1: unblocked t_aaaa1111")
    assert w.cleared == ["t_aaaa1111"] and w.board.verbs() == ["unblock"]
    assert w.posted == [line]
    w.board.cards["t_aaaa1111"]["status"] = "blocked"  # blocked again later
    assert w.run() == []  # a replay changes nothing
    assert w.board.verbs() == ["unblock"] and len(w.posted) == 1


def test_approve_and_reset_use_the_ledger_with_the_trusted_main_as_base(w):
    w.decide("D-20261126-1", "approve_test_edit", head=HEAD, files=["test/a.test.js"])
    w.decide("D-20261126-2", "reset_attempt")
    assert [x.split()[0] for x in w.run()] == ["applied", "applied"]
    assert w.run() == []
    approval, reset = fixloop.read_ledger(w.root)
    assert approval["approved_test_edit"] and approval["base"] == w.base
    assert approval["head"] == HEAD and approval["files"] == ["test/a.test.js"]
    assert reset["reset"] is True and reset["base"] == w.base and reset["reason"] == "D15 test"


def test_hold_then_release_each_once(w):
    w.decide("D-20261126-1", "hold", key="FXL-4")
    assert "placed before FXL-4 triage" in w.run()[0]
    hid = next(c["id"] for c in w.board.cards.values() if c["title"] == "hold before FXL-4")
    create, link = w.board.calls
    assert "--assignee" not in create and link == ["link", hid, "t_cccc3333"]
    w.decide("D-20261126-2", "release", key="FXL-4")
    assert w.run()[0].startswith("applied D-20261126-2: released hold")
    assert w.board.cards[hid]["status"] == "done" and w.run() == []
    w.decide("D-20261126-3", "release", key="FXL-4")
    assert w.run()[0].startswith("rejected D-20261126-3") and w.board.verbs().count("complete") == 1


def test_a_ticket_held_again_after_a_release_can_be_released_again(w):
    w.decide("D-20261126-1", "hold", key="FXL-4")
    w.decide("D-20261126-2", "release", key="FXL-4")
    w.decide("D-20261126-3", "hold", key="FXL-4")
    w.decide("D-20261126-4", "release", key="FXL-4")
    assert [x.split()[0] for x in w.run()] == ["applied"] * 4
    holds = [c for c in w.board.cards.values() if c["title"] == "hold before FXL-4"]
    assert [c["status"] for c in holds] == ["done", "done"]
    w.decide("D-20261126-5", "release", key="FXL-4")
    assert "is already released" in w.run()[0]


def test_a_ticket_with_a_hold_cannot_be_held_twice(w):
    w.decide("D-20261126-1", "hold", key="FXL-4")
    w.decide("D-20261126-2", "release", key="FXL-4")
    w.decide("D-20261126-3", "hold", key="FXL-4")
    w.decide("D-20261126-4", "hold", key="FXL-4")
    assert "already has a hold" in w.run()[3]


@pytest.mark.parametrize(
    "content, why",
    [
        ({"action": "run_shell", "cmd": "x"}, "unknown action"),
        ({"action": ["hold"]}, "unknown action"),
        ({"action": "unblock_once"}, "missing field(s): card"),
        ({"action": "unblock_once", "card": "t_aaaa1111", "reason": ""}, "missing field(s)"),
        ({"action": "approve_test_edit", "head": HEAD}, "missing field(s): files"),
        ({"action": "approve_test_edit", "head": "7f4", "files": ["a"]}, "40-character"),
        ({"action": "approve_test_edit", "head": HEAD, "files": "a"}, "list of strings"),
        ({"action": "reset_attempt", "head": HEAD}, "unexpected field(s)"),
        ({"action": "unblock_once", "card": "--all"}, "not a card id"),
        ({"action": "reset_attempt", "key": "fxl-1b"}, "ticket key"),
        ({"action": "reset_attempt", "id": "D-20261126-9"}, "does not match"),
    ],
)
def test_bad_decisions_are_rejected_and_nothing_happens(w, content, why):
    base = {"id": "D-20261126-1", "key": "FXL-1B", "reason": "r"}
    w.write("D-20261126-1.json", base | content)
    (line,) = w.run()
    assert line.startswith("rejected D-20261126-1:") and why in line
    assert w.board.calls == [] and w.cleared == [] and fixloop.read_ledger(w.root) == []
    assert w.posted == [line] and w.run() == []  # rejected once, not on every pass


@pytest.mark.parametrize(
    "kw, why",
    [
        (dict(action="unblock_once", card="t_bbbb2222"), "is todo, not blocked"),
        (dict(action="unblock_once", card="t_ffff9999"), "not on the board"),
        (dict(action="unblock_once", card="t_cccc3333"), "not a FXL-1B stage card"),
        (dict(action="release"), "no hold card"),
        (dict(action="hold"), "no triage card"),
    ],
)
def test_a_wrong_state_card_is_rejected_not_forced(w, kw, why):
    w.decide("D-20261126-1", kw.pop("action"), **kw)
    assert why in w.run()[0]
    assert w.board.calls == [] and w.cleared == []


def test_a_started_ticket_cannot_be_held(w):
    w.board.cards["t_cccc3333"]["status"] = "running"
    w.decide("D-20261126-1", "hold", key="FXL-4")
    assert "triage is running" in w.run()[0] and w.board.calls == []


def test_ids_are_applied_in_date_then_number_order(w):
    for did in ("D-20261127-1", "D-20261126-10", "D-20261126-2"):
        w.decide(did, "reset_attempt")
    assert [x.split()[1].rstrip(":") for x in w.run()] == [
        "D-20261126-2",
        "D-20261126-10",
        "D-20261127-1",
    ]


def test_a_corrupt_file_does_not_block_the_others_and_other_names_are_ignored(w):
    w.write("D-20261126-1.json", "{not json")
    w.write("README.md", "notes")
    w.write("draft.json", "{}")
    w.write("D-20261126-3.json", "x" * 70_000)
    w.decide("D-20261126-2", "reset_attempt")
    lines = w.run()
    assert [x.split()[0] for x in lines] == ["rejected", "applied", "rejected"]
    assert "larger than" in lines[2]


def test_the_state_is_host_only_and_survives_a_restart(w):
    w.decide("D-20261126-1", "reset_attempt")
    w.run()
    path = decisions.state_path(w.root)
    assert path == w.root.parent / "decisions-state.json"
    assert json.loads(path.read_text())["D-20261126-1"]["status"] == "applied"
    assert w.run() == [] and len(fixloop.read_ledger(w.root)) == 1  # a new Applier each time


def test_a_corrupt_state_applies_nothing(w):
    w.decide("D-20261126-1", "reset_attempt")
    decisions.state_path(w.root).write_text("[oops")
    with pytest.raises(HarnessError, match="decision state"):
        w.run()
    assert fixloop.read_ledger(w.root) == []


def test_a_crash_while_applying_never_applies_twice(w, monkeypatch):
    w.decide("D-20261126-1", "unblock_once", card="t_aaaa1111")

    def die(self, d):
        raise KeyboardInterrupt

    monkeypatch.setattr(decisions.Applier, "apply", die)
    with pytest.raises(KeyboardInterrupt):
        w.run()
    monkeypatch.undo()
    assert w.run() == [] and w.board.calls == []
    assert decisions.read_state(w.root)["D-20261126-1"]["status"] == "applying"


def test_a_failed_comment_is_only_logged(w):
    w.decide("D-20261126-1", "reset_attempt")

    def post(line):
        raise HarnessError("gh down")

    assert w.run(post)[0].startswith("applied")
    assert any("could not post" in x for x in w.logged) and w.run() == []


def test_the_comment_cannot_mention_anyone_or_span_lines(w):
    w.decide("D-20261126-1", "unblock_once", card="t_aaaa1111")
    w.board.cards["t_aaaa1111"]["title"] = "FXL-1B · @someone\n`x`"
    (line,) = w.run()
    assert "@" not in line and "\n" not in line and "`" not in line


def test_the_runner_hook_never_raises_and_is_off_without_config(tmp_path, monkeypatch, capsys):
    reviewer.apply_decisions({})  # no table: nothing to do
    reviewer.apply_decisions({"decisions": {"enabled": True}})  # incomplete: reported, not raised
    assert "decisions skipped" in capsys.readouterr().err


def test_the_host_config_has_the_table_and_the_container_config_does_not():
    import tomllib
    from pathlib import Path

    top = Path(__file__).parent.parent
    s = decisions.settings(tomllib.loads((top / "harness.host.toml").read_text()))
    assert s.pr == 47 and s.work_repo == "fix-lens" and s.folder.endswith("decisions")
    assert "decisions" not in tomllib.loads((top / "harness.toml").read_text())
