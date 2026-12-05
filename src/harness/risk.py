"""D2: risk tiers choose how deep a review goes.

Inputs the container cannot influence: the paths the branch changed (read from the host-only trusted
repo) and the ticket's labels (recorded by the loader in host-only state next to the queue).

- **high**: the diff edits or deletes a test that exists on base, changes more than
  `[risk] high_diff_lines` lines, the branch touches a
  high-risk path (the test-runner and dependency config below plus `[risk] high_risk_globs`), or
  the ticket carries a high-risk label. Always the full review.
- **low**: no high-risk path, and either every changed path is in `[risk] low_risk_globs` (docs,
  tests) or the ticket carries a low-risk label. The Claude refuter is skipped, but only when the
  finder reports nothing at critical or high; any critical or high finding gets the full path.
- **standard**: everything else. Full review, as before.

A path pattern without a `/` matches the file name at any depth; one with a `/` matches the whole
path (`fnmatch`). Missing labels never lower a tier: `low` needs positive evidence.
`[risk] enabled = false` (the default) still reports the tier in review.json but never skips
anything.
"""

from __future__ import annotations

import fnmatch
import json
import os
from collections.abc import Iterable
from pathlib import Path

from . import HarnessError
from .trusted import TRUSTED_ROOT

# A change here can quietly change what "pass" means, so it is high-risk in every project.
DEFAULT_HIGH_RISK_GLOBS = [
    "package.json",
    "package-lock.json",
    "vitest.config.*",
    "conftest.py",
    "pyproject.toml",
    # files that steer later agents or the build: a change here is a path into future tickets
    "CLAUDE.md",
    "AGENTS.md",
    "SKILL.md",
    ".claude/*",
    ".gitlab-ci.yml",
    ".github/*",
    "Dockerfile",
    "Dockerfile.*",
    "Makefile",
    "harness.toml",
]
DEFAULT_LOW_RISK_GLOBS = ["docs/*", "*.md"]
SERIOUS = ("critical", "high")


def serious(f: dict) -> bool:
    """Critical or high, or a finding of any severity that names an acceptance criterion the code
    contradicts (`contradicts_ac`): that one is refuted and proved like a serious one, and blocks
    when it survives."""
    return f["severity"] in SERIOUS or bool(f.get("contradicts_ac"))


def matches(path: str, pattern: str) -> bool:
    if "/" in pattern:
        return fnmatch.fnmatch(path, pattern)
    return fnmatch.fnmatch(path.rsplit("/", 1)[-1], pattern)


def _any(path: str, patterns: Iterable[str]) -> str | None:
    return next((p for p in patterns if matches(path, p)), None)


def labels_path(root: Path | None = None) -> Path:
    return (root or TRUSTED_ROOT).parent / "labels.json"


def record_labels(tickets, root: Path | None = None) -> None:
    """Merge each ticket's labels into the host-only store (a later load never drops older ones)."""
    path = labels_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = read_labels(root)
    data.update({t.key: list(t.labels) for t in tickets})
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def read_labels(root: Path | None = None) -> dict[str, list[str]]:
    path = labels_path(root)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise HarnessError(f"label store {path} is unreadable: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise HarnessError(f"label store {path} is corrupt: {exc}") from exc
    if not isinstance(data, dict):
        raise HarnessError(f"label store {path} is corrupt: not an object")
    return data


def classify(
    cfg: dict,
    paths: Iterable[str],
    labels: Iterable[str],
    diff_lines: int = 0,
    tests_touched: Iterable[str] = (),
) -> dict:
    """{"tier": "high"|"standard"|"low", "reason": str}; unreadable inputs never reach here."""
    risk = cfg.get("risk", {})
    paths, labels = sorted(paths), set(labels)
    high_globs = DEFAULT_HIGH_RISK_GLOBS + list(risk.get("high_risk_globs", []))
    for p in paths:
        hit = _any(p, high_globs)
        if hit:
            return {"tier": "high", "reason": f"{p} matches high-risk glob {hit}"}
    touched = sorted(tests_touched)
    if touched:  # editing or deleting a test that exists on base can change what "pass" means
        return {
            "tier": "high",
            "reason": f"the diff edits or deletes the existing test {touched[0]}",
        }
    limit = int(risk.get("high_diff_lines", 0))
    if limit and diff_lines > limit:
        return {"tier": "high", "reason": f"the diff changes {diff_lines} lines (limit {limit})"}
    hot = labels & set(risk.get("high_risk_labels", []))
    if hot:
        return {"tier": "high", "reason": f"ticket label {sorted(hot)[0]} is high-risk"}
    low_globs = list(risk.get("low_risk_globs", DEFAULT_LOW_RISK_GLOBS))
    if paths and all(_any(p, low_globs) for p in paths):
        return {"tier": "low", "reason": "every changed path is low-risk"}
    cool = labels & set(risk.get("low_risk_labels", []))
    if cool:
        return {"tier": "low", "reason": f"ticket label {sorted(cool)[0]} is low-risk"}
    return {"tier": "standard", "reason": "no high- or low-risk signal"}


def enabled(cfg: dict) -> bool:
    """`[risk] enabled`: off by default, so a deployed kit reviews exactly as before."""
    return bool(cfg.get("risk", {}).get("enabled", False))


def skip_refuter(tier: str, kept: list[dict], on: bool = True) -> bool:
    """Only the low tier skips the Claude refuter, and only with nothing serious reported."""
    return on and tier == "low" and not any(serious(f) for f in kept)
