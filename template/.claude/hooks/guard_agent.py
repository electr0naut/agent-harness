"""PreToolUse hook for the Agent tool: allow pinned subagents only, reject model overrides."""

import json
import re
import sys
from pathlib import Path

AGENTS_DIR = Path(__file__).resolve().parent.parent / "agents"
MAIN_THREAD_ONLY = frozenset({"orchestrator"})
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)


def pinned_models(agents_dir: Path) -> dict[str, str]:
    """Return the pinned model of every spawnable agent, keyed by agent name."""
    pins: dict[str, str] = {}
    for path in sorted(agents_dir.glob("*.md")):
        match = FRONTMATTER.match(path.read_text(encoding="utf-8"))
        if match is None:
            continue
        top_level = (
            line.partition(":")
            for line in match.group(1).splitlines()
            if not line.startswith((" ", "\t"))
        )
        fields = {key.strip(): value.strip() for key, _, value in top_level}
        name, model = fields.get("name", ""), fields.get("model", "")
        if name and model and name not in MAIN_THREAD_ONLY:
            pins[name] = model
    return pins


def denial_reason(tool_input: dict[str, object], pins: dict[str, str]) -> str | None:
    """Return why this Agent call must be denied, or None to allow it."""
    agent = str(tool_input.get("subagent_type") or "general-purpose")
    requested = tool_input.get("model")
    if agent not in pins:
        return (
            f"Subagent '{agent}' is not allowed. Use one of: {', '.join(sorted(pins))}. "
            "Lookups go to locator, test runs to test-runner, handoff notes to scribe."
        )
    if requested and requested != pins[agent]:
        return (
            f"Do not pass model='{requested}' to '{agent}'; it is pinned to '{pins[agent]}'. "
            "Repeat the same Agent call without the model argument."
        )
    return None


def main() -> None:
    """Read the PreToolUse payload from stdin and print a deny decision when needed."""
    payload = json.load(sys.stdin)
    reason = denial_reason(payload.get("tool_input", {}), pinned_models(AGENTS_DIR))
    if reason is not None:
        decision = {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
        json.dump({"hookSpecificOutput": decision}, sys.stdout)


if __name__ == "__main__":
    main()
