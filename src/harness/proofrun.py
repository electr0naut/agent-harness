"""D26: the proof runner. A job has no Docker, so it asks for a test run: it makes an empty file
named with a commit sha in the requests folder, and reads `results/<sha>.txt`. This runs as the
owner of the harness, on its own timer. Run: `python -m harness.proofrun`.

**It takes a commit sha and nothing else:** the request's *name*. The file is never opened, and
nothing is ever written to the requests folder, which the job user can write. The commit must be on
a pushed branch of the configured repository. Its tests run in a throwaway container with no
network, no writable mount and nothing of this machine but the checkout, `pytest` and the proof
scripts of the **deployed** kit. The report leaves the container on its output only, so nothing the
tested code writes can be followed back to a file of the host.

The report is what the tested code's own run printed. Code written to deceive can print a false
pass: this finds mistakes, it does not vouch for hostile code.
"""

from __future__ import annotations

import fcntl
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import HarnessError, hostkit, trusted
from .gates import GIT_SAFE

SHA_RE = re.compile(r"[0-9a-f]{40}")
KEEP_BYTES = 60_000
TIMEOUT_S = 900


@dataclass(frozen=True)
class Settings:
    spool: Path  # <spool>/proof/{requests,results}
    remote: str
    mirror: Path
    site: Path  # an installed pytest, made once by the owner's setup
    assets: Path  # the proof scripts, from the deployed kit
    image: str = ""  # empty: the image the hermes container runs


def settings(cfg: dict) -> Settings | None:
    """None while the table is missing or the requests folder has not been made."""
    t = cfg.get("proof")
    if not t:
        return None
    try:
        spool = Path(t["spool"])
        s = Settings(
            spool, str(t["remote"]), trusted.TRUSTED_ROOT.parent / "proof.git",
            hostkit.STATE / "proof-site", hostkit.code_root() / "proof",
            str(t.get("image", "")),
        )  # fmt: skip
    except (KeyError, TypeError) as exc:
        raise HarnessError(f"[proof] config is incomplete: {exc!r}") from exc
    return s if (spool / "proof" / "requests").is_dir() else None


def waiting(s: Settings) -> list[str]:
    """Requested shas with no result, oldest request first. Only names are looked at."""
    requests, results = s.spool / "proof" / "requests", s.spool / "proof" / "results"
    found = []
    for name in os.listdir(requests):
        if SHA_RE.fullmatch(name) and not os.path.lexists(results / f"{name}.txt"):
            found.append((os.lstat(requests / name).st_mtime, name))
    return [name for _, name in sorted(found)]


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *GIT_SAFE, "-c", "protocol.ext.allow=never", *args],
        capture_output=True, text=True, check=False, timeout=180,
    )  # fmt: skip


def checkout(s: Settings, sha: str, dest: Path) -> None:
    if not s.mirror.exists():
        s.mirror.parent.mkdir(parents=True, exist_ok=True)
        if _git("init", "-q", "--bare", str(s.mirror)).returncode:
            raise HarnessError("the mirror could not be made")
    p = _git("-C", str(s.mirror), "fetch", "-q", "--prune", "--no-tags", s.remote,
             "+refs/heads/*:refs/heads/*")  # fmt: skip
    if p.returncode:
        raise HarnessError(f"fetch failed: {p.stderr.strip()[-200:]}")
    on = _git("-C", str(s.mirror), "for-each-ref", "--contains", sha, "refs/heads")
    if on.returncode or not on.stdout.strip():
        raise HarnessError("not a commit on a pushed branch of the repository")
    for args in (
        ("clone", "-q", "--no-hardlinks", "--no-checkout", str(s.mirror), str(dest)),
        ("-C", str(dest), "checkout", "-q", "--detach", sha),
    ):
        p = _git(*args)
        if p.returncode:
            raise HarnessError(f"checkout failed: {p.stderr.strip()[-200:]}")


def docker_args(s: Settings, name: str, kit: Path, passwd: Path, image: str) -> list[str]:
    uid, gid = os.getuid(), os.getgid()
    tmpfs = [
        x
        for path in ("/home/ubay", "/srv/lab", "/out", "/tmp")
        for x in ("--tmpfs", f"{path}:uid={uid},gid={gid},exec")
    ]
    return [
        "docker", "run", "--rm", "--name", name, "--network", "none", "--user", f"{uid}:{gid}",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
        "--pids-limit", "1024", "--memory", "4g", *tmpfs,
        "-e", "HOME=/home/ubay", "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-v", f"{passwd}:/etc/passwd:ro", "-v", f"{kit}:/kit:ro",
        "-v", f"{s.assets}:/plug:ro", "-v", f"{s.site}:/site:ro",
        "--entrypoint", "sh", image, "/plug/run.sh",
    ]  # fmt: skip


def run_capped(argv: list[str], timeout_s: int) -> tuple[int, str]:
    """(exit code, the last `KEEP_BYTES` of its output): the output is the tested code's, so it
    is never held whole. 124 on a timeout."""
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    late = threading.Event()
    timer = threading.Timer(timeout_s, lambda: (late.set(), p.kill()))
    timer.start()
    tail = b""
    try:
        while chunk := p.stdout.read(65536):
            tail = (tail + chunk)[-KEEP_BYTES:]
        p.wait()
    finally:
        timer.cancel()
    return (124 if late.is_set() else p.returncode), tail.decode("utf-8", "replace")


def default_image() -> str:
    p = subprocess.run(
        ["docker", "inspect", "-f", "{{.Image}}", "hermes"],
        capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip
    if p.returncode or not p.stdout.strip():
        raise HarnessError("cannot find the proof image")
    return p.stdout.strip()


def prove(s: Settings, sha: str, docker: Callable = run_capped) -> str:
    """The result text for one sha. Every way of failing is a result: the job is never left
    waiting."""
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    name = f"harness-proof-{sha[:12]}"
    try:
        if not (s.site / "pytest").is_dir() or not (s.assets / "run.sh").is_file():
            raise HarnessError("the proof runner is not set up (pytest or the scripts are missing)")
        with tempfile.TemporaryDirectory(prefix="harness-proof-") as tmp:
            os.chmod(tmp, 0o700)
            kit, passwd = Path(tmp) / "kit", Path(tmp) / "passwd"
            checkout(s, sha, kit)
            passwd.write_text(
                "root:x:0:0:root:/root:/bin/sh\n"
                f"ubay:x:{os.getuid()}:{os.getgid()}::/home/ubay:/bin/sh\n"
            )
            image = s.image or default_image()
            try:
                code, out = docker(docker_args(s, name, kit, passwd, image), TIMEOUT_S)
            finally:
                if docker is run_capped:
                    subprocess.run(
                        ["docker", "rm", "-f", name], capture_output=True, check=False, timeout=60
                    )
        head = f"container exit {code}" + (" (time cap)" if code == 124 else "")
    except (HarnessError, OSError, subprocess.SubprocessError) as exc:
        head, out = f"not run: {exc}", ""
    return (
        f"commit: {sha}\nstarted: {started}\nfinished: {time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n"
        f"{head}\n\n{out}"
    )


def one_pass(s: Settings, docker: Callable = run_capped) -> str | None:
    """Prove the oldest waiting request, if any. Returns its sha."""
    results = s.spool / "proof" / "results"
    todo = waiting(s)
    if not todo:
        return None
    sha = todo[0]
    text = prove(s, sha, docker)
    fd, tmp = tempfile.mkstemp(dir=results, prefix=".new-")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, results / f"{sha}.txt")
    return sha


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        print("usage: python -m harness.proofrun   (it takes no arguments)", file=sys.stderr)
        return 2
    try:
        cfg = tomllib.loads((hostkit.code_root() / "harness.host.toml").read_text())
        s = settings(cfg)
        if s is None:
            return 0
        lock_path = trusted.TRUSTED_ROOT.parent / "proof.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return 0
            sha = one_pass(s)
            if sha:
                print(f"proved {sha}")
    except (HarnessError, OSError, ValueError, KeyError) as exc:
        print(f"harness.proofrun: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
