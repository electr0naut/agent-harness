# agent-harness

A delivery harness for coding agents. It takes tickets one at a time, in dependency order, and lets a
change reach `main` only after deterministic gates, an evidence-based review and a hidden acceptance
suite have passed. It is a personal proof of concept that runs on one Linux host; it is not a product.

The design and the research behind it are in [`docs/DESIGN.md`](docs/DESIGN.md). What was built, in
order, with the acceptance check for each step, is in [`docs/BUILD_SPEC.md`](docs/BUILD_SPEC.md).

## What it does

Each ticket becomes a chain of cards on a [Hermes Agent](https://github.com/NousResearch/hermes-agent)
Kanban board, one card per stage:

| Stage | Who does it | What it produces |
|---|---|---|
| triage | a cheap model | whether the ticket is ready: testable acceptance criteria, bounded scope |
| planner | a strong model | a plan that maps each acceptance criterion to its tests |
| implementer | a model in a container | the change and its tests, on a work branch |
| gatekeeper | no model: `harness.gates` | lint, the full test run, tests per criterion, mutation report |
| reviewer | two models from different labs | findings, each one refuted or proven by a failing test |
| scribe | a cheap model | the handoff note |
| accept | no model: `harness.pipeline` | the hidden suite against the new `main` |

The ideas the code is built around:

- **Evidence, not opinions.** A review finding counts only when a test that fails on the branch proves
  it. One model looks for defects; a model from another lab tries to refute each finding, then proves
  what survives. Unproven findings never block.
- **Hidden acceptance tests.** The tests that decide whether a ticket is accepted are written outside
  the pipeline and kept where the implementing agent cannot read them. A test that passed before and
  fails now holds the queue.
- **Nothing a worker can write is trusted.** Workers run in a container. The host keeps its own bare
  copy of `main`, its own records of what it decided on, and reads diffs only from there
  (`harness.trusted`, `harness.records`).
- **Review depth follows risk.** `harness.risk` puts each change in a tier from the paths it touches
  and the ticket's labels; low-risk changes get a shorter review.
- **One bounded fix pass.** A failed gate or a proven finding goes back to the implementer once
  (`harness.fixloop`). A second failure blocks the ticket for a person.
- **Changes to the harness itself go through jobs.** A job runs as a separate unprivileged user with
  no Docker and no push to the review repository, and asks a proof runner to test its commit in a
  throwaway container (`jobs/`, `harness.jobs`, `harness.proofrun`).

## Layout

| Path | Contents |
|---|---|
| `src/harness/` | the harness: gates, reviewer and gatekeeper runners, acceptance, risk, fix loop, jobs |
| `tools/` | command-line tools for loading tickets, deploying, and recording decisions |
| `schemas/` | JSON schemas for what each stage must return |
| `eval/` | fixture repositories and tickets used to measure the harness itself |
| `jobs/`, `systemd/` | the job launcher and the units that run the harness on the host |
| `template/` | files to copy into a target repository |
| `tests/` | the harness's own tests |

## Running the tests

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/). The harness itself uses only the standard
library.

```bash
uv run --with pytest pytest -q
```

## Status

The configuration in this repository is the one from the host it was developed on: paths such as
`/home/ubay` and `/srv/lab` in `harness.host.toml`, `proof/` and `systemd/` are specific to that
machine. To use it elsewhere, start from `harness.toml` and `docs/BUILD_SPEC.md`.

## Licence

MIT. See [`LICENSE`](LICENSE).
