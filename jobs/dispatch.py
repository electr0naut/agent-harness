#!/usr/bin/python3 -I
"""D26: the job launcher. Installed root-owned at /usr/local/lib/harness-jobs/dispatch.py and run
by a system timer as root. Standard library only: it must not import anything a user can edit.

It takes the oldest queued job that has no ledger entry, **writes the entry before anything runs**
(so a job is never run twice, and never retried by itself), starts `harness-job@<id>.service`,
which runs as the job user, waits for it, and records how it ended. One job at a time. The ledger
folder is root's: the job user cannot write it.

All jobs are one user, so what one job leaves must not become another's. A job whose work folder or
outbox **already exists** is refused: only another job could have made it. And when a job has ended
(its processes are gone with its unit) its outbox is **moved to `sealed/`**, which no job can write:
a later job cannot add to or change reports that are still waiting to be published.

From the queue it takes a file name that must be a job id, and the first 41 bytes of a plain file
that must be a commit sha. Nothing else.
"""

import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time

SPOOL = "/var/lib/harness-jobs"
WORK = "/home/harness-job/jobs"
ID_RE = re.compile(r"J-(\d{8})-([1-9]\d{0,3})")
UNIT = "harness-job@{}.service"


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def save(path, record):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".new-")
    with os.fdopen(fd, "w") as fh:
        json.dump(record, fh, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def claim(path, record):
    """Create the entry, or False when there already is one."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as fh:
        json.dump(record, fh, indent=1)
    return True


def read_commit(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a plain file")
        data = os.read(fd, 42)
    finally:
        os.close(fd)
    text = data.decode("ascii", "replace").removesuffix("\n")
    if not re.fullmatch(r"[0-9a-f]{40}", text):
        raise ValueError("not a commit sha")
    return text


def seal(spool, job):
    """Move the ended job's outbox out of every job's reach. Whatever is there is moved as it is
    (a link too: the reader refuses what is not a plain folder)."""
    source, target = os.path.join(spool, "outbox", job), os.path.join(spool, "sealed", job)
    if os.path.lexists(source) and not os.path.lexists(target):
        os.rename(source, target)


def prepared(spool, work, job):
    """The folders this job would use that already exist, in words; "" when there are none."""
    found = [
        what
        for what, path in (
            ("its work folder", os.path.join(work, job)),
            ("its outbox", os.path.join(spool, "outbox", job)),
            ("its sealed outbox", os.path.join(spool, "sealed", job)),
        )
        if os.path.lexists(path)
    ]
    return ", ".join(found)


def run(argv):
    p = subprocess.run(argv, capture_output=True, text=True, check=False)
    return p.returncode, p.stdout


def dispatch(spool=SPOOL, systemctl=run, say=print, work=WORK):
    queue, ledger = os.path.join(spool, "queue"), os.path.join(spool, "ledger")
    with open(os.path.join(ledger, ".lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            say("another launcher is running")
            return 0
        # an entry still "started" while nothing holds the lock: the launcher died or the machine
        # restarted. It is closed as interrupted and not run again.
        for name in sorted(os.listdir(ledger)):
            job = name.removesuffix(".json")
            if not name.endswith(".json") or not ID_RE.fullmatch(job):
                continue
            with open(os.path.join(ledger, name)) as fh:
                record = json.load(fh)
            if record.get("state") != "started":
                continue
            if systemctl(["systemctl", "is-active", UNIT.format(job)])[1].strip() in (
                "active", "activating",
            ):  # fmt: skip
                say(f"{job} is still running")
                return 0
            seal(spool, job)  # before the end is recorded: the runner reads it from there
            record.update(state="interrupted", ended_at=now(), result="unknown", exit=None)
            save(os.path.join(ledger, name), record)
        waiting = sorted(
            (n for n in os.listdir(queue) if ID_RE.fullmatch(n)),
            key=lambda n: (ID_RE.fullmatch(n)[1], int(ID_RE.fullmatch(n)[2])),
        )
        for job in waiting:
            path = os.path.join(ledger, f"{job}.json")
            if os.path.lexists(path):
                continue
            try:
                commit = read_commit(os.path.join(queue, job))
            except (OSError, ValueError) as exc:
                claim(path, {"state": "refused", "started_at": now(), "ended_at": now(),
                             "result": f"bad queue entry: {exc}", "exit": None})  # fmt: skip
                continue
            already = prepared(spool, work, job)
            if already:
                claim(path, {"state": "refused", "started_at": now(), "ended_at": now(),
                             "result": f"already there before the job ran: {already}",
                             "exit": None})  # fmt: skip
                say(f"{job}: refused, {already} already there")
                continue
            record = {"state": "started", "commit": commit, "started_at": now()}
            if not claim(path, record):
                continue
            say(f"{job}: starting")
            code, _ = systemctl(["systemctl", "start", "--wait", UNIT.format(job)])
            shown = systemctl(
                ["systemctl", "show", "-p", "Result", "-p", "ExecMainStatus", UNIT.format(job)]
            )[1]
            props = dict(x.split("=", 1) for x in shown.split() if "=" in x)
            ok = code == 0 and props.get("Result") == "success"
            seal(spool, job)  # before the end is recorded, and before any later job can start
            record.update(
                state="finished" if ok else "failed", ended_at=now(),
                result=props.get("Result", "unknown"), exit=props.get("ExecMainStatus"),
            )  # fmt: skip
            save(path, record)
            say(f"{job}: {record['state']}")
            return 0  # one job per launch
    return 0


if __name__ == "__main__":
    sys.exit(dispatch())
