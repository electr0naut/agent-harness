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

from harness import HarnessError, decisions, jobs, proofrun, signing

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
        self.settings = jobs.Settings("docs/jobs", self.spool)

    def job(self, jid, key=None, text="do it\n"):
        return self.commit(f"docs/jobs/{jid}.md", text, key)

    def pass_(self):
        bare = decisions.fetch(self.s, self.root)
        jobs.queue_pass(
            self.settings, bare, decisions.REF, jobs.git_reader(bare), self.posted.append,
            signing.required(), self.root, self.logged.append,
        )  # fmt: skip

    def queued(self):
        return sorted(p.name for p in (self.spool / "queue").iterdir())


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
    assert w.posted[1:] == ["job J-20261128-1 ended: failed, result timeout (at)x, exit 1"]


def test_jobs_stay_off_until_the_owners_folders_exist(tmp_path):
    cfg = {"jobs": {"dir": "docs/jobs", "spool": str(tmp_path / "spool")}}
    assert jobs.settings(cfg) is None and jobs.settings({}) is None
    (tmp_path / "spool" / "queue").mkdir(parents=True)
    (tmp_path / "spool" / "ledger").mkdir()
    assert jobs.settings(cfg) is not None


# --- the launcher ---

SHA = "a" * 40


class Spool:
    def __init__(self, tmp_path, *ids, code=0, result="success", active="inactive"):
        self.dir = tmp_path
        (tmp_path / "queue").mkdir()
        (tmp_path / "ledger").mkdir()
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
        return dispatch.dispatch(str(self.dir), self.systemctl, lambda *_: None)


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
        dispatch.dispatch(str(s.dir), dies, lambda *_: None)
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
    unit = (TOP / "systemd" / "jobs" / "harness-job@.service").read_text()
    for line in ("User=harness-job", "NoNewPrivileges=yes", "TimeoutStartSec=2h",
                 "ProtectSystem=strict", "/run/docker.sock"):  # fmt: skip
        assert line in unit
    assert "SupplementaryGroups" not in unit
    perms = json.loads((TOP / "jobs" / "settings.json").read_text())["permissions"]
    assert perms["defaultMode"] == "dontAsk"
    assert {"Bash(sudo *)", "Bash(docker *)", "Bash(claude *)"} <= set(perms["deny"])
    assert not any("docker" in a or "sudo" in a for a in perms["allow"])
    assert "{ID}" in (TOP / "jobs" / "prompt.txt").read_text()
