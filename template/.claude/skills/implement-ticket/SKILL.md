---
name: implement-ticket
description: Implement a planned ticket or a fix list, with exactly the planned tests. Use for every code change in the pipeline.
---
1. For each criterion, write the planned tests, then the code that makes them pass. The harness runs every new test against the base commit, so a test that already passes there will be flagged.
2. Change only the files in the plan. If another file must change, add it to `notes` with the reason.
3. Do not modify existing tests unless a criterion requires it. List every modified existing test, with the reason, in `modified_existing_tests`.
4. Extra tests beyond the plan are allowed only for a bug you found while implementing. List each one in `extra_tests` with the reason.
5. Before finishing, ask test-runner to run the lint command and the tests for the files you changed. Fix failures.
6. Fix lists (review findings or mutation survivors): each item names a failing test or a surviving mutant. Make that test pass, or kill that mutant with one targeted test, and change nothing else.

Return only the JSON object the schema asks for.
