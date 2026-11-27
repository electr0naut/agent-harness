"""D26: the runner's side of one-shot jobs. It queues job files from the published branch, posts
what happened to each, and publishes the reports a job leaves. It never runs one: the root-owned
launcher (`jobs/dispatch.py`) does, and only it writes the ledger.

**A job has no push to the review repository** (D26-signing-review, iii). It gets the branch as a
git bundle made from the runner's host-only mirror, and writes reports into its outbox folder. After
the job has ended, the runner copies from there to the branch only new `.md` files under the
reports folder whose names start with the job's id and do not contain "review" (a file so named is
what the reviewing session's instructions look like). Never a decision, a job file or the rules.

Spool (made by the owner's setup; while it is not there, jobs are off):

    <spool>/queue/<id>, <id>.bundle   the runner: the commit to check out, and the branch
    <spool>/ledger/<id>.json          only the launcher writes it; the runner reads it
    <spool>/outbox/<id>/              the running job writes it
    <spool>/sealed/<id>/              the launcher moves it here when the job has ended; no job can
                                      write it. Reports are read from here, and **nothing in it is
                                      trusted**
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import HarnessError, hostkit, publish, signing, trusted

ID_RE = re.compile(r"J-(\d{8})-([1-9]\d{0,3})")
MAX_BYTES = 64_000
MAX_REPORT_BYTES = 200_000
MAX_REPORTS = 10
# a report goes to GitHub, and a job can read its Claude token and its deploy key
CREDENTIAL_MARKS = ("sk-ant-", "PRIVATE KEY-----")
RAN = ("finished", "failed", "interrupted")  # ledger states of a job whose reports are read


@dataclass(frozen=True)
class Settings:
    folder: str  # job files on the published branch
    spool: Path
    reports: str = "docs/agent-harness/reports"  # the one folder a job's files can reach


def settings(cfg: dict) -> Settings | None:
    """From the host-only config. None while the table is missing or the spool has not been made."""
    t = cfg.get("jobs")
    if not t:
        return None
    try:
        s = Settings(str(t["dir"]).strip("/"), Path(t["spool"]), str(t["reports"]).strip("/"))
    except (KeyError, TypeError) as exc:
        raise HarnessError(f"[jobs] config is incomplete: {exc!r}") from exc
    made = all((s.spool / n).is_dir() for n in ("queue", "ledger", "outbox", "sealed"))
    return s if made else None


def state_path(root: Path | None = None) -> Path:
    return (root or trusted.TRUSTED_ROOT).parent / "jobs-state.json"


def _read_state(root: Path | None) -> dict:
    try:
        data = json.loads(state_path(root).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise HarnessError(f"jobs state is unreadable or corrupt: {exc}") from exc
    if not isinstance(data, dict):
        raise HarnessError("jobs state is corrupt: not an object")
    return data


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".new-")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o644)  # the launcher and the job read the queue
    os.replace(tmp, path)


def order(job_id: str) -> tuple[str, int]:
    m = ID_RE.fullmatch(job_id)
    return m.group(1), int(m.group(2))


def list_jobs(git, ref: str, folder: str) -> list[tuple[str, str, int]]:
    """(id, path, size) of every `<id>.md` plain file in the folder, oldest id first."""
    out = []
    for entry in git("ls-tree", "-l", "-z", ref, f"{folder}/").split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, kind, _sha, size = meta.split()
        stem = path.rsplit("/", 1)[-1].removesuffix(".md")
        if kind == "blob" and mode == "100644" and path.endswith(".md") and ID_RE.fullmatch(stem):
            out.append((stem, path, int(size)))
    return sorted(out, key=lambda x: order(x[0]))


def check_out_of_reach(s: Settings, mounts: list[str]) -> None:
    """No worker container may read a job's files or its bundle (which holds the hidden tests), so
    the spool must lie outside everything a container mounts. No recorded mounts: refused, since
    nothing can then be shown."""
    if not mounts:
        raise HarnessError("no container mounts are recorded: the job spool is not shown private")
    hostkit.check_not_mounted([s.spool], list(mounts))


def queue_pass(
    s: Settings,
    bare: Path,
    ref: str,
    git: Callable[..., str],
    post: Callable[[str], None],
    need: signing.Required | None,
    target: publish.Target,
    root: Path | None = None,
    log: Callable[[str], None] = print,
) -> None:
    """Queue every new job file, and post each start and end the launcher has recorded.

    A job file is accepted on the same footing as a decision file: with signing on, the commit that
    gave it its content must be signed. A refused id is recorded and never looked at again.
    """
    state = _read_state(root)

    def say(text: str) -> None:
        log(f"job {text}")
        try:
            post(f"job {text}")
        except (HarnessError, OSError) as exc:
            log(f"job: could not post the PR comment: {exc}")

    for job_id, path, size in list_jobs(git, ref, s.folder):
        if job_id in state or (s.spool / "ledger" / f"{job_id}.json").exists():
            continue
        why = signing.why_not_signed(bare, ref, path, need) if need else None
        if why is None and size > MAX_BYTES:
            why = f"the file is larger than {MAX_BYTES} bytes"
        if why:
            state[job_id] = {"rejected": why}
            _write(state_path(root), json.dumps(state, indent=1))
            say(f"{job_id} rejected, it will not run: {why}")
            continue
        head = git("rev-parse", ref).strip()
        # recorded before it is queued: a crash may lose a job, but never queues it twice
        state[job_id] = {"queued": head}
        _write(state_path(root), json.dumps(state, indent=1))
        _bundle(git, ref, s.spool / "queue" / f"{job_id}.bundle")  # before the id: it is complete
        _write(s.spool / "queue" / job_id, head + "\n")
        log(f"job {job_id} queued at {head[:12]}")

    for entry in sorted((s.spool / "ledger").glob("J-*.json")):
        job_id = entry.stem
        if not ID_RE.fullmatch(job_id):
            continue
        try:
            record = json.loads(entry.read_text())
            status = str(record["state"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log(f"job {job_id}: its ledger entry cannot be read: {exc}")
            continue
        mine = state.setdefault(job_id, {})
        told = mine.setdefault("told", [])
        stages = ["started"] if status == "started" else ["started", "ended"]
        for stage in stages:
            if stage in told:
                continue
            told.append(stage)  # saved first: a crash loses a comment, it never repeats one
            _write(state_path(root), json.dumps(state, indent=1))
            if stage == "started":
                say(f"{job_id} started at {_one_line(record.get('started_at'))}")
            else:
                # only now: while a job runs, its outbox is still being written
                # nothing for a job that was refused or never started, or that this runner did not
                # queue: whatever is in a folder of that name was not made by it
                reports = (
                    _publish_reports(s, job_id, git, ref, target, root)
                    if status in RAN and "queued" in mine
                    else "no report is read: the job did not run"
                )
                (s.spool / "queue" / f"{job_id}.bundle").unlink(missing_ok=True)
                say(
                    f"{job_id} ended: {_one_line(status)}, result "
                    f"{_one_line(record.get('result'))}, exit {_one_line(record.get('exit'))}; "
                    f"{reports}"
                )


def _bundle(git: Callable[..., str], ref: str, path: Path) -> None:
    """The published branch as one read-only file: the job needs no access to this host's mirror
    and no credential for the repository."""
    tmp = path.with_name(f".new-{path.name}")
    git("bundle", "create", "-q", str(tmp), ref)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def holds_credential(text: str) -> bool:
    return any(mark in text for mark in CREDENTIAL_MARKS)


def report_name_problem(job_id: str, name: str) -> str | None:
    if not re.fullmatch(re.escape(job_id) + r"(-[A-Za-z0-9._-]{1,80})?\.md", name):
        return "the name is not <job id>.md or <job id>-<words>.md"
    if "review" in name.lower():
        return "a job cannot write a file named like a review"
    return None


def read_outbox(spool: Path, job_id: str) -> tuple[dict[str, str], list[str]]:
    """({file name: text}, [refusals]) of what the job left. The job wrote everything here, and
    what is read is published: so nothing is followed. Each entry must be a plain file with a
    single name, owned by whoever owns the job's folder, opened inside that folder without
    following a link, and never read past the size limit."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        parent = os.open(spool / "sealed", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise HarnessError(f"the outbox cannot be opened: {exc.strerror}") from exc
    try:
        try:
            folder = os.open(job_id, flags | os.O_DIRECTORY, dir_fd=parent)
        except FileNotFoundError:
            return {}, []
        except OSError:
            return {}, ["the job's outbox is not a plain folder"]
    finally:
        os.close(parent)
    found: dict[str, str] = {}
    refused: list[str] = []
    try:
        owner = os.fstat(folder).st_uid
        names = sorted(os.listdir(folder))
        if len(names) > MAX_REPORTS:
            refused.append(
                f"more than {MAX_REPORTS} entries: only the first {MAX_REPORTS} are read"
            )
        for name in names[:MAX_REPORTS]:
            if holds_credential(name):  # a refusal is published too: the name is not repeated
                refused.append("a file whose name looks like it holds a credential")
                continue
            why = report_name_problem(job_id, name)
            if why:
                refused.append(f"{name[:100]!r}: {why}")
                continue
            try:
                fd = os.open(name, flags, dir_fd=folder)
            except OSError:
                refused.append(f"{name}: not a plain file")
                continue
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    refused.append(f"{name}: not a plain file")
                elif info.st_nlink != 1 or info.st_uid != owner:
                    refused.append(f"{name}: it has another name or another owner")
                else:
                    with os.fdopen(os.dup(fd), "rb") as fh:
                        data = fh.read(MAX_REPORT_BYTES + 1)
                    if len(data) > MAX_REPORT_BYTES:
                        refused.append(f"{name}: larger than {MAX_REPORT_BYTES} bytes")
                    else:
                        try:
                            text = data.decode("utf-8")
                        except UnicodeDecodeError:
                            refused.append(f"{name}: not UTF-8 text")
                        else:
                            if holds_credential(text):  # never the match: this line is published
                                refused.append(f"{name}: it looks like it holds a credential")
                            else:
                                found[name] = text
            finally:
                os.close(fd)
    finally:
        os.close(folder)
    return found, refused


def _publish_reports(
    s: Settings, job_id: str, git, ref: str, target: publish.Target, root: Path | None
) -> str:
    found, refused = read_outbox(s.spool, job_id)
    files = {}
    for name, text in found.items():
        path = f"{s.reports}/{name}"
        if git("ls-tree", "--name-only", ref, "--", f":(literal){path}").strip():
            refused.append(f"{name}: a report of that name is already on the branch")
        else:
            files[path] = text
    if files:
        publish.enqueue(target, f"job-{job_id}", files, f"job {job_id}: reports", None, root=root)
    said = f"reports queued: {', '.join(p.rsplit('/', 1)[-1] for p in files) or 'none'}"
    return said + (f"; refused: {'; '.join(_one_line(r) for r in refused)}" if refused else "")


def _one_line(value) -> str:
    return " ".join(str(value).split()).replace("@", "(at)").replace("`", "'")[:120]


def git_reader(bare: Path) -> Callable[..., str]:
    from .decisions import _git  # the mirror is the decisions mirror

    return lambda *a: _git(bare, *a)
