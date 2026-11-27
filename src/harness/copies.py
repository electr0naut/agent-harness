"""D19: the host copies of a repository's specification documents and hidden tests.

They used to be copied by hand, with nothing recording which version they were. Now the host runner
writes them from a named commit of the review repository (the `refresh_copies` decision), reading
blobs from its host-only bare mirror, and records the commit and a sha256 per file. Whoever reads a
copy (the review, the acceptance run) first checks it against that record and fails closed.

`[copies.<repo>]` in the reviewed host config names the source paths and the destinations; the
destinations are relative to the host-only state folder. `reading_copies` are paths inside the
container where workers read the design. Those are conveniences: a worker can edit them, and
nothing is enforced from them.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import HarnessError, trusted
from .gates import GIT_SAFE

# (container path of the file, its bytes) -> writes it inside the container as the worker user
ReadingWriter = Callable[[str, bytes], None]


class CopyError(HarnessError):
    """A host copy is missing, unrecorded or changed, or a refresh cannot be done."""


@dataclass
class Table:
    design: str  # path in the review repository
    design_to: str  # relative to the host state folder
    hidden: str  # folder in the review repository
    hidden_to: str  # relative to the host state folder
    hidden_glob: str
    history: str  # acceptance history, relative to the host state folder
    reading_container: str
    reading_copies: list[str]


def _relative(value: str, what: str) -> str:
    p = PurePosixPath(value)
    if not value or p.is_absolute() or ".." in p.parts:
        raise CopyError(f"[copies] {what} must be a relative path without '..': {value!r}")
    return str(p)


def table(cfg: dict, repo_name: str) -> Table | None:
    """The `[copies.<repo>]` table, or None when the repository has no recorded copies."""
    t = cfg.get("copies", {}).get(repo_name)
    if t is None:
        return None
    try:
        reading = [str(x) for x in t.get("reading_copies", [])]
        out = Table(
            design=_relative(t["design"], "design"),
            design_to=_relative(t["design_to"], "design_to"),
            hidden=_relative(t["hidden"], "hidden"),
            hidden_to=_relative(t["hidden_to"], "hidden_to"),
            hidden_glob=str(t["hidden_glob"]),
            history=_relative(t["history"], "history"),
            reading_container=str(t.get("reading_container", "hermes")),
            reading_copies=reading,
        )
    except (KeyError, TypeError) as exc:
        raise CopyError(f"[copies.{repo_name}] is incomplete: {exc!r}") from exc
    for path in out.reading_copies:
        if not path.startswith("/") or ".." in PurePosixPath(path).parts:
            raise CopyError(f"[copies] a reading copy must be an absolute path: {path!r}")
    return out


def home(root: Path | None = None) -> Path:
    """The host-only state folder (the parent of the trusted repositories)."""
    return (root or trusted.TRUSTED_ROOT).parent


def state_path(root: Path | None = None) -> Path:
    return home(root) / "copies-state.json"


def read_state(root: Path | None = None) -> dict:
    try:
        data = json.loads(state_path(root).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise CopyError(f"the record of host copies is unreadable or corrupt: {exc}") from exc
    if not isinstance(data, dict):
        raise CopyError("the record of host copies is corrupt: not an object")
    return data


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".copy-")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_hash(path: Path, label: str) -> str:
    if path.is_symlink() or not path.is_file():
        raise CopyError(f"the host copy {label} is missing or is not a regular file")
    return sha256(path.read_bytes())


def verify(cfg: dict, repo_name: str, root: Path | None = None) -> dict | None:
    """Check every recorded host copy of `repo_name`. None when the repository has no table.

    Returns {"commit", "design", "design_sha256", "hidden_files"}. No record, a changed or missing
    file, or an extra file among the hidden tests raises: an unverified copy is never used.
    """
    t = table(cfg, repo_name)
    if t is None:
        return None
    record = read_state(root).get(repo_name)
    if not record:
        raise CopyError(
            f"no record of the host copies for {repo_name}: apply a refresh_copies decision"
        )
    try:
        commit, files = record["commit"], dict(record["files"])
        want_design = files[t.design_to]
    except (KeyError, TypeError, ValueError) as exc:
        raise CopyError(f"the record of host copies for {repo_name} is corrupt: {exc!r}") from exc
    base = home(root)
    if _file_hash(base / t.design_to, t.design_to) != want_design:
        raise CopyError(f"the host copy {t.design_to} does not match the recorded sha256")
    folder = base / t.hidden_to
    prefix = t.hidden_to + "/"
    recorded = {k[len(prefix) :]: v for k, v in files.items() if k.startswith(prefix)}
    present = {p.name for p in folder.glob(t.hidden_glob)} if folder.is_dir() else set()
    if not recorded or present != set(recorded):
        odd = sorted(present ^ set(recorded))
        raise CopyError(f"the hidden test files differ from the record: {', '.join(odd) or 'none'}")
    for name, digest in recorded.items():
        if _file_hash(folder / name, prefix + name) != digest:
            raise CopyError(f"the host copy {prefix + name} does not match the recorded sha256")
    return {
        "commit": commit,
        "design": str(base / t.design_to),
        "design_sha256": want_design,
        "hidden_files": len(recorded),
    }


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *GIT_SAFE, *args], capture_output=True, check=False, timeout=60
    )


def is_ancestor(bare: Path, commit: str, ref: str) -> bool:
    """True when `commit` is in the fetched mirror and `ref` descends from it."""
    return (
        _git(bare, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0
        and _git(bare, "merge-base", "--is-ancestor", commit, ref).returncode == 0
    )


def blob(bare: Path, commit: str, path: str) -> bytes:
    """The bytes of the regular file `path` at `commit`. Nothing is checked out."""
    entry = _git(bare, "ls-tree", "-z", commit, "--", f":(literal){path}").stdout
    if not entry.startswith(b"100644 blob "):
        raise CopyError(f"{path} is missing at {commit[:12]}, or is not a regular file")
    got = _git(bare, "cat-file", "blob", f"{commit}:{path}")
    if got.returncode != 0:
        raise CopyError(f"{path} cannot be read at {commit[:12]}")
    return got.stdout


def _hidden_files(bare: Path, commit: str, t: Table) -> dict[str, bytes]:
    listing = _git(bare, "ls-tree", "-z", "--name-only", commit, "--", f"{t.hidden}/")
    if listing.returncode != 0:
        raise CopyError(f"{t.hidden} cannot be listed at {commit[:12]}")
    names = [
        p.decode("utf-8", "strict").rsplit("/", 1)[-1] for p in listing.stdout.split(b"\0") if p
    ]
    mine = sorted(n for n in names if fnmatch.fnmatchcase(n, t.hidden_glob))
    if not mine:
        raise CopyError(f"no hidden test file ({t.hidden_glob}) in {t.hidden} at {commit[:12]}")
    return {n: blob(bare, commit, f"{t.hidden}/{n}") for n in mine}


def docker_writer(container: str) -> ReadingWriter:
    """Write inside the container as `hermes`. Not from the host: those folders belong to the
    workers, and a link planted there must not make the host write somewhere else."""

    def write(path: str, data: bytes) -> None:
        folder = str(PurePosixPath(path).parent)
        script = 'set -e; mkdir -p "$1"; cat > "$1/.reading-copy"; mv -f "$1/.reading-copy" "$2"'
        p = subprocess.run(
            ["docker", "exec", "-i", "--user", "hermes", container, "sh", "-c", script,
             "sh", folder, path],
            input=data, capture_output=True, check=False, timeout=60,
        )  # fmt: skip
        if p.returncode != 0:
            err = p.stderr.decode("utf-8", "replace").strip()[-200:]
            raise CopyError(f"could not write the reading copy {path}: {err}")

    return write


def refresh(
    t: Table,
    repo_name: str,
    bare: Path,
    ref: str,
    commit: str,
    decision_id: str,
    write_reading: ReadingWriter,
    root: Path | None = None,
) -> dict:
    """Replace the host copies of `repo_name` with the files at `commit`, and record them.

    `commit` must be an ancestor of the fetched branch head `ref`. Everything is read before
    anything is written, so a missing file changes nothing. The workers' reading copies are written
    first: if that fails, the host copies and their record are left as they were.
    """
    if _git(bare, "cat-file", "-e", f"{commit}^{{commit}}").returncode != 0:
        raise CopyError(f"commit {commit[:12]} is not in the fetched branch")
    if _git(bare, "merge-base", "--is-ancestor", commit, ref).returncode != 0:
        raise CopyError(f"commit {commit[:12]} is not an ancestor of the branch head")
    design = blob(bare, commit, t.design)
    if not design.strip():
        raise CopyError(f"{t.design} is empty at {commit[:12]}")
    hidden = _hidden_files(bare, commit, t)
    state = read_state(root)  # a corrupt record: stop before anything is written
    for path in t.reading_copies:
        write_reading(path, design)
    base = home(root)
    final = base / t.hidden_to
    final.parent.mkdir(parents=True, exist_ok=True)
    fresh = Path(tempfile.mkdtemp(prefix=".hidden-new-", dir=final.parent))
    for name, data in hidden.items():
        (fresh / name).write_bytes(data)
    old = final.parent / f".hidden-old-{fresh.name[-8:]}"
    if final.exists():
        os.rename(final, old)
    os.rename(fresh, final)
    shutil.rmtree(old, ignore_errors=True)
    _write_atomic(base / t.design_to, design)
    files = {t.design_to: sha256(design)}
    files.update({f"{t.hidden_to}/{n}": sha256(d) for n, d in hidden.items()})
    # written last: a crash before this leaves copies that do not match the record, which blocks
    state[repo_name] = {
        "commit": commit,
        "decision": decision_id,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "files": files,
    }
    _write_atomic(state_path(root), json.dumps(state, indent=1).encode())
    return {"commit": commit, "hidden_files": len(hidden), "design_sha256": files[t.design_to]}
