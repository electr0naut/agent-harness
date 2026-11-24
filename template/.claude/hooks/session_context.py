"""SessionStart hook: re-inject the routing rules and the active ticket's handoff."""

import json
import os
import sys
from pathlib import Path

ROUTING = (
    "Routing is enforced by hooks: lookups go to locator, test runs to test-runner, "
    "handoff notes to scribe, code changes to implementer, reviews to reviewer. "
    "Never pass a model argument to the Agent tool."
)
MAX_HANDOFF_LINES = 60


def build_context(project_dir: Path) -> str:
    """Return the routing rules followed by the head of the active ticket's handoff."""
    current = project_dir / ".harness" / "current_ticket"
    if not current.is_file():
        return ROUTING
    key = current.read_text(encoding="utf-8").strip()
    handoff = Path(".harness") / "tickets" / key / "handoff.md"
    parts = [ROUTING]
    if (project_dir / handoff).is_file():
        lines = (project_dir / handoff).read_text(encoding="utf-8").splitlines()
        parts.append(f"Active ticket {key}; handoff from {handoff}:")
        parts.extend(lines[:MAX_HANDOFF_LINES])
    else:
        parts.append(f"Active ticket {key}; no handoff yet. Ask scribe to create {handoff}.")
    return "\n".join(parts)


def main() -> None:
    """Read the SessionStart payload from stdin and print additional context."""
    payload = json.load(sys.stdin)
    if os.environ.get("HARNESS_PIPELINE") == "1":
        return  # pipeline stages get their whole context from the driver's prompt
    project_dir = Path(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or ".")
    output = {"hookEventName": "SessionStart", "additionalContext": build_context(project_dir)}
    json.dump({"hookSpecificOutput": output}, sys.stdout)


if __name__ == "__main__":
    main()
