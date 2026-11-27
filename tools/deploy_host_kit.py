"""Deploy a reviewed kit commit to the host-only kit the reviewer runner runs from (D5).

  python tools/deploy_host_kit.py <40-hex sha> [--dest DIR] [--origin URL] [--install-unit]

Steps: clone or fetch the kit into DEST (default ~/.local/share/agent-harness/kit, never under a
folder the container mounts), check out exactly that sha, refuse a dirty tree, make the venv,
record the container's mounts from `docker inspect` in the host-only `local.toml` (the runner's
startup guard needs them), write the reviewed sha, and with --install-unit write the systemd user
unit and reload. Deploying the same kit into the container (/srv/lab/agent-harness) is a separate
step that needs sudo once that folder is root-owned.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from harness import HarnessError, hostkit

SHA = re.compile(r"[0-9a-f]{40}")
Run = Callable[[list[str], Path | None], str]


def run(argv: list[str], cwd: Path | None = None) -> str:
    p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
    if p.returncode:
        raise HarnessError(
            f"{' '.join(argv[:3])} failed ({p.returncode}): {p.stderr.strip()[:300]}"
        )
    return p.stdout


def write_local_config(mounts: list[str], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "# Written by tools/deploy_host_kit.py. Host-only: never under a mounted folder.\n[host]\n"
    )
    body += "container_mounts = [" + ", ".join(f'"{m}"' for m in mounts) + "]\n"
    path.write_text(body)


def unit_text(dest: Path) -> str:
    return (
        "[Unit]\nDescription=Harness host reviewer runner (one pass)\n"
        "OnFailure=harness-reviewer-alert.service\n\n[Service]\nType=oneshot\n"
        "Environment=PATH=/home/ubay/.local/bin:/usr/local/bin:/usr/bin:/bin\n"
        f"Environment=PYTHONPATH={dest}/src\nWorkingDirectory={dest}\n"
        f"ExecStart={dest}/.venv/bin/python -P -m harness.reviewer\nTimeoutStartSec=3600\n"
    )


def alert_unit_text(dest: Path) -> str:
    """D20: what `OnFailure=` starts; host-only code, so a worker cannot mute it."""
    return (
        "[Unit]\nDescription=Harness alert: the host runner failed\n\n[Service]\nType=oneshot\n"
        "Environment=PATH=/home/ubay/.local/bin:/usr/local/bin:/usr/bin:/bin\n"
        f"Environment=PYTHONPATH={dest}/src\nWorkingDirectory={dest}\n"
        f"ExecStart={dest}/.venv/bin/python -P -m harness.alert runner\nTimeoutStartSec=180\n"
    )


def install_unit(dest: Path, runner: Run = run) -> None:
    folder = Path.home() / ".config" / "systemd" / "user"
    for name, text in (
        ("harness-reviewer.service", unit_text(dest)),
        ("harness-reviewer-alert.service", alert_unit_text(dest)),
    ):
        unit = folder / name
        if unit.exists():
            shutil.copyfile(unit, unit.with_suffix(".service.bak"))
        unit.write_text(text)
    runner(["systemctl", "--user", "daemon-reload"], None)


def deploy(
    sha: str, dest: Path, origin: str, state: Path, runner: Run = run, container: str = "hermes"
) -> dict:
    if not SHA.fullmatch(sha):
        raise HarnessError("give the reviewed commit as a 40-character lowercase hex sha")
    mounts = hostkit.mounts_from_inspect(runner(["docker", "inspect", container], None))
    hostkit.check_not_mounted([dest], mounts)  # before anything is written
    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        runner(["git", "clone", "-q", origin, str(dest)], None)
    else:
        runner(["git", "-C", str(dest), "fetch", "-q", "origin"], None)
    if runner(["git", "-C", str(dest), "status", "--porcelain"], None).strip():
        raise HarnessError(
            f"{dest} has local changes; the host kit must be exactly the reviewed commit"
        )
    runner(
        ["git", "-C", str(dest), "-c", "advice.detachedHead=false", "checkout", "--detach", sha],
        None,
    )
    head = runner(["git", "-C", str(dest), "rev-parse", "HEAD"], None).strip()
    if head != sha:
        raise HarnessError(f"checked out {head}, not the reviewed {sha}")
    if not (dest / ".venv").exists():
        runner(["uv", "venv", "-q", "--python", "3.14", str(dest / ".venv")], None)
    write_local_config(mounts, state / "local.toml")
    (state / "reviewed-sha").write_text(sha + "\n")
    return {"dest": str(dest), "sha": sha, "mounts": mounts}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("sha")
    ap.add_argument("--dest", default=str(hostkit.STATE / "kit"))
    ap.add_argument("--origin", default="")
    ap.add_argument("--install-unit", action="store_true")
    args = ap.parse_args(argv)
    try:
        origin = (
            args.origin
            or run(["git", "-C", str(hostkit.code_root()), "remote", "get-url", "origin"]).strip()
        )
        info = deploy(args.sha, Path(args.dest), origin, hostkit.STATE)
        if args.install_unit:
            install_unit(Path(args.dest))
    except HarnessError as exc:
        print(f"deploy refused: {exc}", file=sys.stderr)
        return 2
    print(info)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
