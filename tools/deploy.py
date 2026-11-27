"""D12: one-line harness deploy: `harness-deploy <40-hex sha> [--dry-run]`.

It refuses while a worker card of any repository is running, and names it (D25-code-review): checked
after the password prompt and **again just before anything is switched**. There is no override. A
board that cannot be read refuses too. A card that starts in the seconds after the second check is
not stopped by this.

In order, stopping at the first failure with a clear message:
 1. the sha must be 40 lowercase hex characters; `sudo -v` once, so there is one password prompt;
 2. `git fetch` in the dev clone; the sha must exist there;
 3. the container's copy is **checked first** (the bundle is fetched into it, which only adds
    objects): the sha must be a fast-forward of what it has now, or the deploy is refused before
    anything on the host or in the container has moved;
 4. the host kit (`deploy_host_kit.deploy`, the unit only with --install-unit);
 5. the container's copy: `merge --ff-only`, then HEAD must equal the sha (no reset, ever);
 6. the alert script, only if `tools/harness_notify.py` differs between the old and the new HEAD:
    timestamped backup in the container, `docker cp`, `chown` to hermes;
 7. one summary line, and the undo (the same command with the previous sha, plus the exact
    `sudo ... reset --hard` line for the container copy, which needs sudo).

`--dry-run` prints every step and runs none of them. `--install-wrapper` writes
~/.local/bin/harness-deploy, which runs the **host kit's** copy of this file (never /srv/lab).
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from deploy_host_kit import deploy as deploy_host_kit
from deploy_host_kit import install_unit

from harness import HarnessError, hostkit

SHA = re.compile(r"[0-9a-f]{40}")
GIT_SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
CONTAINER_KIT = Path("/srv/lab/agent-harness")
SCRIPT_REL = "tools/harness_notify.py"
SCRIPT_DEST = "/opt/data/scripts/harness_notify.py"
REF = "refs/harness-deploy/head"


@dataclass
class Bins:
    """The commands this tool runs; tests point them at fakes."""

    git: str = "git"
    sudo: str = "sudo"
    docker: str = "docker"
    extra: dict[str, str] = field(default_factory=dict)


Run = Callable[[list[str], Path | None], str]


def make_runner(bins: Bins, dry_run: bool, say: Callable[[str], None]) -> Run:
    names = {"git": bins.git, "sudo": bins.sudo, "docker": bins.docker, **bins.extra}

    def runner(argv: list[str], cwd: Path | None = None) -> str:
        argv = [names.get(argv[0], argv[0]), *argv[1:]]
        if dry_run:
            say("would run: " + " ".join(shlex.quote(a) for a in argv))
            return ""
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
        if p.returncode:
            raise HarnessError(
                f"{' '.join(argv[:4])} failed ({p.returncode}): {p.stderr.strip()[:300]}"
            )
        return p.stdout

    return runner


def refuse_while_a_card_runs(runner: Run, container: str, dry_run: bool) -> None:
    """A running card with an assignee is a worker at work (gate cards have none). Anything that
    keeps the board from being read for certain is a refusal, never a pass."""
    out = runner(
        ["docker", "exec", "-u", "hermes", container, "hermes", "kanban", "list", "--json"], None
    )
    if dry_run:
        return
    try:
        running = [
            f"{c['title']} ({c['id']})"
            for c in json.loads(out)
            if c["status"] == "running" and c.get("assignee")
        ]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HarnessError(
            f"the board could not be read, so nothing was changed: {type(exc).__name__}"
        ) from exc
    if running:
        raise HarnessError(
            f"a worker card is running: {'; '.join(running)}. Nothing was changed. Deploy when "
            "no card is running."
        )


def wrapper_text(kit: Path) -> str:
    return (
        "#!/bin/sh\n# Written by tools/deploy.py --install-wrapper. Runs the HOST kit's copy.\n"
        f"export PYTHONPATH={kit}/src:{kit}/tools\n"
        f'exec {kit}/.venv/bin/python -P {kit}/tools/deploy.py "$@"\n'
    )


def install_wrapper(kit: Path, path: Path) -> None:
    if hostkit.under(path, CONTAINER_KIT):
        raise HarnessError(f"refusing to put the wrapper under {CONTAINER_KIT}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.rename(path.with_name(path.name + ".bak"))
    path.write_text(wrapper_text(kit))
    path.chmod(0o755)


def deploy(
    sha: str,
    *,
    clone: Path,
    kit: Path,
    state: Path,
    runner: Run,
    say: Callable[[str], None] = print,
    dry_run: bool = False,
    install_unit_too: bool = False,
    wrapper: Path | None = None,
    container_kit: Path = CONTAINER_KIT,
    container: str = "hermes",
    stamp: str | None = None,
) -> dict:
    if not SHA.fullmatch(sha):
        raise HarnessError("give the reviewed commit as a 40-character lowercase hex sha")
    ck = str(container_kit)
    sg = ["git", "-C", ck, *GIT_SAFE]  # run with sudo: the container's copy is root-owned
    runner(["sudo", "-v"], None)  # one password prompt, up front
    refuse_while_a_card_runs(runner, container, dry_run)
    runner(["git", "-C", str(clone), "fetch", "-q", "origin"], None)
    runner(["git", "-C", str(clone), "cat-file", "-e", f"{sha}^{{commit}}"], None)
    prev_host = ""
    reviewed = state / "reviewed-sha"
    if reviewed.exists():
        prev_host = reviewed.read_text().strip()
    prev_ct = runner(["sudo", *sg, "rev-parse", "HEAD"], None).strip()
    bundle = Path(f"/tmp/harness-deploy-{sha[:12]}.bundle")
    runner(["git", "-C", str(clone), "update-ref", REF, sha], None)
    try:
        runner(["git", "-C", str(clone), "bundle", "create", str(bundle), REF], None)
    finally:
        runner(["git", "-C", str(clone), "update-ref", "-d", REF], None)
    runner(["sudo", *sg, "fetch", "-q", str(bundle), REF], None)  # objects only: HEAD is unmoved
    ff = _is_ancestor(runner, sg, prev_ct, sha, dry_run)
    if not ff:
        raise HarnessError(
            f"{sha[:12]} is not a fast-forward of the container copy ({prev_ct[:12]}): "
            "refusing; nothing was changed (no reset is ever done by this tool)"
        )
    refuse_while_a_card_runs(runner, container, dry_run)  # again: time has passed
    if dry_run:
        say("would run: deploy_host_kit.deploy (check out the sha in the host kit, record it)")
    else:
        origin = runner(["git", "-C", str(clone), "remote", "get-url", "origin"], None).strip()
        deploy_host_kit(sha, kit, origin, state, runner, container)
        if install_unit_too:
            install_unit(kit, runner)
    runner(["sudo", *sg, "merge", "--ff-only", sha], None)
    head = runner(["sudo", *sg, "rev-parse", "HEAD"], None).strip()
    if not dry_run and head != sha:
        raise HarnessError(f"container copy is at {head}, not {sha}")
    changed = runner(
        ["sudo", *sg, "diff", "--name-only", prev_ct or "HEAD", sha, "--", SCRIPT_REL], None
    ).strip()
    script = bool(changed)
    if script:
        t = stamp or time.strftime("%Y%m%d-%H%M%S")
        runner(["docker", "exec", container, "cp", SCRIPT_DEST, f"{SCRIPT_DEST}.bak-{t}"], None)
        runner(["docker", "cp", str(kit / SCRIPT_REL), f"{container}:{SCRIPT_DEST}"], None)
        runner(
            ["docker", "exec", "-u", "root", container, "chown", "hermes:hermes", SCRIPT_DEST], None
        )
    elif dry_run:
        say("would run (only if tools/harness_notify.py differs): backup, docker cp, chown")
    if wrapper is not None:
        if dry_run:
            say(f"would write the wrapper {wrapper}")
        else:
            install_wrapper(kit, wrapper)
    info = {
        "host_kit": sha,
        "container": sha if not dry_run else "(dry run)",
        "alert_script": "changed" if script else "unchanged",
        "undo_host": f"harness-deploy {prev_host}" if prev_host else "(no previous host sha)",
        "undo_container": f"sudo git -C {ck} reset --hard {prev_ct}" if prev_ct else "",
    }
    if dry_run:
        say("dry run: nothing was run")
        return info
    say(f"deployed: host kit {sha[:12]}, container {sha[:12]}, alert script {info['alert_script']}")
    say(f"undo: {info['undo_host']}  and  {info['undo_container']}  (the reset needs sudo)")
    return info


def _is_ancestor(runner: Run, sg: list[str], old: str, new: str, dry_run: bool) -> bool:
    if dry_run:
        runner(["sudo", *sg, "merge-base", "--is-ancestor", old, new], None)
        return True
    try:
        runner(["sudo", *sg, "merge-base", "--is-ancestor", old, new], None)
    except HarnessError:
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness-deploy")
    ap.add_argument("sha")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--clone", default=str(Path.home() / "dev" / "agent-harness"))
    ap.add_argument("--install-unit", action="store_true")
    ap.add_argument("--install-wrapper", action="store_true")
    args = ap.parse_args(argv)
    runner = make_runner(Bins(), args.dry_run, print)
    wrapper = Path.home() / ".local" / "bin" / "harness-deploy" if args.install_wrapper else None
    try:
        deploy(
            args.sha,
            clone=Path(args.clone),
            kit=hostkit.STATE / "kit",
            state=hostkit.STATE,
            runner=runner,
            dry_run=args.dry_run,
            install_unit_too=args.install_unit,
            wrapper=wrapper,
        )
    except HarnessError as exc:
        print(f"deploy refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
