# Agent rules for this repository

These rules apply to every coding agent (Claude Code, Codex, Gemini) working in this repository.

## Commands
- Lint: `@@LINT@@`
- All tests: `@@TEST_FULL@@`
- One test: `@@TEST_ONE@@` (replace `{id}` with the test id)

## Scope
- Work only on the ticket named in `.harness/current_ticket`. Its folder is `.harness/tickets/<KEY>/`.
- Change only what the acceptance criteria need. Note anything else in the handoff; do not fix it.

## Tests
- Every acceptance criterion gets 1 to 3 tests that check behaviour through the public interface.
- The harness rejects new tests that already pass on the base commit, and flags edits to existing tests.

## Review findings
- A finding needs a changed line, a concrete failure and a confidence score. Style is not a finding.

## Handoff
- `.harness/tickets/<KEY>/handoff.md` is the source of truth for status in a fresh session. Read it first.
