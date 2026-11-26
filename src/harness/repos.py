"""Per-repository configuration: a JavaScript repo needs other commands than the Python fixture.

`[repos.<name>] overlay = "<path>"` in harness.toml / harness.host.toml names a TOML file whose
sections are laid over the base config (key by key within a section) whenever the run is about that
repository. A repo listed here is also one the runner accepts in a run's `repo.txt`. The repo's
folder is `work/<name>`; the overlay path is relative to the kit.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from . import HarnessError

NO_OVERLAY = "eval/no-overlay.toml"  # an empty file, for gates_cmd templates that always pass one


def registry(cfg: dict) -> dict[str, str]:
    return {n: v["overlay"] for n, v in cfg.get("repos", {}).items() if "overlay" in v}


def merge(cfg: dict, overlay: dict) -> dict:
    """`overlay`'s sections laid over `cfg`, key by key; `cfg` itself is not modified."""
    out = {k: dict(v) if isinstance(v, dict) else v for k, v in cfg.items()}
    for section, values in overlay.items():
        if isinstance(values, dict) and isinstance(out.get(section), dict):
            out[section].update(values)
        else:
            out[section] = values
    return out


def overlay_path(cfg: dict, repo: Path, kit: Path) -> Path | None:
    rel = registry(cfg).get(repo.name)
    return (kit / rel) if rel else None


def load_overlay(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise HarnessError(f"repo overlay {path} is unreadable: {exc}") from exc


def data_modules(cfg: dict) -> list[str]:
    """`[review] data_modules` (D18): exact repository paths the review may leave out when the
    runner itself proves the committed file holds only data. Globs are refused: a pattern would
    cover files nobody has named."""
    value = cfg.get("review", {}).get("data_modules", [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise HarnessError("[review] data_modules must be a list of paths")
    for v in value:
        if any(c in v for c in "*?[]") or v.startswith("/") or ".." in v.split("/"):
            raise HarnessError(
                f"[review] data_modules takes exact repository paths, no globs: {v!r}"
            )
    return value


def effective(cfg: dict, repo: Path, kit: Path) -> dict:
    """The base config with the repo's overlay applied (unchanged when the repo has none)."""
    path = overlay_path(cfg, repo, kit)
    out = merge(cfg, load_overlay(path)) if path else cfg
    data_modules(out)  # refused at load, not at review time
    return out
