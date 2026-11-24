@AGENTS.md

## Claude Code specifics
- For interactive ticket work, start with `claude --agent orchestrator`.
- Lookups go to locator, test runs to test-runner, handoff notes to scribe. A PreToolUse hook enforces the allowed agents and their fixed models.
- Never pass `model` to the Agent tool.
