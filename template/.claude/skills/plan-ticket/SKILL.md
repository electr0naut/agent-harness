---
name: plan-ticket
description: Plan a ready ticket as small steps with an acceptance-criterion-to-test map. Use after readiness and before any code change.
---
Inputs: the ticket, its normalised acceptance criteria, and the handoff file if one exists.

1. Research with locator. Record the files and symbols you will touch, and the existing tests near them.
2. Steps: each step names its files and the change. Keep to what the criteria need. Anything else goes in `out_of_scope`.
3. `ac_tests`: for each criterion, 1 to 3 tests. Each test checks one behaviour through the public interface and is named `test_<unit>_<condition>_<expected>`. Give the full runnable test id and what it asserts.
   - Plan no tests for unchanged behaviour.
   - Plan no tests of private helpers or of mocks of code we own.
4. `risk_notes`: anything that touches auth, money, data migration, concurrency or public APIs, and any existing test you expect to change, with the reason.
5. Keep the plan under 80 lines when rendered as Markdown.
