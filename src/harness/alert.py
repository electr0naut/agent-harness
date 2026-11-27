"""D20: an alert from the host when the runner itself fails.

`harness-reviewer.service` names the alert unit in `OnFailure=`, which runs `python -m harness.alert
runner` with host-only code. The message goes out through Hermes's own sender (`hermes send`, the
same Telegram bot the notifier uses; no agent, no model). One alert per run of failures: a good
pass re-arms it. If the container is down the alert cannot be sent; it is retried on the next
failure.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path

from . import HarnessError, hostkit, trusted

Send = Callable[[str], None]
_SECRETISH = re.compile(
    r"(?i)(\b(?:api[_-]?key|token|secret|password|authorization|bearer)\b\W{0,3})\S+"
    r"|\b[A-Za-z0-9_-]{32,}\b"
)


def redact(text: str) -> str:
    """Drop anything that looks like a credential. A 40-character commit sha is kept."""

    def swap(m: re.Match) -> str:
        if m.group(1):
            return m.group(1) + "[removed]"
        return m.group(0) if re.fullmatch(r"[0-9a-f]{40}", m.group(0)) else "[removed]"

    return _SECRETISH.sub(swap, text)


def hermes_send(target: str) -> Send:
    def send(text: str) -> None:
        p = subprocess.run(
            ["docker", "exec", "-i", "-u", "hermes", "hermes", "hermes", "send", "--to", target,
             "--quiet", "--file", "-"],
            input=text, capture_output=True, text=True, check=False, timeout=60,
        )  # fmt: skip
        if p.returncode != 0:
            raise HarnessError(f"hermes send failed ({p.returncode})")

    return send


def configured_send(cfg: dict) -> Send:
    return hermes_send(str(cfg.get("alerts", {}).get("target", "telegram")))


def state_path(root: Path | None = None) -> Path:
    return (root or trusted.TRUSTED_ROOT).parent / "alert-state.json"


def _read(root: Path | None) -> dict:
    try:
        return json.loads(state_path(root).read_text())
    except (OSError, ValueError):
        return {}  # a lost record can only cause one extra alert


def _write(data: dict, root: Path | None) -> None:
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".alert-")
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def journal_tail(lines: int = 12) -> str:
    p = subprocess.run(
        ["journalctl", "--user", "-u", "harness-reviewer.service", "-n", str(lines),
         "--no-pager", "-o", "cat"],
        capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip
    return p.stdout.strip() or "(no journal lines)"


def runner_failed(send: Send, tail: str, root: Path | None = None) -> bool:
    """Send one alert for this run of failures. True when one was sent now."""
    state = _read(root)
    if state.get("runner_alerted"):
        return False
    send("🛑 harness runner failed. Last journal lines:\n" + redact(tail)[-1500:])
    _write(state | {"runner_alerted": True}, root)
    return True


def runner_recovered(root: Path | None = None) -> None:
    state = _read(root)
    if state.pop("runner_alerted", None) is not None:
        _write(state, root)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv != ["runner"]:
        print("usage: python -m harness.alert runner", file=sys.stderr)
        return 2
    try:
        cfg = tomllib.loads((hostkit.code_root() / "harness.host.toml").read_text())
        runner_failed(configured_send(cfg), journal_tail())
    except (HarnessError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"harness.alert: {redact(str(exc))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
