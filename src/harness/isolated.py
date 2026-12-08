"""D20: score the hidden tests where no worker can see them.

Until D20 the hidden tests were copied into a checkout under `work/prove/`, which the worker user in
the Hermes container can read. Now the checkout is made in a host-only folder that the container
does not mount, and the tests run in a **separate, throwaway container** with no network, which
mounts only that checkout and the dependency folder (read-only). A folder owned by another user
would need `sudo` and a second account; the container needs neither, and it is how the bake-offs
were already scored.

The code under test is worker-written and runs in the same process as the hidden tests. Isolation
keeps the tests away from the worker's container; it cannot stop code from seeing the tests while
they run it, or from faking a result.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path

from . import HarnessError, hostkit, trusted
from .gates import GIT_SAFE, deps_dir

PREFIX = "run-"
NAME = "harness-score-"
# argv -> (exit code, output). Tests replace it; nothing else runs docker here.
Docker = Callable[[list[str], int], tuple[int, str]]


def docker_run(argv: list[str], timeout_s: int) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout_s}s"
    return p.returncode, p.stdout + p.stderr


def scratch_root(root: Path | None = None) -> Path:
    return (root or trusted.TRUSTED_ROOT).parent / "scoring"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def cleanup_stale(parent: Path, docker: Docker = docker_run) -> list[str]:
    """Remove what a crashed run left: folders (and containers) whose process is gone."""
    gone = []
    if not parent.is_dir():
        return gone
    for d in sorted(parent.glob(f"{PREFIX}*")):
        parts = d.name.split("-")
        if len(parts) >= 3 and parts[1].isdigit() and _alive(int(parts[1])):
            continue
        docker(["docker", "rm", "-f", NAME + d.name[len(PREFIX) :]], 60)
        shutil.rmtree(d, ignore_errors=True)
        gone.append(d.name)
    return gone


def _checkout(repo: Path, sha: str, dest: Path) -> None:
    """The files of `sha` as plain files. No worktree, so nothing in the repository points here."""
    p = subprocess.run(
        ["git", "-C", str(repo), *GIT_SAFE, "archive", "--format=tar", sha],
        capture_output=True,
        check=False,
    )
    if p.returncode != 0:
        raise HarnessError(f"git archive of {sha[:10]} failed: {p.stderr.decode()[-200:]}")
    dest.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
            tar.extractall(dest, filter="data")  # refuses links and paths that leave `dest`
    except tarfile.TarError as exc:
        raise HarnessError(f"unsafe content in {sha[:10]}: {exc}") from exc


def default_image(docker: Docker = docker_run) -> str:
    """The image the Hermes container runs: it has the same Node and the same libraries."""
    code, out = docker(["docker", "inspect", "-f", "{{.Image}}", "hermes"], 60)
    if code != 0 or not out.strip():
        raise HarnessError(f"cannot find the scoring image: {out[-200:]}")
    return out.strip().splitlines()[-1]


def score(
    cfg: dict,
    work_repo: Path,
    hidden: Path,
    root: Path | None = None,
    docker: Docker = docker_run,
    scratch: Path | None = None,
):
    """(trusted sha, [(test id, status)], hidden file names), like `harness.score.score`."""
    from .score import parse_junit, score_settings

    st = score_settings(cfg)
    template = cfg.get("score", {}).get("isolated_cmd")
    if not template:
        raise HarnessError(
            "[score] isolated_cmd is not set: the hidden tests are not run anywhere workers can see"
        )
    mounts = cfg.get("host", {}).get("container_mounts") or hostkit.read_local().get(
        "host", {}
    ).get("container_mounts")
    if not mounts:
        raise HarnessError("no container mounts are recorded: cannot prove the folder is private")
    parent = scratch or scratch_root(root)
    parent.mkdir(parents=True, exist_ok=True)
    os.chmod(parent, 0o700)
    hostkit.check_not_mounted([parent], list(mounts))
    tr = trusted.trusted_repo(work_repo, root)
    sha = trusted.trusted_main(tr)
    deps = deps_dir(cfg)
    cleanup_stale(parent, docker)
    run = Path(tempfile.mkdtemp(prefix=f"{PREFIX}{os.getpid()}-", dir=parent))
    container = NAME + run.name[len(PREFIX) :]
    try:
        tree = run / "tree"
        _checkout(tr, sha, tree)
        tests = tree / st["tests_dir"]
        if tests.is_symlink() or (tests.exists() and not tests.is_dir()):
            raise HarnessError(f"{st['tests_dir']} in the repository is not a plain folder")
        tests.mkdir(exist_ok=True)
        names = set()
        for f in sorted(hidden.glob(st["hidden_glob"])):
            dest = tests / f.name
            if dest.is_symlink() or dest.exists():
                dest.unlink()  # a committed file of the same name never stands in for a hidden one
            shutil.copyfile(f, dest)
            names.add(f.name)
        mounted = ["-v", f"{tree}:/w"]
        if deps is not None and deps.is_dir():
            link = tree / "node_modules"
            if link.is_symlink() or link.is_file():
                link.unlink()
            elif link.is_dir():
                shutil.rmtree(link)
            link.symlink_to(deps)
            mounted += ["-v", f"{deps.parent}:{deps.parent}:ro"]
        for extra in cfg.get("score", {}).get("isolated_mounts", []):
            # a Python repository's installed environment: read-only, at the same path. As
            # "source:target", one file of it somewhere else: PostgreSQL will not start for a
            # user id with no name, so the environment's user list goes over /etc/passwd
            source, _, target = extra.partition(":") if isinstance(extra, str) else ("", "", "")
            if target:
                ok = source.startswith("/") and target.startswith("/") and Path(source).is_file()
            else:
                ok = source.startswith("/") and Path(source).is_dir()
            if not ok:
                raise HarnessError(
                    f"[score] isolated_mounts: {extra!r} is neither an existing folder"
                    " nor an existing file with the path to mount it at"
                )
            mounted += ["-v", f"{source}:{target or source}:ro"]
        report = f"harness-{uuid.uuid4().hex}.xml"  # a name the commit under test cannot know
        words = [w.format(xml=f"/w/{report}") for w in template]
        image = cfg.get("score", {}).get("isolated_image") or default_image(docker)
        memory = str(cfg.get("score", {}).get("isolated_memory", "2g"))
        if not re.fullmatch(r"[1-9][0-9]*[mg]", memory):
            raise HarnessError(
                f"[score] isolated_memory: {memory!r} is not a size such as '2g' or '512m'"
            )
        argv = [
            "docker", "run", "--rm", "--name", container, "--network", "none",
            "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "512", "--memory", memory,
            "-e", "HOME=/tmp", *mounted, "-w", "/w", "--entrypoint", words[0], image, *words[1:],
        ]  # fmt: skip
        timeout = int(cfg.get("gates", {}).get("cmd_timeout_s", 600))
        code, out = docker(argv, timeout)
        xml = tree / report
        if xml.is_symlink() or not xml.is_file():
            raise HarnessError(f"no junit report from the scoring run (exit {code}): {out[-300:]}")
        rows = parse_junit(xml, st["style"], st["sep"])
    finally:
        docker(["docker", "rm", "-f", container], 60)
        shutil.rmtree(run, ignore_errors=True)
    return sha, rows, names
