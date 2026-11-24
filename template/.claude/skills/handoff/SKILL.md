---
name: handoff
description: Write the ticket handoff file with fixed headers, at most 60 lines. Use after each stage and before ending a session.
---
Write `.harness/tickets/<KEY>/handoff.md`, overwriting it, with exactly these headers:

# <KEY> handoff
## Status
One line: stage reached, and done, blocked or escalated.
## Done
Bullets. Each has what changed and where (file or test id).
## Decisions
Bullets. Each has the decision and why.
## Open questions
Bullets, or "none".
## Next step
One concrete action.
## Gotchas
Bullets, or "none". Only things a fresh session would otherwise get wrong.

Rules: at most 60 lines, facts only from your input, no transcript excerpts.
