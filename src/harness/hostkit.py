"""D5: the host runner must not run code or read config that a container worker can edit.

`/srv/lab` is mounted into the container and owned by the worker's uid, so anything the host
runner imported from there (`reviewer.py`, `harness.host.toml`, the schemas) could be changed by a
worker and would then run on the host as the user. The runner therefore runs from a host-only
checkout (see tools/deploy_host_kit.py) and refuses to start if its own package folder or its config
files sit under a path the container mounts. The mounts are read once from `docker inspect` at
deploy time and kept in a host-only file, `local.toml`, next to the reviewed-sha file.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from . import HarnessError

STATE = Path.home() / ".local" / "share" / "agent-harness"
LOCAL_CONFIG = STATE / "local.toml"
REVIEWED_SHA = STATE / "reviewed-sha"


def code_root() -> Path:
    """The folder this package was loaded from: <kit>/src/harness/hostkit.py -> <kit>."""
    return Path(__file__).resolve().parents[2]


def mounts_from_inspect(text: str) -> list[str]:
    """Host-side source folders of every bind mount in `docker inspect <container>` output."""
    data = json.loads(text)
    data = data[0] if isinstance(data, list) else data
    return sorted({m["Source"] for m in data.get("Mounts", []) if m.get("Source")})


def under(path: Path, folder: str | Path) -> bool:
    p, f = path.resolve(), Path(folder).resolve()
    return p == f or f in p.parents


def check_not_mounted(paths: list[Path], mounts: list[str]) -> None:
    """Raise unless every path is outside every mounted folder (symlinks resolved)."""
    for p in paths:
        for m in mounts:
            if under(p, m):
                raise HarnessError(
                    f"{p} is under {m}, which the container mounts: a worker could edit it. "
                    "Run the host runner from the host-only kit (tools/deploy_host_kit.py)."
                )


def read_local(path: Path | None = None) -> dict:
    """The host-only overrides (`[host] container_mounts = [...]`); missing means none."""
    p = path or LOCAL_CONFIG
    try:
        return tomllib.loads(p.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise HarnessError(f"host-only config {p} is unreadable: {exc}") from exc


def reviewed_sha(path: Path | None = None) -> str:
    try:
        return (path or REVIEWED_SHA).read_text().strip() or "unknown"
    except OSError:
        return "unknown"


def guard(config_files: list[Path], local: dict, root: Path | None = None) -> None:
    """Startup check. Fails closed: with no mounts recorded the runner does not start at all."""
    mounts = local.get("host", {}).get("container_mounts")
    if not mounts:
        raise HarnessError(
            "no container mounts are recorded in the host-only config; run "
            "tools/deploy_host_kit.py (it reads them from `docker inspect hermes`)"
        )
    check_not_mounted([root or code_root(), *config_files], list(mounts))
