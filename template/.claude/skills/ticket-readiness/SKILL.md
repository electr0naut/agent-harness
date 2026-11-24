---
name: ticket-readiness
description: Decide whether a ticket is ready for implementation and normalise its acceptance criteria. Use before planning any ticket.
---
A ticket is ready only if all of these hold:

1. Every acceptance criterion is observable: an input or action, and an expected result a test can check.
2. The scope is bounded. You can name the module or area it touches; ask locator if you need to. It does not say "and other improvements" or similar.
3. Every ticket listed as blocking it is done. The input states blocker status; trust it.

Judge only rules 1 to 3. Edge cases the criteria do not mention, input validation and
implementation choices do not make a ticket unready: put them in `questions_for_author` and
keep `ready` true. A criterion that shows the call (`table.unit_price("SKU-1", 10)`) defines
that interface; it does not need a separate signature.

Output fields:
- `acceptance_criteria`: the criteria rewritten as AC1..ACn, keeping the author's values exactly. Do not invent criteria. If one is implied but not written, put it in `questions_for_author`.
- `missing`: which of rules 1 to 3 fail, quoting the ticket text that fails. Nothing else.
- `questions_for_author`: questions that, once answered, would make the ticket ready.
- `ready`: true only when `missing` is empty.
