"""D26: the runner's side of one-shot jobs. It queues job files from the published branch and posts
what happened to each. It never runs one: the root-owned launcher (`jobs/dispatch.py`) does, and
only it writes the ledger.

Spool (made by the owner's setup; while it is not there, jobs are off):

    <spool>/queue/<id>    written here by the runner: the commit to check out, 40 hex
    <spool>/ledger/<id>.json    written only by the launcher; the runner reads it
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import HarnessError, signing, trusted

ID_RE = re.compile(r"J-(\d{8})-([1-9]\d{0,3})")
MAX_BYTES = 64_000


@dataclass(frozen=True)
class Settings:
    folder: str  # job files on the published branch
    spool: Path


def settings(cfg: dict) -> Settings | None:
    """From the host-only config. None while the table is missing or the spool has not been made."""
    t = cfg.get("jobs")
    if not t:
        return None
    try:
        s = Settings(str(t["dir"]).strip("/"), Path(t["spool"]))
    except (KeyError, TypeError) as exc:
        raise HarnessError(f"[jobs] config is incomplete: {exc!r}") from exc
    return s if (s.spool / "queue").is_dir() and (s.spool / "ledger").is_dir() else None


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


def queue_pass(
    s: Settings,
    bare: Path,
    ref: str,
    git: Callable[..., str],
    post: Callable[[str], None],
    need: signing.Required | None,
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
            told.append(stage)
            _write(state_path(root), json.dumps(state, indent=1))
            if stage == "started":
                say(f"{job_id} started at {_one_line(record.get('started_at'))}")
            else:
                say(
                    f"{job_id} ended: {_one_line(status)}, result "
                    f"{_one_line(record.get('result'))}, exit {_one_line(record.get('exit'))}"
                )


def _one_line(value) -> str:
    return " ".join(str(value).split()).replace("@", "(at)").replace("`", "'")[:120]


def git_reader(bare: Path) -> Callable[..., str]:
    from .decisions import _git  # the mirror is the decisions mirror

    return lambda *a: _git(bare, *a)
