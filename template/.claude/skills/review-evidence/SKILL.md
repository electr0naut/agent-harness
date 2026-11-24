---
name: review-evidence
description: Report only evidence-backed defects in a diff, scored for confidence. Use for every code review.
---
Report a finding only if all of these hold:

- It points to a changed line in the diff, as file and line.
- It states a concrete failure: this input or state produces this wrong output, crash, data loss or security exposure.
- It is in scope for the ticket's acceptance criteria, or it breaks existing behaviour.

Severity:
- critical: data loss, security exposure, or a crash on the main path.
- high: a wrong result for a valid input within the criteria.
- medium: a wrong result off the main path, or a resource leak.

Do not report style, naming, missing comments, hypothetical future needs or "consider" suggestions.

Confidence, from 0 to 100: how sure you are that the failure happens as stated.
- 90 and above: you traced the exact path.
- Below 50: do not report it.

`test_idea` is the smallest test that would fail if the finding is true.

An empty findings list is a valid and common answer.
