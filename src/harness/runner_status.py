"""What the host runner reports about its own passes (D11), for the stall alert.

The container cannot see systemd, so `harness.reviewer` writes `work/runner-status.json` after every
pass: whether it failed, how many passes in a row have failed, since when, and the last message. A
good pass resets the count. The file is a report, never an input to any decision of the harness.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

NAME = "runner-status.json"


def record(work: Path, ok: bool, message: str = "", now: str | None = None) -> dict:
    path = work / NAME
    try:
        prev = json.loads(path.read_text())
    except (OSError, ValueError):
        prev = {}
    at = now or time.strftime("%Y-%m-%dT%H:%M:%S%z")
    if ok:
        status = {"at": at, "ok": True, "consecutive_failures": 0, "failing_since": None}
    else:
        n = int(prev.get("consecutive_failures", 0)) + 1
        since = prev.get("failing_since") if n > 1 and prev.get("failing_since") else at
        status = {
            "at": at,
            "ok": False,
            "consecutive_failures": n,
            "failing_since": since,
            "message": message[:300],
        }
    work.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, indent=1))
    os.replace(tmp, path)
    return status
