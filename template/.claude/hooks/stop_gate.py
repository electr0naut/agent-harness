"""Stop hook: block once when code changed after the active ticket's handoff was written."""

import json
import os
import subprocess
import sys
from pathlib import Path


def changed_paths(project_dir: Path) -> list[Path]:
    """Return files with uncommitted changes, excluding harness state."""
    status = subprocess.run(
        ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
        cwd=project_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    paths: list[Path] = []
    entries = iter(status.split("\0"))
    for entry in entries:
        if len(entry) < 4:
            continue
        code, rel = entry[:2], entry[3:]
        if code[0] in "RC":
            next(entries, None)
        path = project_dir / rel
        if not rel.startswith(".harness/") and path.is_file():
            paths.append(path)
    return paths


def block_reason(project_dir: Path) -> str | None:
    """Return why stopping should be blocked, or None to allow it."""
    current = project_dir / ".harness" / "current_ticket"
    if not current.is_file():
        return None
    key = current.read_text(encoding="utf-8").strip()
    handoff = project_dir / ".harness" / "tickets" / key / "handoff.md"
    changed = changed_paths(project_dir)
    if not changed:
        return None
    newest = max(path.stat().st_mtime for path in changed)
    if handoff.is_file() and handoff.stat().st_mtime >= newest:
        return None
    return (
        f"Files changed after the {key} handoff was last written. Ask scribe to update "
        f"{handoff.relative_to(project_dir)} (status, decisions, next step), then stop."
    )


def main() -> None:
    """Read the Stop payload from stdin and print a block decision when needed."""
    payload = json.load(sys.stdin)
    if payload.get("stop_hook_active") or os.environ.get("HARNESS_PIPELINE") == "1":
        return
    project_dir = Path(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or ".")
    reason = block_reason(project_dir)
    if reason is not None:
        json.dump({"decision": "block", "reason": reason}, sys.stdout)


if __name__ == "__main__":
    main()
