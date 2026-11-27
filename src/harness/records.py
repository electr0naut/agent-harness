"""D20: host-only copies of what the runner decided on, per ticket.

The gate and review reports live in the run folder, which a container worker can edit. Evidence is
written after the fact, so it must not depend on that folder: at the moment the host runner acts on
a report it keeps its own copy here, next to the trusted repositories. Nothing reads these to decide
anything; they are for evidence and block reports.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from . import keys, trusted


def folder(key: str, root: Path | None = None) -> Path:
    keys.check_key(key)
    return (root or trusted.TRUSTED_ROOT).parent / "records" / key


def save(key: str, kind: str, data: dict, root: Path | None = None, now: float | None = None):
    d = folder(key, root)
    d.mkdir(parents=True, exist_ok=True)
    entry = {"at": time.time() if now is None else now, "kind": kind, "data": data}
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".record-")
    with os.fdopen(fd, "w") as fh:
        json.dump(entry, fh, indent=1)
    path = d / f"{int(entry['at'] * 1000):015d}-{kind}-{Path(tmp).name[-6:]}.json"
    os.replace(tmp, path)
    return path


def load(key: str, kind: str, since: float = 0.0, root: Path | None = None) -> list[dict]:
    """The records of `kind` made at or after `since` (this load of the ticket), oldest first."""
    out = []
    for p in sorted(folder(key, root).glob(f"*-{kind}-*.json")):
        entry = json.loads(p.read_text())
        if entry["at"] >= since:
            out.append(entry)
    return out


def last_head(key: str, since: float = 0.0, root: Path | None = None) -> str | None:
    """The head the host runner last gated for this load of the ticket."""
    gates = load(key, "gates", since, root)
    return gates[-1]["data"].get("head") if gates else None
