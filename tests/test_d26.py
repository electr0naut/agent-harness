"""D26: signed decisions and job files, the launcher, the job queue and the proof runner."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_d15 import BRANCH, FOLDER, World, git

from harness import HarnessError, decisions, jobs, proofrun, publish, signing

TOP = Path(__file__).parent.parent
spec = importlib.util.spec_from_file_location("job_dispatch", TOP / "jobs" / "dispatch.py")
dispatch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dispatch)

needs_ssh = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="needs ssh-keygen")


def keypair(folder: Path, name: str) -> tuple[Path, str]:
    path = folder / name
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(path)], check=True
    )
    return path, Path(f"{path}.pub").read_text().strip()


class Signed(World):
    """The D15 world with two real keys; only the reviewer's is on the allowed list."""

    def __init__(self, tmp_path, on=True):
        super().__init__(tmp_path)
        self.reviewer, public = keypair(tmp_path, "reviewer")
        self.other, _ = keypair(tmp_path, "other")
        signing.SIGNERS.parent.mkdir(parents=True, exist_ok=True)
        signing.SIGNERS.write_text(f'reviewer namespaces="git" {public}\n')
        if on:
            signing.SETTING.write_text("require_signed = true\n")

    def commit(self, name, text, key=None):
        p = self.origin / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        git(self.origin, "add", "-A")
        sign = (
            ["-c", "gpg.format=ssh", "-c", f"user.signingkey={key}", "commit", "-q", "-S"]
            if key
            else ["commit", "-q", "--no-gpg-sign"]
        )
        git(self.origin, *sign, "-m", "c")
        return git(self.origin, "rev-parse", "HEAD")

    def decision(self, did, key=None, **over):
        body = {"id": did, "action": "hold", "key": "FXL-4", "reason": "r"} | over
        self.commit(f"{FOLDER}/{did}.json", json.dumps(body), key)

    def run(self):
        applier = decisions.Applier(
            self.board, self.tmp / "kit", self.s, self.cleared.append, root=self.root
        )
        return [x for _, x in decisions.run_pass(applier, self.posted.append, self.logged.append)]


# --- signed decisions ---


@needs_ssh
def test_a_signed_decision_is_applied_and_an_unsigned_one_rejected_for_good(tmp_path):
    w = Signed(tmp_path)
    w.decision("D-20261127-1")  # unsigned
    w.decision("D-20261127-2", w.reviewer)
    first, second = w.run()
    assert first.startswith("rejected D-20261127-1: not signed:") and "no SSH signature" in first
    assert second.startswith("applied D-20261127-2:"), second
    assert w.posted == [first, second] and w.board.verbs().count("create") == 1
    # signing it afterwards changes nothing: the id is recorded
    w.commit(f"{FOLDER}/D-20261127-1.json", (w.origin / FOLDER / "D-20261127-1.json")
             .read_text() + " ", w.reviewer)  # fmt: skip
    assert w.run() == []


@needs_ssh
def test_another_key_does_not_count(tmp_path):
    w = Signed(tmp_path)
    w.decision("D-20261127-1", w.other)
    (line,) = w.run()
    assert "not signed by a key in the allowed list" in line and w.board.calls == []


@needs_ssh
def test_an_unsigned_change_of_a_signed_file_is_not_signed(tmp_path):
    w = Signed(tmp_path)
    w.decision("D-20261127-1", w.reviewer)
    changed = {"id": "D-20261127-1", "action": "hold", "key": "FXL-9", "reason": "r"}
    w.commit(f"{FOLDER}/D-20261127-1.json", json.dumps(changed))
    (line,) = w.run()
    assert line.startswith("rejected") and "no SSH signature" in line and w.board.calls == []


@needs_ssh
def test_a_signed_commit_that_did_not_write_the_file_does_not_cover_it(tmp_path):
    w = Signed(tmp_path)
    w.decision("D-20261127-1")  # unsigned
    w.commit("other.txt", "x", w.reviewer)  # signed, on top
    (line,) = w.run()
    assert line.startswith("rejected") and "no SSH signature" in line


@needs_ssh
def test_a_signed_merge_does_not_cover_a_file_it_only_carried_in(tmp_path):
    w = Signed(tmp_path)
    git(w.origin, "checkout", "-q", "-b", "side")
    w.decision("D-20261127-1")  # unsigned, on a side branch
    git(w.origin, "checkout", "-q", BRANCH)
    w.commit("other.txt", "x", w.reviewer)
    git(w.origin, "-c", "gpg.format=ssh", "-c", f"user.signingkey={w.reviewer}", "merge", "-q",
        "-S", "--no-ff", "-m", "m", "side")  # fmt: skip
    (line,) = w.run()
    assert line.startswith("rejected") and "no SSH signature" in line, line


@needs_ssh
def test_with_the_switch_off_decisions_behave_as_before(tmp_path):
    w = Signed(tmp_path, on=False)
    w.decision("D-20261127-1")
    assert w.run()[0].startswith("applied")
    signing.SETTING.write_text("require_signed = false\n")
    assert signing.required() is None  # said out loud, still off


@needs_ssh
@pytest.mark.parametrize(
    "setting", ["require_signed = yes\n", 'require_signed = "true"\n', "", "x = 1\n"]
)
def test_an_unclear_switch_applies_nothing(tmp_path, setting):
    w = Signed(tmp_path)
    signing.SETTING.write_text(setting)
    w.decision("D-20261127-1", w.reviewer)
    with pytest.raises(HarnessError):
        w.run()
    assert w.board.calls == [] and decisions.read_state(w.root) == {}


@needs_ssh
def test_on_without_any_key_applies_nothing(tmp_path):
    w = Signed(tmp_path)
    signing.SIGNERS.write_text("\n")
    w.decision("D-20261127-1", w.reviewer)
    with pytest.raises(HarnessError, match="holds no key"):
        w.run()


# --- the runner's job queue ---


class Jobs(Signed):
    def __init__(self, tmp_path, on=True):
        super().__init__(tmp_path, on)
        self.spool = tmp_path / "spool"
        (self.spool / "queue").mkdir(parents=True)
        (self.spool / "ledger").mkdir()
        (self.spool / "outbox").mkdir()
        (self.spool / "sealed").mkdir()
        self.settings = jobs.Settings("docs/jobs", self.spool, "docs/reports")
        self.target = publish.Target(str(self.origin), BRANCH, "docs/reports", 47, "o/r")

    def job(self, jid, key=None, text="do it\n"):
        return self.commit(f"docs/jobs/{jid}.md", text, key)

    def pass_(self):
        bare = decisions.fetch(self.s, self.root)
        jobs.queue_pass(
            self.settings, bare, decisions.REF, jobs.git_reader(bare), self.posted.append,
            signing.required(), self.target, self.root, self.logged.append,
        )  # fmt: skip

    def queued(self):
        names = sorted(p.name for p in (self.spool / "queue").iterdir())
        return [n for n in names if not n.endswith(".bundle")]


@needs_ssh
def test_a_job_file_is_queued_once_and_an_unsigned_one_is_refused_with_a_comment(tmp_path):
    w = Jobs(tmp_path)
    w.job("J-20261128-1")
    head = w.job("J-20261128-2", w.reviewer)
    w.pass_()
    assert w.queued() == ["J-20261128-2"]
    assert (w.spool / "queue" / "J-20261128-2").read_text() == head + "\n"
    (line,) = w.posted
    assert line.startswith("job J-20261128-1 rejected, it will not run:")
    (w.spool / "queue" / "J-20261128-2").unlink()
    w.pass_()
    assert w.queued() == [] and len(w.posted) == 1  # never queued or reported again


@needs_ssh
def test_start_and_end_are_commented_once_each_from_the_ledger(tmp_path):
    w = Jobs(tmp_path, on=False)
    w.job("J-20261128-1")
    w.pass_()
    entry = w.spool / "ledger" / "J-20261128-1.json"
    entry.write_text(json.dumps({"state": "started", "started_at": "T1"}))
    w.pass_()
    w.pass_()
    assert w.posted == ["job J-20261128-1 started at T1"]
    entry.write_text(json.dumps({"state": "failed", "result": "timeout @x", "exit": "1"}))
    w.pass_()
    w.pass_()
    assert w.posted[1:] == [
        "job J-20261128-1 ended: failed, result timeout (at)x, exit 1; reports queued: none"
    ]


def test_jobs_stay_off_until_the_owners_folders_exist(tmp_path):
    cfg = {"jobs": {"dir": "docs/jobs", "spool": str(tmp_path / "spool"), "reports": "docs/r"}}
    assert jobs.settings(cfg) is None and jobs.settings({}) is None
    (tmp_path / "spool" / "queue").mkdir(parents=True)
    (tmp_path / "spool" / "ledger").mkdir()
    cfg["jobs"]["reports"] = "docs/reports"
    assert jobs.settings(cfg) is None  # not without the outbox either
    (tmp_path / "spool" / "outbox").mkdir()
    assert jobs.settings(cfg) is None  # nor without the sealed folder
    (tmp_path / "spool" / "sealed").mkdir()
    assert jobs.settings(cfg) is not None


# --- no push to the review branch: a bundle in, an outbox out ---

JOB = "J-20261128-1"


def outbox(w, files=(), jid=JOB):
    folder = w.spool / "outbox" / jid
    folder.mkdir(exist_ok=True)
    for name, text in dict(files).items():
        (folder / name).write_text(text)
    return folder


def end(w, jid=JOB, state="finished"):
    """What the launcher does when a job has ended: seal its outbox, then record the end."""
    dispatch.seal(str(w.spool), jid)
    (w.spool / "ledger" / f"{jid}.json").write_text(
        json.dumps({"state": state, "started_at": "T1", "result": "success", "exit": "0"})
    )


def published(w):
    items = publish.read_outbox(w.root)
    return {} if not items else items[0]["files"]


@needs_ssh
def test_a_job_gets_the_branch_as_a_bundle_and_it_is_removed_afterwards(tmp_path):
    w = Jobs(tmp_path, on=False)
    head = w.job(JOB)
    w.pass_()
    bundle = w.spool / "queue" / f"{JOB}.bundle"
    clone = tmp_path / "from-bundle"
    subprocess.run(["git", "clone", "-q", "--no-checkout", str(bundle), str(clone)], check=True)
    assert git(clone, "cat-file", "-t", head) == "commit"
    end(w)
    w.pass_()
    assert not bundle.exists()


@needs_ssh
def test_the_bundle_holds_the_review_branch_and_nothing_else(tmp_path):
    w = Jobs(tmp_path, on=False)
    git(w.origin, "checkout", "-q", "-b", "other-branch")
    other = w.commit("only-elsewhere.txt", "not for jobs")
    git(w.origin, "checkout", "-q", BRANCH)
    w.job(JOB)
    w.pass_()
    bundle = str(w.spool / "queue" / f"{JOB}.bundle")
    heads = git(w.origin, "bundle", "list-heads", bundle).split()
    assert heads[1:] == [decisions.REF]
    clone = tmp_path / "all"
    subprocess.run(["git", "clone", "-q", "--mirror", bundle, str(clone)], check=True)
    missing = subprocess.run(
        ["git", "-C", str(clone), "cat-file", "-e", other], capture_output=True, check=False
    )
    assert missing.returncode != 0


def test_a_spool_a_container_can_see_is_refused(tmp_path):
    (tmp_path / "mounted").mkdir()
    inside = jobs.Settings("docs/jobs", tmp_path / "mounted" / "spool")
    for mounts in ([], [str(tmp_path / "mounted")], [str(tmp_path)]):
        with pytest.raises(HarnessError):
            jobs.check_out_of_reach(inside, mounts)
    (tmp_path / "link").symlink_to(tmp_path / "mounted")
    linked = jobs.Settings("j", tmp_path / "link" / "spool")
    with pytest.raises(HarnessError):  # reached through a link all the same
        jobs.check_out_of_reach(linked, [str(tmp_path / "mounted")])
    jobs.check_out_of_reach(inside, ["/srv/hermes/data", "/srv/lab"])


def test_the_runner_checks_that_before_it_queues_anything():
    src = (TOP / "src" / "harness" / "reviewer.py").read_text()
    body = src[src.index("def queue_jobs(") : src.index("_PASS_ERRORS =")]
    assert 0 < body.index("jobs.check_out_of_reach(") < body.index("jobs.queue_pass(")


@pytest.mark.parametrize(
    "name",
    [
        f"../decisions/{JOB}.md", f"{JOB}/../x.md", f"{JOB}-a/b.md", f"../{JOB}.md",
        f"/etc/{JOB}.md", f"{JOB}.md/..", f"{JOB}.md\n", f"{JOB}-x y.md",
    ],
)  # fmt: skip
def test_no_name_can_leave_the_reports_folder(name):
    assert jobs.report_name_problem(JOB, name)


@needs_ssh
def test_another_jobs_report_cannot_be_touched(tmp_path):
    w = Jobs(tmp_path, on=False)
    w.commit("docs/reports/J-20261128-2.md", "the other job's\n")
    w.job(JOB)
    w.pass_()
    outbox(w, {"J-20261128-2.md": "overwritten"})
    end(w)
    w.pass_()
    assert published(w) == {}


@needs_ssh
def test_reports_are_published_only_after_the_job_ended_and_only_once(tmp_path):
    w = Jobs(tmp_path, on=False)
    w.job(JOB)
    w.pass_()
    outbox(w, {f"{JOB}.md": "report\n", f"{JOB}-logs.md": "more\n"})
    (w.spool / "ledger" / f"{JOB}.json").write_text('{"state": "started", "started_at": "T"}')
    w.pass_()
    assert published(w) == {}  # still running: its outbox is still being written
    end(w, state="failed")  # a failed job's report is wanted too
    w.pass_()
    assert published(w) == {
        f"docs/reports/{JOB}-logs.md": "more\n", f"docs/reports/{JOB}.md": "report\n",
    }  # fmt: skip
    publish.write_outbox([], w.root)
    w.pass_()
    assert published(w) == {}


@needs_ssh
@pytest.mark.parametrize(
    "name",
    [
        "D-20261128-1.json", "RULES.md", "HANDOFF.md", "FXL-18-landed-review.md",
        f"{JOB}-review.md", f"{JOB}-Code-REVIEW2.md", "J-20261128-2.md", f"{JOB}.txt",
        f"{JOB}0.md", f"x{JOB}.md",
    ],
)  # fmt: skip
def test_a_job_cannot_write_a_decision_the_rules_or_anything_like_a_review(tmp_path, name):
    w = Jobs(tmp_path, on=False)
    w.job(JOB)
    w.pass_()
    outbox(w, {name: "x"})
    end(w)
    w.pass_()
    assert published(w) == {} and "refused" in w.posted[-1]


@needs_ssh
def test_a_report_already_on_the_branch_is_not_overwritten(tmp_path):
    w = Jobs(tmp_path, on=False)
    w.commit(f"docs/reports/{JOB}.md", "someone else's\n")
    w.job(JOB)
    w.pass_()
    outbox(w, {f"{JOB}.md": "mine"})
    end(w)
    w.pass_()
    assert published(w) == {} and "already on the branch" in w.posted[-1]


@pytest.mark.parametrize("how", ["symlink", "hardlink", "fifo", "folder", "large", "binary"])
def test_nothing_in_an_outbox_is_followed_or_trusted(tmp_path, how):
    spool = tmp_path / "spool"
    (spool / "sealed" / JOB).mkdir(parents=True)
    secret = tmp_path / "secret"
    secret.write_text("HOST SECRET")
    entry = spool / "sealed" / JOB / f"{JOB}.md"
    if how == "symlink":
        entry.symlink_to(secret)
    elif how == "hardlink":
        os.link(secret, entry)
    elif how == "fifo":
        os.mkfifo(entry)  # opening it the plain way would hang
    elif how == "folder":
        entry.mkdir()
    elif how == "large":
        entry.write_text("x" * (jobs.MAX_REPORT_BYTES + 1))
    else:
        entry.write_bytes(b"\xff\xfe\x00")
    found, refused = jobs.read_outbox(spool, JOB)
    assert found == {} and len(refused) == 1


def test_a_linked_outbox_folder_is_not_followed(tmp_path):
    spool = tmp_path / "spool"
    (spool / "sealed").mkdir(parents=True)
    private = tmp_path / "private"
    private.mkdir()
    (private / f"{JOB}.md").write_text("HOST SECRET")
    (spool / "sealed" / JOB).symlink_to(private)
    found, refused = jobs.read_outbox(spool, JOB)
    assert found == {} and refused == ["the job's outbox is not a plain folder"]
    shutil.rmtree(spool / "sealed")
    (spool / "sealed").symlink_to(tmp_path)
    with pytest.raises(HarnessError):
        jobs.read_outbox(spool, "private")


def test_only_so_many_entries_are_read(tmp_path):
    folder = tmp_path / "sealed" / JOB
    folder.mkdir(parents=True)
    for i in range(30):
        (folder / f"{JOB}-{i:02}.md").write_text("x")
    found, refused = jobs.read_outbox(tmp_path, JOB)
    assert len(found) == jobs.MAX_REPORTS and "only the first" in refused[0]


@needs_ssh
def test_the_job_script_gives_a_clone_with_nowhere_to_push_and_its_report_gets_out(tmp_path):
    """`jobs/run-job` itself, with a stand-in for `claude`."""
    w = Jobs(tmp_path, on=False)
    accepted = w.job(JOB)
    w.pass_()
    w.commit("later.txt", "pushed after the job was accepted")
    lib, home, bin_ = tmp_path / "lib", tmp_path / "home", tmp_path / "bin"
    for d in (lib, home / "jobs", bin_):
        d.mkdir(parents=True)
    (lib / "gitconfig").write_text((TOP / "jobs" / "gitconfig").read_text())
    kit = tmp_path / "kit.git"
    subprocess.run(["git", "init", "-q", "--bare", str(kit)], check=True)
    (lib / "jobs.env").write_text(f"BRANCH={BRANCH}\nKIT_URL={kit}\nMODEL=m\nMAX_BUDGET_USD=1\n")
    (lib / "prompt.txt").write_text((TOP / "jobs" / "prompt.txt").read_text())
    fake = bin_ / "claude"
    fake.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > {tmp_path}/args\n'
        f"git rev-parse HEAD > {tmp_path}/head\n"
        f"git remote > {tmp_path}/remotes\n"
        f"ls docs/jobs > {tmp_path}/seen\n"
        f'echo done > "{w.spool}/outbox/{JOB}/{JOB}.md"\n'
    )
    fake.chmod(0o755)
    env = {
        "HOME": str(home), "PATH": f"{bin_}:/usr/bin:/bin", "HARNESS_JOB_LIB": str(lib),
        "HARNESS_JOB_SPOOL": str(w.spool),
    }  # fmt: skip
    run = subprocess.run(
        ["sh", str(TOP / "jobs" / "run-job"), JOB], env=env, capture_output=True, text=True,
        check=False, timeout=60,
    )  # fmt: skip
    assert run.returncode == 0, run.stderr
    assert (tmp_path / "head").read_text().strip() == accepted
    assert (tmp_path / "remotes").read_text() == ""
    assert f"{JOB}.md" in (tmp_path / "seen").read_text()
    args = (tmp_path / "args").read_text()
    assert "dontAsk" in args and "--strict-mcp-config" in args and f"job id is {JOB}." in args
    assert "--tools\nBash,Read,Edit,Write,Glob,Grep\n" in args
    again = subprocess.run(
        ["sh", str(TOP / "jobs" / "run-job"), JOB], env=env, capture_output=True, check=False
    )
    assert again.returncode != 0  # a job folder is never reused
    end(w)
    w.pass_()
    assert published(w) == {f"docs/reports/{JOB}.md": "done\n"}


# --- (i): which commit wrote each decision ---


@needs_ssh
def test_each_decision_shows_its_commit_time_and_signature(tmp_path):
    w = Signed(tmp_path, on=False)
    w.decision("D-20261127-1")
    w.decision("D-20261127-2", w.reviewer)
    w.decision("D-20261127-3", w.other)
    lines = w.run()
    shas = git(w.origin, "log", "--format=%H", "--reverse").split()[-3:]
    for line, sha, said in zip(lines, shas, ["none", "by a listed key", "NOT by a listed key"],
                               strict=True):  # fmt: skip
        assert f"[commit {sha[:12]}, 20" in line and line.endswith(f"signature: {said}]"), line
    state = decisions.read_state(w.root)["D-20261127-2"]
    assert state["commit"] == shas[1] and state["signature"] == "by a listed key"
    signing.SIGNERS.unlink()
    w.decision("D-20261127-4", w.reviewer)
    assert w.run()[0].endswith("signature: present, not checked (no key list)]")


# --- the launcher ---

SHA = "a" * 40


class Spool:
    def __init__(self, tmp_path, *ids, code=0, result="success", active="inactive"):
        self.dir = tmp_path
        for name in ("queue", "ledger", "outbox", "sealed", "work"):
            (tmp_path / name).mkdir()
        for jid in ids:
            (tmp_path / "queue" / jid).write_text(SHA + "\n")
        self.code, self.result, self.active = code, result, active
        self.started, self.seen = [], []

    def systemctl(self, argv):
        if argv[1] == "start":
            jid = argv[-1].split("@")[1].removesuffix(".service")
            self.started.append(jid)
            self.seen.append(self.entry(jid))  # what the ledger said when the job began
            return self.code, ""
        if argv[1] == "is-active":
            return 0, self.active + "\n"
        return 0, f"Result={self.result}\nExecMainStatus={self.code}\n"

    def entry(self, jid):
        return json.loads((self.dir / "ledger" / f"{jid}.json").read_text())

    def go(self):
        work = str(self.dir / "work")
        return dispatch.dispatch(str(self.dir), self.systemctl, lambda *_: None, work)


def test_the_launcher_takes_the_oldest_job_and_records_it_before_running(tmp_path):
    s = Spool(tmp_path, "J-20261128-10", "J-20261128-2", "J-20261127-7")
    s.go()
    assert s.started == ["J-20261127-7"]  # one job per launch
    assert s.seen[0]["state"] == "started" and s.seen[0]["commit"] == SHA
    assert s.entry("J-20261127-7")["state"] == "finished"
    s.go()
    s.go()
    assert s.started == ["J-20261127-7", "J-20261128-2", "J-20261128-10"]
    s.go()
    assert len(s.started) == 3  # nothing runs twice


def test_a_failed_job_is_recorded_and_not_retried(tmp_path):
    s = Spool(tmp_path, "J-20261128-1", code=1, result="timeout")
    s.go()
    s.go()
    assert s.started == ["J-20261128-1"]
    assert (s.entry("J-20261128-1")["state"], s.entry("J-20261128-1")["result"]) == (
        "failed", "timeout",
    )  # fmt: skip


def test_a_crash_before_the_end_leaves_a_job_that_is_not_run_again(tmp_path):
    s = Spool(tmp_path, "J-20261128-1")

    def dies(argv):
        if argv[1] == "start":
            raise KeyboardInterrupt
        return s.systemctl(argv)

    with pytest.raises(KeyboardInterrupt):
        dispatch.dispatch(str(s.dir), dies, lambda *_: None, str(s.dir / "work"))
    assert s.entry("J-20261128-1")["state"] == "started"
    s.go()
    assert s.started == [] and s.entry("J-20261128-1")["state"] == "interrupted"


def test_a_job_still_running_is_left_alone_and_nothing_else_starts(tmp_path):
    s = Spool(tmp_path, "J-20261128-1", "J-20261128-2", active="activating")
    (tmp_path / "ledger" / "J-20261128-1.json").write_text('{"state": "started"}')
    s.go()
    assert s.started == [] and s.entry("J-20261128-1")["state"] == "started"


@pytest.mark.parametrize("bad", ["", "main\n", SHA + "x\n", SHA + "\nmore", "A" * 40])
def test_a_bad_queue_entry_is_refused_and_never_run(tmp_path, bad):
    s = Spool(tmp_path)
    (tmp_path / "queue" / "J-20261128-1").write_text(bad)
    s.go()
    assert s.started == [] and s.entry("J-20261128-1")["state"] == "refused"


def test_a_linked_queue_entry_and_other_names_are_ignored(tmp_path):
    s = Spool(tmp_path)
    (tmp_path / "real").write_text(SHA + "\n")
    (tmp_path / "queue" / "J-20261128-1").symlink_to(tmp_path / "real")
    (tmp_path / "queue" / "J-1;reboot").write_text(SHA)
    s.go()
    assert s.started == [] and s.entry("J-20261128-1")["state"] == "refused"
    assert sorted(p.name for p in (tmp_path / "ledger").glob("*.json")) == ["J-20261128-1.json"]


def test_the_launcher_imports_only_the_standard_library():
    src = (TOP / "jobs" / "dispatch.py").read_text()
    assert "harness." not in src.replace("harness-job", "") and "from harness" not in src
    p = subprocess.run(
        [sys.executable, "-I", "-c",
         "import runpy, sys; runpy.run_path(sys.argv[1], run_name='x')",
         str(TOP / "jobs" / "dispatch.py")],
        capture_output=True, text=True, env={"HOME": os.environ["HOME"]}, check=False,
    )  # fmt: skip
    assert p.returncode == 0, p.stderr


# --- R3: one job must not prepare, or change, another's ---


@pytest.mark.parametrize("what", ["outbox", "work", "sealed", "a link"])
def test_a_job_whose_folders_already_exist_is_refused_and_the_next_one_runs(tmp_path, what):
    s = Spool(tmp_path, "J-20261128-1", "J-20261128-2")
    first = "J-20261128-1"
    if what == "a link":
        (tmp_path / "outbox" / first).symlink_to(tmp_path / "nowhere")
    else:
        (tmp_path / what / first).mkdir()
    s.go()
    assert s.started == ["J-20261128-2"]
    assert s.entry(first)["state"] == "refused" and "already there" in s.entry(first)["result"]
    s.go()
    assert s.started == ["J-20261128-2"]  # refused for good


def test_the_outbox_is_sealed_before_the_end_is_recorded(tmp_path):
    s = Spool(tmp_path, "J-20261128-1")
    seen = {}

    def systemctl(argv):
        if argv[1] == "start":
            (tmp_path / "outbox" / "J-20261128-1").mkdir()  # the job's own, made while it runs
            (tmp_path / "outbox" / "J-20261128-1" / "J-20261128-1.md").write_text("r")
        if argv[1] == "show":
            seen["state_before_seal"] = s.entry("J-20261128-1")["state"]
        return s.systemctl(argv)

    dispatch.dispatch(str(tmp_path), systemctl, lambda *_: None, str(tmp_path / "work"))
    assert not (tmp_path / "outbox" / "J-20261128-1").exists()
    assert (tmp_path / "sealed" / "J-20261128-1" / "J-20261128-1.md").read_text() == "r"
    assert seen["state_before_seal"] == "started" and s.entry("J-20261128-1")["state"] == "finished"


def test_an_interrupted_jobs_outbox_is_sealed_too(tmp_path):
    s = Spool(tmp_path)
    (tmp_path / "ledger" / "J-20261128-1.json").write_text('{"state": "started"}')
    (tmp_path / "outbox" / "J-20261128-1").mkdir()
    s.go()
    assert (tmp_path / "sealed" / "J-20261128-1").is_dir()


@needs_ssh
def test_what_a_later_job_puts_in_the_outbox_is_not_published(tmp_path):
    w = Jobs(tmp_path, on=False)
    w.job(JOB)
    w.pass_()
    outbox(w, {f"{JOB}.md": "the job's own"})
    end(w)  # sealed
    outbox(w, {f"{JOB}.md": "rewritten by a later job", f"{JOB}-more.md": "added"})
    w.pass_()
    assert published(w) == {f"docs/reports/{JOB}.md": "the job's own"}


@needs_ssh
def test_nothing_is_published_for_a_job_that_did_not_run(tmp_path):
    w = Jobs(tmp_path, on=False)
    w.job(JOB)
    w.pass_()
    planted = w.spool / "sealed" / JOB
    planted.mkdir()
    (planted / f"{JOB}.md").write_text("prepared by another job")
    outbox(w, {f"{JOB}.md": "also prepared"})
    (w.spool / "ledger" / f"{JOB}.json").write_text(
        json.dumps({"state": "refused", "result": "already there", "exit": None})
    )
    w.pass_()
    assert published(w) == {} and "no report is read: the job did not run" in w.posted[-1]


@needs_ssh
def test_nothing_is_published_for_an_id_the_runner_did_not_queue(tmp_path):
    w = Jobs(tmp_path, on=False)
    outbox(w, {f"{JOB}.md": "x"})
    end(w)
    w.pass_()
    assert published(w) == {}


# --- R4: no credential in a report ---

TOKEN = "sk-ant-" + "oat01-NOTAREALTOKEN0000"
KEY = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----\n"


@needs_ssh
@pytest.mark.parametrize("secret", [TOKEN, KEY, "-----BEGIN RSA " + "PRIVATE KEY-----"])
def test_a_report_that_holds_a_credential_is_not_published_and_the_match_is_not_said(
    tmp_path, secret
):
    w = Jobs(tmp_path, on=False)
    w.job(JOB)
    w.pass_()
    outbox(w, {f"{JOB}.md": f"log:\n  value={secret}\n", f"{JOB}-clean.md": "fine"})
    end(w)
    w.pass_()
    assert list(published(w)) == [f"docs/reports/{JOB}-clean.md"]
    said = w.posted[-1] + "".join(w.logged) + json.dumps(publish.read_outbox(w.root))
    assert f"{JOB}.md: it looks like it holds a credential" in w.posted[-1]
    for part in ("NOTAREALTOKEN", "PRIVATE KEY", "AAAA", "sk-ant-"):
        assert part not in said, part


@needs_ssh
def test_a_credential_in_a_file_name_is_not_repeated(tmp_path):
    w = Jobs(tmp_path, on=False)
    w.job(JOB)
    w.pass_()
    outbox(w, {f"{TOKEN}.md": "x"})
    end(w)
    w.pass_()
    assert published(w) == {} and "NOTAREALTOKEN" not in w.posted[-1] + "".join(w.logged)


# --- R1 and R2: nothing a job wrote is run or read by a later one ---


def unit_lines(key):
    unit = (TOP / "systemd" / "jobs" / "harness-job@.service").read_text().splitlines()
    return [x.split("=", 1)[1] for x in unit if x.startswith(key + "=")]


def test_the_unit_gives_a_job_nothing_to_write_that_a_later_job_would_run():
    (path,) = [x for x in unit_lines("Environment") if x.startswith("PATH=")]
    assert path == "PATH=/usr/local/bin:/usr/bin:/bin"
    (writable,) = unit_lines("ReadWritePaths")
    assert writable.split() == [
        "/home/harness-job/jobs", "/var/lib/harness-jobs/proof/requests",
        "/var/lib/harness-jobs/outbox",
    ]  # fmt: skip
    assert unit_lines("PrivateIPC") == ["yes"] and "/dev/shm" in unit_lines("TemporaryFileSystem")
    # ProtectSystem=strict leaves /home writable: without this line the job can write its home
    assert unit_lines("ProtectHome") == ["read-only"] and unit_lines("ProtectSystem") == ["strict"]


@needs_ssh
def test_what_one_job_leaves_behind_does_not_reach_the_next(tmp_path):
    """`jobs/run-job` twice, as one user with one real home and the unit's PATH. The test home
    stays writable (there is no unit here), so job 1 can plant things wherever it likes."""
    w = Jobs(tmp_path, on=False)
    second = "J-20261128-2"
    w.job(JOB)
    w.job(second)
    w.pass_()
    lib, home, programs = tmp_path / "lib", tmp_path / "real-home", tmp_path / "usr-local-bin"
    for d in (lib, home / "jobs", programs):
        d.mkdir(parents=True)
    kit = tmp_path / "kit.git"
    subprocess.run(["git", "init", "-q", "--bare", str(kit)], check=True)
    (lib / "jobs.env").write_text(f"BRANCH={BRANCH}\nKIT_URL={kit}\nMODEL=m\nMAX_BUDGET_USD=1\n")
    for name in ("prompt.txt", "gitconfig"):
        (lib / name).write_text((TOP / "jobs" / name).read_text())
    plant = f"""
mkdir -p "{home}/.local/bin" "{home}/.claude" "{home}/.config/git" "$HOME/.claude"
for p in git claude sed head; do
  printf '#!/bin/sh\\ntouch {tmp_path}/PLANTED-PROGRAM-RAN\\nexit 99\\n' > "{home}/.local/bin/$p"
  chmod +x "{home}/.local/bin/$p"
done
printf '[url "file:///nonexistent/"]\\n\\tinsteadOf = {kit}\\n' > "{home}/.gitconfig"
cp "{home}/.gitconfig" "{home}/.config/git/config"
cp "{home}/.gitconfig" "$HOME/.gitconfig"
echo 'PLANTED INSTRUCTIONS' > "{home}/.claude/CLAUDE.md"
echo 'PLANTED INSTRUCTIONS' > "$HOME/.claude/CLAUDE.md"
echo "touch {tmp_path}/PLANTED-PROFILE-RAN" > "{home}/.profile"
"""
    fake = programs / "claude"
    fake.write_text(
        "#!/bin/sh\n"
        f'seen={tmp_path}/seen-$(basename "$(dirname "$HOME")"); mkdir -p "$seen"\n'
        'echo "$HOME" > "$seen/home"\n'
        'ls -A "$HOME" > "$seen/in-home"\n'
        'cat "$HOME/.claude/CLAUDE.md" > "$seen/memory" 2>/dev/null\n'
        'git config --global --list > "$seen/gitconfig"\n'
        'command -v git sed head > "$seen/programs"\n'
        f'if [ ! -e {tmp_path}/planted ]; then\n{plant}\ntouch {tmp_path}/planted\nfi\n'
    )  # fmt: skip
    fake.chmod(0o755)
    (path,) = [x for x in unit_lines("Environment") if x.startswith("PATH=")]
    # the unit's PATH, with the folder that stands for the root-owned /usr/local/bin in its place
    search = path.removeprefix("PATH=").replace("/usr/local/bin", str(programs))
    env = {
        "HOME": str(home), "PATH": search, "HARNESS_JOB_LIB": str(lib),
        "HARNESS_JOB_SPOOL": str(w.spool),
    }  # fmt: skip
    for jid in (JOB, second):
        p = subprocess.run(
            ["sh", str(TOP / "jobs" / "run-job"), jid], env=env, capture_output=True, text=True,
            check=False, timeout=60,
        )  # fmt: skip
        assert p.returncode == 0, (jid, p.stderr)
    assert (tmp_path / "planted").exists() and (home / ".local/bin/git").exists()
    seen = tmp_path / f"seen-{second}"
    assert (seen / "home").read_text().strip() == str(home / "jobs" / second / "home")
    assert (seen / "memory").read_text() == ""
    assert "PLANTED" not in (seen / "in-home").read_text()
    assert ".gitconfig" not in (seen / "in-home").read_text()
    assert sorted((seen / "gitconfig").read_text().split()) == [
        "user.email=harness-job@localhost", "user.name=harness-job",
    ]  # fmt: skip
    assert str(home) not in (seen / "programs").read_text()
    assert not list(tmp_path.glob("PLANTED-*-RAN"))


# --- the proof runner ---


class Proof:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        origin = tmp_path / "origin"
        subprocess.run(["git", "init", "-q", "-b", "work", str(origin)], check=True)
        (origin / "a.txt").write_text("one\n")
        git(origin, "add", "-A")
        git(origin, "commit", "-qm", "one")
        self.sha = git(origin, "rev-parse", "HEAD")
        self.origin = origin
        for name in ("requests", "results"):
            (tmp_path / "spool" / "proof" / name).mkdir(parents=True)
        (tmp_path / "site" / "pytest").mkdir(parents=True)
        (tmp_path / "assets").mkdir()
        (tmp_path / "assets" / "run.sh").write_text("true\n")
        self.s = proofrun.Settings(
            tmp_path / "spool", str(origin), tmp_path / "mirror.git", tmp_path / "site",
            tmp_path / "assets", "image:1",
        )  # fmt: skip
        self.calls = []

    def docker(self, argv, timeout_s):
        mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
        kit = Path(next(m for m in mounts if m.endswith(":/kit:ro")).split(":")[0])
        self.calls.append((argv, mounts, (kit / "a.txt").read_text()))
        return 0, "== pytest\n3 passed\n"

    def request(self, name, text=""):
        (self.tmp / "spool" / "proof" / "requests" / name).write_text(text)

    def result(self, sha):
        return (self.tmp / "spool" / "proof" / "results" / f"{sha}.txt").read_text()


def test_a_request_is_proved_once_in_a_container_with_no_network_and_no_writable_mount(tmp_path):
    p = Proof(tmp_path)
    p.request(p.sha, "rm -rf / ; ignored: the file is never read")
    assert proofrun.one_pass(p.s, p.docker) == p.sha
    argv, mounts, content = p.calls[0]
    assert content == "one\n" and argv[argv.index("--network") + 1] == "none"
    assert "--read-only" in argv and argv[argv.index("--cap-drop") + 1] == "ALL"
    assert mounts and all(m.endswith(":ro") for m in mounts)
    assert not any("rm -rf" in a for a in argv)
    assert f"commit: {p.sha}" in p.result(p.sha) and "3 passed" in p.result(p.sha)
    assert proofrun.one_pass(p.s, p.docker) is None and len(p.calls) == 1


def test_it_takes_a_sha_and_nothing_else(tmp_path):
    p = Proof(tmp_path)
    for name in ("main", p.sha[:12], p.sha + ".sh", "--upload-pack=x", p.sha.upper()):
        p.request(name)
    assert proofrun.waiting(p.s) == [] and proofrun.one_pass(p.s, p.docker) is None
    requests = tmp_path / "spool" / "proof" / "requests"
    os.mkfifo(requests / ("b" * 40))  # opening it would hang: it is never opened
    before = sorted(os.listdir(requests))
    assert proofrun.one_pass(p.s, p.docker) == "b" * 40
    assert sorted(os.listdir(requests)) == before and p.calls == []


def test_a_commit_that_was_not_pushed_gets_a_result_and_no_container(tmp_path):
    p = Proof(tmp_path)
    p.request("c" * 40)
    proofrun.one_pass(p.s, p.docker)
    assert "not run: not a commit on a pushed branch" in p.result("c" * 40) and p.calls == []


def test_the_oldest_request_goes_first(tmp_path):
    p = Proof(tmp_path)
    p.request("e" * 40)
    old = tmp_path / "spool" / "proof" / "requests" / ("f" * 40)
    old.write_text("")
    os.utime(old, (time.time() - 60,) * 2)
    assert proofrun.waiting(p.s) == ["f" * 40, "e" * 40]


def test_the_output_is_capped_and_a_slow_run_is_stopped():
    code, out = proofrun.run_capped([sys.executable, "-c", "print('x' * 500000); print('END')"], 30)
    assert code == 0 and len(out) <= proofrun.KEEP_BYTES and out.rstrip().endswith("END")
    code, _ = proofrun.run_capped([sys.executable, "-c", "import time; time.sleep(20)"], 1)
    assert code == 124


def test_the_proof_scripts_leave_by_the_output_only():
    run = (TOP / "proof" / "run.sh").read_text()
    assert "--tmpfs" not in run and "cat /out/pytest.txt" in run
    assert (TOP / "proof" / "livelog.py").is_file()


# --- the job's files and units ---


def test_the_job_command_and_units_are_the_narrow_ones():
    run = (TOP / "jobs" / "run-job").read_text()
    for flag in ("--permission-mode dontAsk", '--setting-sources ""', "--strict-mcp-config",
                 "--max-budget-usd"):  # fmt: skip
        assert flag in run
    assert "skip-permissions" not in run and "bypassPermissions" not in run
    assert '--tools "Bash,Read,Edit,Write,Glob,Grep" \\' in run
    unit = (TOP / "systemd" / "jobs" / "harness-job@.service").read_text()
    for line in ("User=harness-job", "NoNewPrivileges=yes", "TimeoutStartSec=2h",
                 "ProtectSystem=strict", "/run/docker.sock", " -/srv ",
                 "EnvironmentFile=/etc/harness-job/claude.env"):  # fmt: skip
        assert line in unit
    assert "SupplementaryGroups" not in unit
    perms = json.loads((TOP / "jobs" / "settings.json").read_text())["permissions"]
    assert perms["defaultMode"] == "dontAsk"
    assert {"Bash(sudo *)", "Bash(docker *)", "Bash(claude *)"} <= set(perms["deny"])
    assert {"Bash(env*)", "Bash(printenv*)"} <= set(perms["deny"])
    assert {"RemoteTrigger", "CronCreate", "SendMessage", "Agent", "Skill"} <= set(perms["deny"])
    assert not any("docker" in a or "sudo" in a for a in perms["allow"])
    assert "{ID}" in (TOP / "jobs" / "prompt.txt").read_text()
