## {key}: {title}

Risk tier: **{risk_tier}** ({risk_reasons})

### Acceptance criteria and tests
| AC | Test | Fails on base | Passes on head |
|---|---|---|---|
{ac_rows}

### Gates
{gate_rows}

### Review
- Proven (blocking): {proven_count}
- Unproven, refuter agrees (blocking, needs human attention): {unproven_blocking_count}
- Refuted or notes (non-blocking): {note_count}

{findings_list}

### Mutation testing on changed lines
{mutation_summary}

### Cost
{cost_rows}

Handoff: `.harness/tickets/{key}/handoff.md`
