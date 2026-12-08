# ruff: noqa: F811
"""D20: the runner finishes tickets itself: gates, hidden suite, holds, evidence, publishing."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from harness import (
    HarnessError,
    alert,
    copies,
    decisions,
    evidence,
    isolated,
    loader,
    pipeline,
    publish,
    queue,
    records,
    statefile,
    trusted,
)

REPO = "fix-lens"
CFG = {
    "evidence": {
        REPO: {
            "remote": "unused", "branch": "reports", "folder": "docs/runs", "pr": 47,
            "pr_repo": "o/r",
        }
    },
    "state": {"publish_repo": REPO, "path": "docs/STATE.md", "profiles": ["planner"]},
}  # fmt: skip


def git(cwd, *a):
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *a],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


class Board:
    """A fake `hermes kanban` with its rule: a card is ready only when all parents are done."""

    def __init__(self):
        self.cards, self.n = {}, 0

    def _settle(self):
        for c in self.cards.values():
            if c["status"] in ("todo", "ready"):
                waiting = any(self.cards[p]["status"] != "done" for p in c["parents"])
                c["status"] = "todo" if waiting else "ready"

    def __call__(self, args):
        verb, rest = args[0], args[1:]
        if verb == "create":
            opts = {}
            parents = [rest[i + 1] for i, a in enumerate(rest) if a == "--parent"]
            for i, a in enumerate(rest):
                if a in ("--assignee", "--idempotency-key"):
                    opts[a[2:]] = rest[i + 1]
            for c in self.cards.values():
                if c["status"] != "archived" and c["key"] == opts.get("idempotency-key"):
                    return json.dumps({"id": c["id"]})
            self.n += 1
            cid = f"t_{self.n:08x}"
            self.cards[cid] = {
                "id": cid, "title": rest[0], "assignee": opts.get("assignee"), "status": "todo",
                "parents": parents, "events": [], "key": opts.get("idempotency-key"),
                "completed_at": None,
            }  # fmt: skip
            self._settle()
            return json.dumps({"id": cid})
        if verb == "list":
            self._settle()
            return json.dumps(list(self.cards.values()))
        if verb == "show":
            c = self.cards[rest[0]]
            kids = [x["id"] for x in self.cards.values() if c["id"] in x["parents"]]
            return json.dumps(
                {"task": c, "parents": c["parents"], "children": kids, "events": c["events"]}
            )
        if verb == "complete":
            self.cards[rest[0]].update(status="done", completed_at=1000.0)
        elif verb == "link":
            self.cards[rest[1]]["parents"].append(rest[0])
        elif verb == "unlink":
            self.cards[rest[1]]["parents"].remove(rest[0])
        elif verb == "block":
            self.block(rest[0], rest[-1], rest[2])
        elif verb == "archive":
            self.cards[rest[0]]["status"] = "archived"
        elif verb == "unblock":
            self.cards[rest[0]]["status"] = "ready"
        self._settle()
        return ""

    def block(self, cid, reason, kind="needs_input"):
        c = self.cards[cid]
        c["status"] = "blocked"
        c["events"].append({"kind": "blocked", "payload": {"reason": reason, "kind": kind}})

    def find(self, title):
        (c,) = [c for c in self.cards.values() if c["title"] == title and c["status"] != "archived"]
        return c

    def status(self, title):
        self._settle()
        return self.find(title)["status"]


class World:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.kit = tmp_path / "kit"
        self.root = tmp_path / "state" / "trusted"
        self.repo = self.kit / "work" / REPO
        self.repo.mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("base\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.board = Board()
        self.runs, self.alerts, self.logs = [], [], []
        self.regressions: list[str] = []
        self.fail = None

    def load(self, *keys, blocked_by=None):
        tickets = []
        for i, k in enumerate(keys):
            deps = (blocked_by or {}).get(k, [])
            tickets.append(loader.Ticket(k, f"title {k}", i, deps, [], "body", f"text {k}"))
        return loader.load(
            tickets, self.board, self.repo, self.kit, trusted_root=self.root, gate=True
        )

    def accept(self, ctx, repo, key):
        if self.fail:
            raise HarnessError(self.fail)
        self.runs.append(key)
        return {
            "enabled": True, "regressions": list(self.regressions), "failing": [],
            "passed": 3, "total": 3, "trusted_main": "a" * 40,
            "markdown": f"Hidden acceptance suite: 3/3 for {key}",
        }  # fmt: skip

    def ctx(self, **kw):
        return pipeline.Context(
            CFG, self.board, self.kit, self.tmp, self.alerts.append, root=self.root,
            log=self.logs.append, usage=lambda a, b: [["planner", "m", "p", 1, 2, 3, 4, 0]],
            **({"accept": self.accept} | kw),
        )  # fmt: skip

    def land(self, key):
        """The ticket's six stage cards run to the end, and the runner keeps its records."""
        for stage in loader.STAGES:
            assert self.board.status(f"{key} · {stage}") == "ready", stage
            self.board(["complete", self.board.find(f"{key} · {stage}")["id"]])
        tr = self.root / f"{REPO}.git"
        git(self.repo, "checkout", "-q", "-B", f"harness/{key}", self.base)
        (self.repo / f"{key}.txt").write_text(key)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", f"{key}: change")
        head = git(self.repo, "rev-parse", "HEAD")
        git(tr, "fetch", "-q", str(self.repo), f"+refs/heads/harness/{key}:refs/heads/main")
        records.save(key, "gates", {"passed": True, "head": head, "base": self.base}, self.root)
        records.save(key, "review", {"cost_usd": 0.5, "findings": [], "decision": {}}, self.root)
        records.save(key, "approval", {"base": self.base, "head": head}, self.root)
        self.base = head

    def entry(self, key):
        return [e for e in pipeline.read_registry(self.root) if e["key"] == key][-1]


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


# --- the order ---


def test_the_next_ticket_cannot_start_until_acceptance_has_run(w):
    w.load("FXL-9", "FXL-10")
    w.land("FXL-9")
    # the runner never ran (stopped, broken or not deployed): the queue holds by itself
    assert (
        w.board.status("accept FXL-9") == "ready"
        and w.board.find("accept FXL-9")["assignee"] is None
    )
    assert w.board.status("FXL-10 · triage") == "todo"
    during = []

    def accept(ctx, repo, key):
        during.append(w.board.status("FXL-10 · triage"))  # still held while the suite runs
        return w.accept(ctx, repo, key)

    pipeline.finish_pass(w.ctx(accept=accept))
    assert during == ["todo"] and w.board.status("FXL-10 · triage") == "ready"


def test_acceptance_runs_once_per_finished_ticket(w):
    w.load("FXL-9", "FXL-10")
    pipeline.finish_pass(w.ctx())
    assert w.runs == []  # nothing has finished
    w.land("FXL-9")
    for _ in range(3):
        pipeline.finish_pass(w.ctx())
    assert w.runs == ["FXL-9"] and w.entry("FXL-9")["finished"]


def test_a_ticket_that_finished_while_the_runner_was_down_is_caught_up(w):
    w.load("FXL-9", "FXL-10")
    w.land("FXL-9")  # no pass at all until now
    ctx = w.ctx()
    pipeline.finish_pass(ctx)
    assert w.runs == ["FXL-9"] and ctx.events == ["finished: FXL-9"]


def test_a_new_load_waits_for_the_last_open_gate(w):
    w.load("FXL-9")
    w.load("FXL-10")  # its blocked_by is empty: without gates it would start beside FXL-9
    assert w.board.status("FXL-10 · triage") == "todo"
    gate = w.board.find("accept FXL-9")["id"]
    assert gate in w.board.find("FXL-10 · triage")["parents"]


def test_a_blocker_waits_on_the_gate_and_an_old_ticket_on_its_scribe(w):
    w.load("FXL-9")
    w.load("FXL-11", blocked_by={"FXL-11": ["FXL-9"]})
    assert w.board.find("accept FXL-9")["id"] in w.board.find("FXL-11 · triage")["parents"]
    old = json.loads(w.board(["create", "FXL-8 · scribe", "--assignee", "scribe"]))["id"]
    w.load("FXL-12", blocked_by={"FXL-12": ["FXL-8"]})
    assert old in w.board.find("FXL-12 · triage")["parents"]


def test_a_running_worker_card_makes_the_hidden_suite_wait(w):
    w.load("FXL-9")
    w.land("FXL-9")
    other = json.loads(w.board(["create", "OTHER-1 · implementer", "--assignee", "implementer"]))
    w.board.cards[other["id"]]["status"] = "running"
    pipeline.finish_pass(w.ctx())
    assert w.runs == [] and w.board.status("accept FXL-9") == "ready"
    w.board.cards[other["id"]]["status"] = "done"
    pipeline.finish_pass(w.ctx())
    assert w.runs == ["FXL-9"]


def test_a_suite_that_cannot_run_keeps_the_gate_shut_and_alerts_once(w):
    w.load("FXL-9", "FXL-10")
    w.land("FXL-9")
    w.fail = "docker is away"
    for _ in range(6):
        pipeline.finish_pass(w.ctx())
    assert w.board.status("FXL-10 · triage") == "todo" and not w.entry("FXL-9")["finished"]
    assert len(w.alerts) == 1 and "3 times" in w.alerts[0]
    w.fail = None
    pipeline.finish_pass(w.ctx())
    assert w.board.status("FXL-10 · triage") == "ready"


# --- regressions and release ---


def release(w, key):
    s = decisions.Settings("unused", "b", "f", REPO, 47, "o/r")
    applier = decisions.Applier(w.board, w.kit, s, lambda c: None, root=w.root)
    return applier.apply({"id": "D-20261127-9", "action": "release", "key": key, "reason": "r"})


def test_a_regression_holds_before_anything_is_published(w):
    w.load("FXL-9", "FXL-10")
    w.land("FXL-9")
    w.regressions = ["test/acc-a.test.js > one"]
    seen = {}
    real = evidence.queue_ticket

    def spy(ctx, entry):
        seen["held_recorded"] = w.entry("FXL-9")["held"]
        seen["next"] = w.board.status("FXL-10 · triage")
        real(ctx, entry)

    evidence.queue_ticket = spy
    try:
        ctx = w.ctx()
        pipeline.finish_pass(ctx)
    finally:
        evidence.queue_ticket = real
    assert seen == {"held_recorded": True, "next": "todo"}
    assert w.board.status("accept FXL-9") == "ready"  # the gate is the hold
    assert "hold: hidden regression after FXL-9" in ctx.events
    (item,) = publish.read_outbox(w.root)
    assert "REGRESSED" in item["comment"]
    assert "The queue holds" in item["files"]["docs/runs/FXL-9.md"]
    pipeline.finish_pass(w.ctx())
    assert w.board.status("FXL-10 · triage") == "todo" and w.runs == ["FXL-9"]
    w.load("FXL-12")  # a later load is held too
    assert w.board.status("FXL-12 · triage") == "todo"
    assert "held after a hidden regression" in release(w, "FXL-9")
    assert w.board.status("FXL-10 · triage") == "ready"


def test_release_cannot_open_a_gate_whose_suite_has_not_run(w):
    w.load("FXL-9", "FXL-10")
    w.land("FXL-9")
    with pytest.raises(HarnessError, match="no hold card"):
        release(w, "FXL-9")
    assert w.board.status("FXL-10 · triage") == "todo"


def test_a_gate_someone_else_completed_is_reported_and_dependents_are_held(w):
    w.load("FXL-9", "FXL-10")
    w.land("FXL-9")
    w.board(["complete", w.board.find("accept FXL-9")["id"]])  # not the runner
    w.regressions = ["x"]
    pipeline.finish_pass(w.ctx())
    assert w.board.status("FXL-10 · triage") == "todo"
    assert w.board.find("hold before FXL-10")["assignee"] is None
    (item,) = publish.read_outbox(w.root)
    assert "completed, and not by the runner" in item["files"]["docs/runs/FXL-9.md"]


def test_a_reset_drops_the_old_load(w):
    w.load("FXL-9")
    for c in list(w.board.cards.values()):
        c["status"] = "archived"
    pipeline.finish_pass(w.ctx())
    assert w.entry("FXL-9")["dropped"] and w.runs == []
    assert pipeline.open_gate(REPO, pipeline.board(w.board), w.root) is None


def test_relink_after_a_bounce_moves_the_wait_to_the_previous_gate(w, tmp_path):
    w.load("FXL-9", "FXL-10", "FXL-11")
    w.land("FXL-9")
    pipeline.finish_pass(w.ctx())
    w.board.block(w.board.find("FXL-10 · triage")["id"], "bounced")
    (line,) = queue.relink_bounced(w.board, w.root)
    parents = w.board.find("FXL-11 · triage")["parents"]
    assert w.board.find("accept FXL-9")["id"] in parents
    assert w.board.find("accept FXL-10")["id"] not in parents and "accept FXL-9" in line


# --- evidence and blocks ---


def poison_work(w):
    """Make everything a worker could write in the run folder lie, then make it unreadable."""
    run = w.kit / "work" / "runs" / "FXL-9"
    for name in ("gates.json", "review.json", "base.txt"):
        (run / name).write_text('{"passed": "POISON", "head": "POISON"}')
    os.chmod(run, 0)
    return run


def test_evidence_and_block_reports_read_nothing_from_a_work_folder(w):
    w.load("FXL-9", "FXL-10")
    w.land("FXL-9")
    pipeline.finish_pass(w.ctx())
    w.board.block(w.board.find("FXL-10 · triage")["id"], "needs a person")
    run = poison_work(w)
    try:
        # the same ticket again from the host records only
        md, patch = evidence.ticket_report(w.ctx(), w.entry("FXL-9"))
        pipeline.block_pass(w.ctx())
    finally:
        os.chmod(run, 0o755)
    assert "POISON" not in md and "Gates: passed **True**" in md and "0.5000" in md
    assert "FXL-9: change" in patch and "| planner | m |" in md
    block = [i for i in publish.read_outbox(w.root) if i["id"].startswith("block-")]
    assert "needs a person" in next(iter(block[0]["files"].values()))


def test_evidence_warns_when_the_mutation_run_gave_no_result(w):
    w.load("FXL-9")
    w.land("FXL-9")
    pipeline.finish_pass(w.ctx())
    warning = "**Warning:** the mutation run gave no result"
    assert warning not in evidence.ticket_report(w.ctx(), w.entry("FXL-9"))[0]
    failed = {"ran": True, "error": "stryker wrote no report (exit 1): x"}
    records.save("FXL-9", "gates", {"passed": True, "mutation": failed}, w.root)
    assert warning in evidence.ticket_report(w.ctx(), w.entry("FXL-9"))[0]


def test_one_block_report_per_block_event_and_again_for_a_re_block(w):
    w.load("FXL-9")
    triage = w.board.find("FXL-9 · triage")["id"]
    records.save("FXL-9", "gates", {"head": "7" * 40}, w.root)
    w.board.block(triage, "first")
    ctx = w.ctx()
    pipeline.block_pass(ctx)
    pipeline.block_pass(ctx)
    assert len(publish.read_outbox(w.root)) == 1 and len(ctx.events) == 1
    w.board(["unblock", triage])
    w.board.block(triage, "second @someone")  # re-blocked, even with no pass in between
    pipeline.block_pass(w.ctx())
    first, second = publish.read_outbox(w.root)
    text = next(iter(second["files"].values()))
    assert "second" in text and "7" * 40 in text and "needs_input" in text
    assert first["id"] != second["id"] and f"docs/runs/FXL-9-block-{triage}-2.md" in second["files"]


# --- publishing ---


class Remote:
    def __init__(self, tmp_path):
        self.path = tmp_path / "remote.git"
        work = tmp_path / "seed"
        subprocess.run(["git", "init", "-q", "-b", "reports", str(work)], check=True)
        self.victim = tmp_path / "victim"
        self.victim.mkdir()
        (work / "docs").mkdir()
        (work / "docs" / "runs").symlink_to(self.victim)  # a link planted on the branch
        git(work, "add", "-A")
        git(work, "commit", "-qm", "seed")
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(self.path)], check=True)

    def show(self, path):
        return git(self.path, "show", f"reports:{path}")


def queued(w, remote, item="ticket-x", files=None):
    tg = publish.Target(str(remote.path), "reports", "docs/runs", 47, "o/r")
    publish.enqueue(
        tg, item, files or {"docs/out/FXL-9.md": "evidence\n"}, "msg", "done", root=w.root
    )


def test_publishing_commits_once_and_comments_with_the_sha(w, tmp_path):
    remote = Remote(tmp_path)
    queued(w, remote)
    said = []
    assert publish.process(w.root, comment=lambda i, b: said.append(b)) == ["ticket-x"]
    assert remote.show("docs/out/FXL-9.md") == "evidence"
    sha = git(remote.path, "rev-parse", "--short=7", "reports")
    assert said == [f"done ({sha})"] and publish.read_outbox(w.root) == []


def test_a_link_on_the_branch_never_makes_the_host_write_elsewhere(w, tmp_path):
    remote = Remote(tmp_path)
    queued(w, remote, files={"docs/runs/FXL-9.md": "evidence\n"})
    publish.process(w.root, comment=lambda i, b: None, log=w.logs.append)
    assert list(remote.victim.iterdir()) == []


def test_three_failures_alert_once_and_nothing_is_held(w, tmp_path):
    remote = Remote(tmp_path)
    queued(w, remote)
    pushes = []

    def bad_comment(item, body):
        raise HarnessError("gh down")

    def push(item, root):
        pushes.append(1)
        return publish.commit_and_push(item, root)

    for _ in range(6):
        assert (
            publish.process(
                w.root, push=push, comment=bad_comment, alert=w.alerts.append, log=w.logs.append
            )
            == []
        )
    assert len(w.alerts) == 1 and len(pushes) == 1  # the commit is not repeated
    w.load("FXL-9", "FXL-10")
    w.land("FXL-9")
    pipeline.finish_pass(w.ctx())  # the pipeline carries on with publishing broken
    assert w.board.status("FXL-10 · triage") == "ready"
    assert publish.process(w.root, comment=lambda i, b: None, log=w.logs.append)[0] == "ticket-x"


def test_an_unreachable_remote_never_raises(w, tmp_path):
    tg = publish.Target(str(tmp_path / "nowhere"), "reports", "docs/runs", 47, "o/r")
    publish.enqueue(tg, "a", {"docs/a.md": "x"}, "m", None, root=w.root)
    assert publish.process(w.root, log=w.logs.append) == []


@pytest.mark.parametrize("bad", ["../x", "/etc/x", ".git/config", ""])
def test_a_bad_publish_path_is_refused(w, tmp_path, bad):
    tg = publish.Target("r", "b", "docs/runs", 47, "o/r")
    with pytest.raises(HarnessError):
        publish.enqueue(tg, "a", {bad: "x"}, "m", None, root=w.root)


# --- the state file ---


def test_the_state_file_matches_the_board_and_lists_models(w):
    w.load("FXL-9", "FXL-10")
    w.board.block(w.board.find("FXL-9 · triage")["id"], "why it stopped")
    json.loads(w.board(["create", "hold before FXL-11"]))
    profiles = lambda names: {"planner": {"default": "gpt-x", "fallbacks": ["q (a)"]}}  # noqa: E731
    ctx = w.ctx()
    assert statefile.update(ctx, pipeline.board(w.board), ["block: FXL-9 · triage"], profiles)
    state = json.loads(statefile.state_path(w.root).read_text())
    nine = state["tickets"][0]
    assert nine["key"] == "FXL-9" and nine["cards"]["FXL-9 · triage"] == "blocked"
    assert state["blocks"][0]["reason"] == "why it stopped" and state["holds"] == [
        "hold before FXL-11"
    ]
    assert state["profiles"]["planner"] == {"default": "gpt-x", "fallbacks": ["q (a)"]}
    (item,) = publish.read_outbox(w.root)
    text = item["files"]["docs/STATE.md"]
    assert "gpt-x" in text and "q (a)" in text and "why it stopped" in text
    assert item["comment"] is None


def test_state_is_rewritten_on_change_and_published_only_on_events(w):
    w.load("FXL-9")
    none = lambda names: {}  # noqa: E731
    statefile.update(w.ctx(), pipeline.board(w.board), [], none)
    publish.write_outbox([], w.root)
    assert not statefile.update(w.ctx(), pipeline.board(w.board), [], none)  # nothing changed
    w.board(["complete", w.board.find("FXL-9 · triage")["id"]])
    assert statefile.update(w.ctx(), pipeline.board(w.board), [], none)  # state.json, yes
    assert publish.read_outbox(w.root) == []  # STATE.md, no: no event
    statefile.update(w.ctx(), pipeline.board(w.board), ["decision applied D-1"], none)
    statefile.update(w.ctx(), pipeline.board(w.board), ["finished: FXL-9"], none)
    (item,) = publish.read_outbox(w.root)  # only the newest waits
    assert "finished: FXL-9" in item["files"]["docs/STATE.md"]


def test_model_listing_is_parsed():
    text = "- provider: a\n  model: m1\n  base_url: u\n- provider: b\n  model: m2\n"
    assert statefile.parse_models(text) == ["m1 (a)", "m2 (b)"]


def test_instructions_without_a_report(tmp_path):
    repo = tmp_path / "o"
    subprocess.run(["git", "init", "-q", "-b", "m", str(repo)], check=True)
    reports = repo / "docs" / "reports"
    reports.mkdir(parents=True)
    (reports / "D19-review.md").write_text("Report as `D19-done.md` with output.\n")
    (reports / "D20-review.md").write_text("Report as `D20-runner.md`.\n")
    (reports / "D19-done.md").write_text("x")
    (reports / "X-review.md").write_text("no report asked")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "r")
    assert statefile.unreported_instructions(repo, "HEAD", "docs") == ["D20-review.md"]


# --- scoring where no worker can see ---

SCORE_CFG = {
    "score": {
        "junit_style": "file", "hidden_glob": "*.test.js", "tests_dir": "test",
        "isolated_cmd": ["node", "run", "--outputFile={xml}"], "isolated_image": "img",
    },
    "commands": {"id_sep": " > "},
}  # fmt: skip
XML = (
    "<testsuites><testsuite>"
    '<testcase classname="test/acc-a.test.js" name="one"/>'
    "</testsuite></testsuites>"
)


class FakeDocker:
    def __init__(self, scratch, fail=False):
        self.calls, self.seen, self.fail, self.scratch = [], {}, fail, scratch

    def __call__(self, argv, timeout):
        self.calls.append(argv)
        if argv[1] == "run":
            mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
            tree = Path(mounts[0].split(":")[0])
            self.seen = {
                "mounts": mounts, "tree": tree, "mode": os.stat(self.scratch).st_mode & 0o777,
                "hidden": sorted(p.name for p in (tree / "test").glob("*.test.js")),
            }  # fmt: skip
            if self.fail:
                return 1, "boom"
            report = next(a.split("=", 1)[1] for a in argv if a.startswith("--outputFile="))
            (tree / Path(report).name).write_text(XML)
        return 0, ""


def score_world(tmp_path, commit_extra=None):
    w = World(tmp_path)
    (w.repo / "test").mkdir()
    (w.repo / "test" / "own.test.js").write_text("own")
    if commit_extra:
        commit_extra(w.repo)
    git(w.repo, "add", "-A")
    git(w.repo, "commit", "-qm", "tests")
    trusted.init_or_sync(w.repo, w.kit / "work", w.root)
    hidden = tmp_path / "state" / "acceptance"
    hidden.mkdir(parents=True)
    (hidden / "acc-a.test.js").write_text("HIDDEN CONTENT")
    return w, hidden


def run_score(w, hidden, docker, mounts=("/srv/lab",)):
    cfg = SCORE_CFG | {"host": {"container_mounts": [*mounts, str(w.kit)]}}
    return isolated.score(cfg, w.repo, hidden, w.root, docker)


def test_scoring_runs_in_its_own_container_with_no_network(tmp_path):
    w, hidden = score_world(tmp_path)
    docker = FakeDocker(isolated.scratch_root(w.root))
    sha, rows, names = run_score(w, hidden, docker)
    assert rows == [("test/acc-a.test.js > one", "pass")] and names == {"acc-a.test.js"}
    argv = next(c for c in docker.calls if c[1] == "run")
    assert argv[argv.index("--network") + 1] == "none" and "--cap-drop" in argv
    tree = docker.seen["tree"]
    assert docker.seen["mounts"] == [f"{tree}:/w"]  # the checkout and nothing else (no deps here)
    assert (
        docker.seen["hidden"] == ["acc-a.test.js", "own.test.js"] and docker.seen["mode"] == 0o700
    )
    assert isolated.scratch_root(w.root) in tree.parents and w.kit not in tree.parents
    # afterwards: gone, and nothing hidden was ever under work/
    assert list(isolated.scratch_root(w.root).iterdir()) == []
    assert not list((w.kit / "work").rglob("acc-*.test.js"))


def test_scoring_memory_is_2g_unless_the_configuration_says_otherwise(tmp_path):
    w, hidden = score_world(tmp_path)
    docker = FakeDocker(isolated.scratch_root(w.root))
    run_score(w, hidden, docker)
    argv = next(c for c in docker.calls if c[1] == "run")
    assert argv[argv.index("--memory") + 1] == "2g"
    cfg = SCORE_CFG | {"host": {"container_mounts": ["/srv/lab"]}}
    cfg["score"] = cfg["score"] | {"isolated_memory": "4g"}
    isolated.score(cfg, w.repo, hidden, w.root, docker)
    argv = [c for c in docker.calls if c[1] == "run"][-1]
    assert argv[argv.index("--memory") + 1] == "4g"


def test_scoring_memory_that_is_not_a_size_is_refused(tmp_path):
    w, hidden = score_world(tmp_path)
    cfg = SCORE_CFG | {"host": {"container_mounts": ["/srv/lab"]}}
    cfg["score"] = cfg["score"] | {"isolated_memory": "lots"}
    with pytest.raises(HarnessError, match="isolated_memory: 'lots'"):
        isolated.score(cfg, w.repo, hidden, w.root, FakeDocker(isolated.scratch_root(w.root)))


def test_the_dependency_folder_is_mounted_read_only(tmp_path):
    w, hidden = score_world(tmp_path)
    deps = tmp_path / "deps" / "node_modules"
    deps.mkdir(parents=True)
    docker = FakeDocker(isolated.scratch_root(w.root))
    cfg = SCORE_CFG | {"host": {"container_mounts": ["/srv/lab"]}}
    cfg = cfg | {"commands": {"id_sep": " > ", "deps_dir": str(deps)}}
    isolated.score(cfg, w.repo, hidden, w.root, docker)
    assert docker.seen["mounts"][1] == f"{deps.parent}:{deps.parent}:ro"


def test_an_installed_python_environment_is_mounted_read_only_at_its_own_path(tmp_path):
    w, hidden = score_world(tmp_path)
    env = tmp_path / "deps" / "recon-desk"
    env.mkdir(parents=True)
    docker = FakeDocker(isolated.scratch_root(w.root))
    cfg = SCORE_CFG | {"host": {"container_mounts": ["/srv/lab"]}}
    cfg["score"] = cfg["score"] | {"isolated_mounts": [str(env)]}
    isolated.score(cfg, w.repo, hidden, w.root, docker)
    tree = docker.seen["tree"]
    assert docker.seen["mounts"] == [f"{tree}:/w", f"{env}:{env}:ro"]
    assert not (tree / "node_modules").exists()  # nothing is linked into the checkout


def test_a_file_of_the_environment_is_mounted_read_only_at_the_path_named(tmp_path):
    w, hidden = score_world(tmp_path)
    users = tmp_path / "deps" / "recon-desk" / "passwd"
    users.parent.mkdir(parents=True)
    users.write_text("harness:x:1000:1000::/tmp:/bin/sh\n")
    docker = FakeDocker(isolated.scratch_root(w.root))
    cfg = SCORE_CFG | {"host": {"container_mounts": ["/srv/lab"]}}
    cfg["score"] = cfg["score"] | {"isolated_mounts": [f"{users}:/etc/passwd"]}
    isolated.score(cfg, w.repo, hidden, w.root, docker)
    assert docker.seen["mounts"][1] == f"{users}:/etc/passwd:ro"


def test_a_folder_given_a_path_to_mount_it_at_stops_the_run(tmp_path):
    w, hidden = score_world(tmp_path)
    docker = FakeDocker(isolated.scratch_root(w.root))
    cfg = SCORE_CFG | {"host": {"container_mounts": ["/srv/lab"]}}
    cfg["score"] = cfg["score"] | {"isolated_mounts": [f"{tmp_path}:/etc"]}
    with pytest.raises(HarnessError, match="isolated_mounts"):
        isolated.score(cfg, w.repo, hidden, w.root, docker)
    assert not any(c[1] == "run" for c in docker.calls)


@pytest.mark.parametrize(
    "bad", ["relative/path", "/no/such/folder/anywhere", 7, "/no/file:/etc/passwd"]
)
def test_an_extra_mount_that_is_not_an_existing_folder_stops_the_run(tmp_path, bad):
    w, hidden = score_world(tmp_path)
    docker = FakeDocker(isolated.scratch_root(w.root))
    cfg = SCORE_CFG | {"host": {"container_mounts": ["/srv/lab"]}}
    cfg["score"] = cfg["score"] | {"isolated_mounts": [bad]}
    with pytest.raises(HarnessError, match="isolated_mounts"):
        isolated.score(cfg, w.repo, hidden, w.root, docker)
    assert not any(c[1] == "run" for c in docker.calls)
    assert list(isolated.scratch_root(w.root).iterdir()) == []


def test_a_scratch_folder_the_worker_container_mounts_is_refused(tmp_path):
    w, hidden = score_world(tmp_path)
    docker = FakeDocker(isolated.scratch_root(w.root))
    with pytest.raises(HarnessError, match="container mounts"):
        run_score(w, hidden, docker, mounts=(str(w.root.parent),))
    assert not any(c[1] == "run" for c in docker.calls)


def test_no_isolated_command_means_no_run_at_all(tmp_path):
    w, hidden = score_world(tmp_path)
    with pytest.raises(HarnessError, match="isolated_cmd"):
        isolated.score({"host": {"container_mounts": ["/x"]}}, w.repo, hidden, w.root)


def test_a_failed_run_and_a_crashed_runs_folder_are_cleaned_up(tmp_path):
    w, hidden = score_world(tmp_path)
    parent = isolated.scratch_root(w.root)
    crashed = parent / "run-999999999-abc"
    (crashed / "tree" / "test").mkdir(parents=True)
    (crashed / "tree" / "test" / "acc-a.test.js").write_text("left behind")
    docker = FakeDocker(parent, fail=True)
    with pytest.raises(HarnessError, match="no junit report"):
        run_score(w, hidden, docker)
    assert list(parent.iterdir()) == []
    assert ["docker", "rm", "-f", "harness-score-999999999-abc"] in docker.calls


def test_cleanup_leaves_a_live_run_alone(tmp_path):
    parent = tmp_path / "scoring"
    mine = parent / f"run-{os.getpid()}-x"
    mine.mkdir(parents=True)
    assert isolated.cleanup_stale(parent, lambda a, t: (0, "")) == [] and mine.exists()


def test_a_repository_link_cannot_redirect_the_hidden_tests(tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()

    def plant(repo):
        subprocess.run(["rm", "-r", str(repo / "test")], check=True)
        (repo / "test").symlink_to(victim)

    w, hidden = score_world(tmp_path, plant)
    with pytest.raises(HarnessError):
        run_score(w, hidden, FakeDocker(isolated.scratch_root(w.root)))
    assert list(victim.iterdir()) == []


def test_a_committed_file_never_stands_in_for_a_hidden_one(tmp_path):
    w, hidden = score_world(tmp_path, lambda r: (r / "test" / "acc-a.test.js").write_text("fake"))
    seen = {}
    docker = FakeDocker(isolated.scratch_root(w.root))

    def spy(argv, timeout):
        out = docker(argv, timeout)
        if argv[1] == "run":
            seen["text"] = (docker.seen["tree"] / "test" / "acc-a.test.js").read_text()
        return out

    run_score(w, hidden, spy)
    assert seen["text"] == "HIDDEN CONTENT"


# --- alerts, units, config ---


def test_one_alert_per_run_of_failures(tmp_path):
    root, sent = tmp_path / "state" / "trusted", []
    assert alert.runner_failed(sent.append, "boom", root)
    assert not alert.runner_failed(sent.append, "boom again", root)
    alert.runner_recovered(root)
    assert alert.runner_failed(sent.append, "new failure", root) and len(sent) == 2


def test_an_alert_that_cannot_be_sent_is_tried_again(tmp_path):
    root = tmp_path / "state" / "trusted"

    def down(text):
        raise HarnessError("container down")

    with pytest.raises(HarnessError):
        alert.runner_failed(down, "x", root)
    sent = []
    assert alert.runner_failed(sent.append, "x", root) and sent


def test_alerts_carry_no_credential_but_keep_a_commit_sha():
    sha = "0f8acf41f0e5d76549c02f0a80ced235bee91bdc"
    out = alert.redact(f"token=abc123 key sk-ant-{'Z' * 40} at {sha} API_KEY: hunter2")
    assert "abc123" not in out and "Z" * 40 not in out and "hunter2" not in out and sha in out


def test_the_units_name_the_alert_and_run_host_code():
    import sys

    top = Path(__file__).parent.parent
    sys.path.insert(0, str(top / "tools"))
    from deploy_host_kit import alert_unit_text, unit_text

    kit = Path("/home/x/kit")
    assert "OnFailure=harness-reviewer-alert.service" in unit_text(kit)
    assert f"{kit}/.venv/bin/python -P -m harness.alert runner" in alert_unit_text(kit)
    assert (
        "OnFailure=harness-reviewer-alert.service"
        in (top / "systemd/harness-reviewer.service").read_text()
    )
    assert "harness.alert runner" in (top / "systemd/harness-reviewer-alert.service").read_text()


def test_the_reviewed_config_turns_the_pipeline_on():
    import tomllib

    from harness import repos

    top = Path(__file__).parent.parent
    host = tomllib.loads((top / "harness.host.toml").read_text())
    eff = repos.effective(host, Path("/srv/lab/agent-harness/work/fix-lens"), top)
    assert host["pipeline"]["enabled"] is True
    assert publish.target(eff, REPO).folder == "docs/agent-harness/fix-lens/runs"
    assert eff["score"]["isolated_cmd"][0] == "node" and copies.table(eff, REPO)
    assert "pipeline" not in tomllib.loads((top / "harness.toml").read_text())


def test_the_old_scorer_refuses_a_host_only_hidden_folder(tmp_path, monkeypatch):
    from harness import score

    monkeypatch.setattr(score.trusted, "TRUSTED_ROOT", tmp_path / "state" / "trusted")
    hidden = tmp_path / "state" / "acceptance" / "fix-lens"
    hidden.mkdir(parents=True)
    with pytest.raises(HarnessError, match="never copied under work/"):
        score.score({}, tmp_path / "work" / "fix-lens", hidden, tmp_path / "work")


def test_a_hand_placed_hold_is_an_event(w):
    w.load("FXL-9")
    none = lambda names: {}  # noqa: E731
    statefile.update(w.ctx(), pipeline.board(w.board), [], none)
    publish.write_outbox([], w.root)
    w.board(["create", "hold before FXL-10"])
    statefile.update(w.ctx(), pipeline.board(w.board), [], none)
    (item,) = publish.read_outbox(w.root)
    assert "holds now: hold before FXL-10" in item["files"]["docs/STATE.md"]


@pytest.mark.parametrize("broken", [False, True])
def test_a_runner_pass_finishes_and_reports_even_when_gate_work_fails(
    tmp_path, monkeypatch, broken
):
    """Through the real `_pass`: a failing gate step does not skip the pipeline steps."""
    from harness import gatekeeper, hostkit, reviewer

    seen = []
    cfg = tmp_path / "h.toml"
    cfg.write_text("[pipeline]\nenabled = true\n")
    monkeypatch.setattr(hostkit, "read_local", lambda p: {})
    monkeypatch.setattr(hostkit, "guard", lambda files, local: None)
    monkeypatch.setattr(reviewer, "KIT", tmp_path)
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(reviewer.queue, "relink_bounced", lambda k: [])

    def decide(c):
        seen.append("decisions")
        return ["rejected D-1: no"]

    monkeypatch.setattr(reviewer, "apply_decisions", decide)
    monkeypatch.setattr(reviewer.pipeline, "finish_pass", lambda ctx: seen.append("finish"))
    monkeypatch.setattr(
        reviewer, "report_pass", lambda ctx: seen.append(("report", list(ctx.events)))
    )
    monkeypatch.setattr(reviewer, "make_claude", lambda c, use_log: None)

    def gate_work(runner):
        seen.append("gate")
        if broken:
            raise HarnessError("board away")
        return "idle"

    monkeypatch.setattr(gatekeeper, "main_pass", gate_work)
    code, why = reviewer._pass(["--config", str(cfg)])
    if broken:
        assert code == 2 and seen == ["decisions", "finish", "gate", ("report", [])]
    else:
        # D19-code-review: decisions come before any acceptance run of the pass
        assert code == 0 and seen == ["decisions", "finish", "gate", "finish", ("report", [])]


def test_a_refresh_and_a_retire_pushed_together_land_before_the_pass_runs_anything(w, tmp_path):
    """Both are applied by one `run_pass`, so no acceptance run can fall between them."""
    from test_d15 import World
    from test_d19 import CFG as COPY_CFG
    from test_d19 import ONE, content

    d = World(tmp_path / "review")
    for name, text in content().items():
        path = d.origin / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(d.origin, "add", "-A")
    git(d.origin, "commit", "-qm", "content")
    commit = git(d.origin, "rev-parse", "HEAD")
    history = copies.home(d.root) / "acceptance-history/fix-lens.json"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text(json.dumps({"passed": [ONE], "runs": []}))
    d.write("D-20261127-1.json", {
        "id": "D-20261127-1", "action": "refresh_copies", "key": "FXL-9", "reason": "r",
        "commit": commit,
    })  # fmt: skip
    d.write("D-20261127-2.json", {
        "id": "D-20261127-2", "action": "retire_hidden", "key": "FXL-9", "reason": "r",
        "tests": [ONE],
    })  # fmt: skip
    applier = decisions.Applier(
        d.board, d.tmp / "kit", d.s, d.cleared.append, root=d.root, cfg=COPY_CFG,
        reading_writer=lambda p, b: None,
    )  # fmt: skip
    done = decisions.run_pass(applier, d.posted.append, d.logged.append)
    assert [x.split()[0] for _, x in done] == ["applied", "applied"]
    assert copies.read_state(d.root)["fix-lens"]["commit"] == commit
    assert json.loads(history.read_text())["passed"] == []
