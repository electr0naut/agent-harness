"""The trusted `main`: a bare repository on the host that the container cannot see.

Workers can run any ordinary git command in the work repository (and write its `.git`), so nothing
in it is trusted: not its `main`, not its hooks or config. The host therefore never runs git *in* a
work repo, except `fetch` (hooks disabled) and a hook-free `update-ref` to mirror `main` back. All
host-side reading (diff, show, worktrees) happens in this bare repo, whose config only the host can
write. Everything fails closed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from . import HarnessError, keys
from .gates import GIT_SAFE, trusted_main_copy

TRUSTED_ROOT = Path.home() / ".local" / "state" / "agent-harness" / "trusted"
_BRANCH = keys.BRANCH_RE


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *GIT_SAFE, *args], capture_output=True, text=True
    )
    if check and proc.returncode != 0:
        raise HarnessError(f"git {' '.join(args)} failed in {repo}: {proc.stderr.strip()}")
    return proc


def trusted_repo(work_repo: Path, root: Path | None = None) -> Path:
    return (root or TRUSTED_ROOT) / f"{work_repo.name}.git"


def ensure(work_repo: Path, root: Path | None = None) -> Path:
    """The trusted bare repo for `work_repo`, created empty if it does not exist yet."""
    trusted = trusted_repo(work_repo, root)
    if not trusted.exists():
        trusted.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", *GIT_SAFE, "init", "-q", "--bare", "-b", "main", str(trusted)],
            check=True,
            capture_output=True,
        )
    return trusted


def trusted_main(trusted: Path) -> str:
    if not trusted.is_dir():
        raise HarnessError(f"trusted repository {trusted} is missing; refusing to continue")
    proc = _git(trusted, "rev-parse", "--verify", "refs/heads/main", check=False)
    if proc.returncode != 0:
        raise HarnessError(f"trusted repository {trusted} has no main")
    return proc.stdout.strip()


def fetch_branch(trusted: Path, work_repo: Path, branch: str) -> str:
    """Copy `branch` from the work repo into `refs/incoming/<branch>`; return the commit sha."""
    if not _BRANCH.fullmatch(branch) and branch != "main":
        raise HarnessError(f"refusing to fetch branch {branch!r}")
    ref = f"refs/incoming/{branch}"
    _git(trusted, "fetch", "-q", "--no-tags", str(work_repo), f"+refs/heads/{branch}:{ref}")
    return _git(trusted, "rev-parse", ref).stdout.strip()


def has_commit(trusted: Path, sha: str) -> bool:
    return _git(trusted, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0


def write_copy(work_dir: Path, repo_name: str, sha: str) -> None:
    """The gates' hint of `repo_name`'s trusted main (the container can write it), one file per
    repository: one repository's load or approval must not change what another one's gates read."""
    copy = trusted_main_copy(work_dir, repo_name)
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text(sha + "\n")


def sync_work_main(work_repo: Path, sha: str) -> None:
    """Point the work repo's `main` at the trusted sha (workers start from it). Runs no hooks."""
    _git(work_repo, "update-ref", "refs/heads/main", sha)


def init_or_sync(work_repo: Path, work_dir: Path, root: Path | None = None) -> str:
    """At load time: create the trusted repo from the work repo's main, or reset the work repo to it."""  # noqa: E501
    trusted = trusted_repo(work_repo, root)
    if not trusted.exists():
        ensure(work_repo, root)
        _git(
            trusted, "fetch", "-q", "--no-tags", str(work_repo), "+refs/heads/main:refs/heads/main"
        )
        sha = trusted_main(trusted)
    else:
        sha = trusted_main(trusted)
        work_main = fetch_branch(trusted, work_repo, "main")
        if work_main != sha:
            ancestors = [
                _git(trusted, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0
                for a, b in ((work_main, sha), (sha, work_main))
            ]  # the work main is behind the trusted one, or a worker moved it ahead
            if not any(ancestors):
                raise HarnessError(
                    f"the work repo's main ({work_main[:10]}) is unrelated to the trusted repo "
                    f"({sha[:10]}). For a fresh run, delete {trusted} first."
                )
            sync_work_main(work_repo, sha)
    write_copy(work_dir, work_repo.name, sha)
    return sha


def approve(work_repo: Path, work_dir: Path, key: str, base: str, root: Path | None = None) -> None:
    """Move the trusted main to harness/<key>, then mirror it into the work repo."""
    trusted = trusted_repo(work_repo, root)
    old = trusted_main(trusted)
    if old != base:
        raise HarnessError(
            f"trusted main ({old[:10]}) is not the ticket's base ({base[:10]}): main moved, or the "
            "branch was not built from it"
        )
    new = fetch_branch(trusted, work_repo, f"harness/{key}")
    anc = _git(trusted, "merge-base", "--is-ancestor", old, new, check=False)
    if anc.returncode != 0:
        raise HarnessError(
            f"trusted main ({old[:10]}) is not an ancestor of harness/{key}; not fast-forwardable"
        )
    _git(trusted, "update-ref", "refs/heads/main", new, old)
    sync_work_main(work_repo, new)
    write_copy(work_dir, work_repo.name, new)
