"""D20: evidence and block reports (what the operator's driver wrote), from host-only records."""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from . import HarnessError, acceptance, claude_wait, fallback, publish, records, trusted
from .gates import GIT_SAFE

_USAGE = (
    "import sqlite3,glob,json;rows=[]\n"
    "for db in sorted(glob.glob('/opt/data/profiles/*/state.db')):\n"
    " name=db.split('/')[-2]\n"
    " if name.startswith('bake-'): continue\n"
    " c=sqlite3.connect('file:'+db+'?mode=ro',uri=True)\n"
    " q=('select model,billing_provider,count(*),sum(api_call_count),sum(input_tokens),'\n"
    "    'sum(output_tokens),sum(coalesce(actual_cost_usd,estimated_cost_usd,0)) from sessions '\n"
    "    'where started_at>=? and started_at<? group by model,billing_provider')\n"
    " rows+=[[name,*r] for r in c.execute(q,(T0,T1))]\n"
    "print(json.dumps(rows))"
)


def container_usage(t0: float, t1: float) -> list[list]:
    """Sessions per profile and model while the ticket ran (a report; workers could alter it)."""
    code = _USAGE.replace("T0", repr(float(t0))).replace("T1", repr(float(t1)))
    p = subprocess.run(
        ["docker", "exec", "-u", "hermes", "hermes", "python3", "-I", "-c", code],
        capture_output=True, text=True, check=False, timeout=120,
    )  # fmt: skip
    if p.returncode != 0:
        raise HarnessError(f"the model table could not be read ({p.returncode})")
    return json.loads(p.stdout)


def _git(repo, *args: str) -> str:
    p = subprocess.run(
        ["git", "-C", str(repo), *GIT_SAFE, *args], capture_output=True, text=True, check=False
    )
    if p.returncode != 0:
        raise HarnessError(f"git {args[0]} failed: {p.stderr.strip()[-200:]}")
    return p.stdout


def _clean(text, limit: int) -> str:
    """One line, nothing that would notify a GitHub user or open a code block."""
    return " ".join(str(text).split()).replace("```", "'''")[:limit]


def _findings(review: dict, limit: int) -> str:
    rows = [
        f"- {f.get('id')} [{f.get('severity')}, conf {f.get('confidence')}] "
        f"{f.get('file')}:{f.get('line')} {_clean(f.get('claim'), limit)}"
        for f in review.get("findings", [])
    ]
    return "\n".join(rows) or "none"


def _proofs(review: dict) -> str:
    rows = [
        f"- {p.get('finding_id')}: proven={p.get('proven')} ({_clean(p.get('note'), 120)})"
        f" test `{_clean(p.get('test_id'), 200)}`"
        for p in review.get("proofs", [])
    ]
    return "\n".join(rows) or "none"


def _passes(key: str, base: str | None, root) -> str:
    from . import fixloop  # imported here: fixloop imports the loader, which imports pipeline

    entries = fixloop.attempt_entries(key, base, root)
    return "; ".join(f"pass {e['retry']} ({e['trigger']})" for e in entries) or "no fix pass"


def _models(ctx, t0: float, t1: float) -> str:
    try:
        rows = (ctx.usage or container_usage)(t0, t1)
    except (HarnessError, OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"| (not available: {_clean(exc, 120)}) | | | | | | | |"
    return "\n".join(
        f"| {r[0]} | {r[1]} | {r[2]} | {r[3]} | {r[4]} | {r[5]} | {r[6]} | {float(r[7] or 0):.4f} |"
        for r in rows
    )


def _claude_windows(ctx, t0: float, t1: float) -> str:
    try:
        rows = claude_wait.by_window(claude_wait.use_path(ctx.root), t0, t1)
    except (HarnessError, OSError) as exc:
        return f"Claude's usage windows: not available ({_clean(exc, 120)})."
    lines = [
        f"- {_clean(claude_wait.window_line(r), 300)}; of that, this ticket: {r['span_calls']} "
        f"calls, ${r['span_cost_usd']:.2f}"
        for r in rows
        if r["span_calls"]
    ]
    return (
        "\n".join(["Claude's usage windows these calls counted against:", *lines])
        if lines
        else ("Claude's usage windows: none named by a call of this ticket.")
    )


def _window_start(ctx, entry: dict) -> float:
    """From the load of this ticket, or from the previous ticket's end if that came later."""
    from . import pipeline

    earlier = [
        float(e["scribe_done_at"])
        for e in pipeline.read_registry(ctx.root)
        if e["repo"] == entry["repo"] and e["gate"] != entry["gate"] and e.get("scribe_done_at")
        and float(e["scribe_done_at"]) < float(entry.get("scribe_done_at") or time.time())
    ]  # fmt: skip
    return max([entry["loaded_at"], *earlier])


def _took(data: dict) -> str:
    """How long a gates or review run took; older records carry no time."""
    if "seconds" not in data:
        return "not recorded"
    mut = data.get("mutation", {}).get("seconds")
    return f"{data['seconds']:.0f} s" + (f" (mutation {mut:.0f} s)" if mut is not None else "")


def _times(start: float, end: float, runs: list[dict], approvals: list[dict]) -> str:
    """One row per step in the order they ended, then the two sums a reader wants."""
    rows = [(start, "the ticket could start", "")]
    count: dict[str, int] = {}
    for r in sorted(runs, key=lambda r: r["at"]):
        count[r["kind"]] = count.get(r["kind"], 0) + 1
        rows.append((r["at"], f"{r['kind']} run {count[r['kind']]}", _took(r["data"])))
    rows += [(a["at"], "approval", "") for a in approvals]
    rows.append((end, "scribe done", ""))
    table = "\n".join(
        f"| {name} | {time.strftime('%H:%M:%S', time.gmtime(at))} | {took} |"
        for at, name, took in sorted(rows)
    )
    first = min((r for r in runs if r["kind"] == "gates"), key=lambda r: r["at"], default=None)
    before = (
        f"{first['at'] - float(first['data']['seconds']) - start:.0f} s"
        if first and "seconds" in first["data"]
        else "not recorded"
    )
    return (
        f"| step | ended (UTC) | took |\n|---|---|---|\n{table}\n\n"
        f"Before the first gates run (triage, plan, implementation): {before}. "
        f"Whole ticket: {end - start:.0f} s."
    )


def ticket_report(ctx, entry: dict) -> tuple[str, str]:
    """(markdown, patch). Everything comes from the trusted repository and host-only records."""
    key, since = entry["key"], entry["loaded_at"]
    approvals = records.load(key, "approval", since, ctx.root)
    gates = records.load(key, "gates", since, ctx.root)
    review_records = records.load(key, "review", since, ctx.root)
    reviews = [r["data"] for r in review_records]
    base = approvals[-1]["data"]["base"] if approvals else None
    head = approvals[-1]["data"]["head"] if approvals else None
    tr = trusted.trusted_repo(ctx.kit / "work" / entry["repo"], ctx.root)
    if base:
        patch = _git(tr, "format-patch", "--stdout", f"{base}..{head}")
        log = _git(tr, "log", "--format=%h %s", f"{base}..{head}").strip()
        source = f"`{key}.patch` (`git format-patch {base[:7]}..{head[:7]}` of the trusted repo)."
    else:
        patch, log, source = "", "(no approval record)", "none: there is no approval record."
    gate = gates[-1]["data"] if gates else {}
    review = reviews[-1] if reviews else {}
    mut = gate.get("mutation", {})
    survivors = "\n".join(
        f"- {s['file']}:{s['line']} `{_clean(s['original'], 70)}` -> `{_clean(s['mutated'], 50)}` "
        f"ACs {s['acs']}"
        for s in mut.get("survivors", [])[:12]
    )
    earlier = "".join(
        f"\n### review {n} (cost ${r.get('cost_usd')}, decision {r.get('decision')})"
        f"{fallback.said(r)}\n"
        f"{_findings(r, 200)}\n{_proofs(r)}\n"
        for n, r in enumerate(reviews[:-1], 1)
    )
    claude = sum(float(r.get("cost_usd") or 0) for r in reviews)
    used = review.get("copies")
    copies_line = (
        f"commit `{used['commit'][:12]}`, design sha256 `{used['design_sha256'][:12]}`"
        if used
        else "none recorded"
    )
    result = entry["result"]
    notes = []
    if entry["held"]:
        notes.append(
            f"**The queue holds** ({acceptance.hold_reason(result)}). Nothing after {key} starts "
            "until a "
            f"`release` decision for {key} (or for a `hold before` card)."
        )
    if result.get("gate_was_open"):
        notes.append("**Warning:** the gate card was already completed, and not by the runner.")
    if result.get("ran_beside"):
        notes.append(f"**Warning:** cards ran during the hidden run: {result['ran_beside']}.")
    if mut.get("error"):  # report-only, so the gates can pass without it: say so where it is read
        notes.append("**Warning:** the mutation run gave no result; the gates passed without it.")
    risk = review.get("risk", {})
    start = _window_start(ctx, entry)
    end = float(entry.get("scribe_done_at") or time.time())
    tier = (
        f"- Tier: **{risk.get('tier')}** ({risk.get('reason')}); refuter skipped: "
        f"{risk.get('refuter_skipped')}"
    )
    gates_line = (
        f"- Gates: passed **{gate.get('passed')}**; valid tests {len(gate.get('valid_tests', []))};"
        f" lint {gate.get('lint', {}).get('passed')}; pass_to_pass "
        f"{gate.get('pass_to_pass', {}).get('passed')}"
    )
    static = (  # D23; absent from older gate records and from mutmut
        f", static (not measured) {mut['static_not_measured']}"
        if "static_not_measured" in mut
        else ""
    )
    mutation_line = (
        f"- Mutation ({mut.get('engine')}): killed {mut.get('killed')}, survived "
        f"{mut.get('survived')}, timeout {mut.get('timeout')}, no tests {mut.get('no_tests')}, "
        f"unrun {mut.get('unrun')}{static}; incomplete: {mut.get('incomplete')}; error: "
        f"{_clean(mut.get('error'), 300)}"
    )
    md = f"""# {key}: evidence

Patch: {source}
```
{log}
```

## Models and cost (sessions started while this ticket ran)
| profile | model | provider | sessions | api calls | input tok | output tok | cost USD |
|---|---|---|---|---|---|---|---|
{_models(ctx, start, end)}

Claude on the review(s): **${claude:.4f}**.
{_claude_windows(ctx, start, end)}

## Times
{_times(start, end, gates + review_records, approvals)}

## Tier, gates, mutation
{tier}
{gates_line}
{mutation_line}
- Survivors (up to 12):
{survivors or "none"}
- Host copies the review read: {copies_line}

## Reviews that led to a fix pass{earlier or " (none)"}

## Findings and proofs (final review){fallback.said(review)}
Findings:
{_findings(review, 160)}

Proofs:
{_proofs(review)}

Decision: {review.get("decision")}

## Fix pass
{_passes(key, base, ctx.root)}

## Hidden acceptance suite
{result["markdown"]}
"""
    if notes:
        md += "\n" + "\n\n".join(notes) + "\n"
    return md, patch


def queue_ticket(ctx, entry: dict) -> None:
    tg = publish.target(ctx.repo_cfg(entry["repo"]), entry["repo"])
    if tg is None:
        return
    key = entry["key"]
    md, patch = ticket_report(ctx, entry)
    files = {f"{tg.folder}/{key}.md": md}
    if patch:
        files[f"{tg.folder}/{key}.patch"] = patch
    why = acceptance.hold_reason(entry["result"])
    held = (  # a plain regression reads as before; D24's reason names the files and counts
        "landed, but the hidden suite REGRESSED; the queue holds"
        if why == "hidden regression"
        else f"landed, but the queue HOLDS ({why})"
    )
    state = held if entry["held"] else "completed on the trusted main"
    publish.enqueue(
        tg, f"ticket-{entry['gate']}", files, f"{entry['repo']} {key}: evidence",
        f"{key} {state}: patch and evidence in {tg.folder}/{key}.md", root=ctx.root,
    )  # fmt: skip


DIFF_LINES = 400  # a longer diff is cut, and the report says how much is left out


def _fenced(text: str, lang: str = "diff") -> str:
    """A code block that the text cannot close: its fence is longer than any run of backticks in
    it. A text over `DIFF_LINES` lines is cut, with the count."""
    lines = text.rstrip("\n").split("\n") if text.strip() else ["(empty)"]
    cut = len(lines) - DIFF_LINES
    shown = "\n".join(lines[:DIFF_LINES])
    fence = "`" * max(3, 1 + max((len(m) for m in re.findall("`+", shown)), default=0))
    note = (
        f"\n\n**Cut:** {DIFF_LINES} of {len(lines)} lines shown, {cut} left out." if cut > 0 else ""
    )
    return f"{fence}{lang}\n{shown}\n{fence}{note}"


def _failing_items(report: dict) -> list[str]:
    out = []
    for k in ("missing_acs", "unknown_acs", "unmapped", "passes_on_base", "fails_on_head",
              "removed_ids", "deleted_test_files", "over_budget"):  # fmt: skip
        if report.get(k):
            out.append(f"- `{k}`: {_clean(json.dumps(report[k]), 900)}")
    for k in ("lint", "typecheck", "pass_to_pass"):
        if isinstance(report.get(k), dict) and report[k].get("passed") is False:
            out.append(f"- `{k}` failed (exit {report[k].get('exit')})")
    return out


def _gates_summary(report: dict) -> str:
    m = report.get("mutation") or {}
    mutation = m.get("summary") or m.get("skipped") or "no counts"
    if m.get("error"):
        mutation += f"; error: {_clean(m['error'], 300)}"
    return (
        f"passed **{report.get('passed')}**; missing ACs {report.get('missing_acs')}; new tests "
        f"{len(report.get('new_ids', []))}, valid {len(report.get('valid_tests', []))}; lint "
        f"{report.get('lint', {}).get('passed')}; pass_to_pass "
        f"{report.get('pass_to_pass', {}).get('passed')}.\nMutation: {_clean(mutation, 500)}"
    )


def base_tests_evidence(ctx, entry: dict) -> str:
    """D25: what a person needs to decide a "the fix pass edited base tests" block, from the host's
    own records and the trusted repository. Never from a run folder, and the host runs no git in
    a work repository: the trusted one holds the same commits, fetched when the gates ran."""
    from . import fixloop  # as in `_passes`: an import at the top would close a cycle

    key, repo = entry["key"], entry["repo"]
    gates = records.load(key, "gates", entry["loaded_at"], ctx.root)
    if not gates:
        raise HarnessError("there is no gates record for this load")
    latest = gates[-1]["data"]
    base, head = latest["base"], latest["head"]
    # the head the block rule compares with: the first fix pass's entry of this attempt
    tried = [e for e in fixloop.attempt_entries(key, base, ctx.root) if e.get("head")]
    if not tried:
        raise HarnessError("the fix ledger names no first head for this attempt")
    first_head = tried[0]["head"]
    first = next((g["data"] for g in gates if g["data"].get("head") == first_head), None)
    tr = trusted.trusted_repo(Path(repo), ctx.root)
    globs = ctx.repo_cfg(repo).get("commands", {}).get("test_globs", ["tests/*"])
    named = fixloop.base_tests_changed(tr, base, first_head, head, globs)
    if not named:
        raise HarnessError("no test file that exists on base differs between the two heads")
    paths = [f":(literal){n}" for n in named]
    show = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames")
    items = _failing_items(first) if first is not None else []
    why = "\n".join(items) or (
        "- none recorded (the fix pass came from the review)"
        if first is not None
        else "- there is no gates record at that head"
    )
    return "\n\n".join(
        [
            "## To decide this block",
            f"base `{base}`, first head `{first_head}`, head now `{head}`. Base test files the fix "
            f"pass changed: {', '.join(f'`{n}`' for n in named)}.",
            f"### 1. Failing items of the first gates run\n{why}",
            f"### 2. The fix pass's diff of those files\n"
            f"{_fenced(_git(tr, *show, first_head, head, '--', *paths))}",
            f"### 3. The whole ticket's diff of those files\n"
            f"{_fenced(_git(tr, *show, base, head, '--', *paths))}",
            f"### 4. Files the fix pass touched\n"
            f"{_fenced(_git(tr, *show, '--stat', first_head, head), '')}",
            f"### 5. Latest gates record\n{_gates_summary(latest)}",
        ]
    )


def block_report(ctx, entry: dict, info: dict) -> str:
    key, since = entry["key"], entry["loaded_at"]
    have = [
        f"{kind} x{len(records.load(key, kind, since, ctx.root))}"
        for kind in ("gates", "review", "approval")
    ]
    gates = records.load(key, "gates", since, ctx.root)
    latest = gates[-1]["data"] if gates else None
    reviews = records.load(key, "review", since, ctx.root)
    head = (
        f"Head the latest gates ran on (full sha): `{info['head']}`"
        if info["head"]
        else "Head: the gates have not run on this ticket."
    )
    parts = [
        f"# {key}: BLOCKED for a human",
        f"## {info['title']} ({info['card']}) is blocked ({info['kind'] or 'no kind'})",
        f"Reason: {_clean(info['reason'], 1500)}",
        head,
        f"Host records for this load: {', '.join(have)}.",
        f"Fix passes: {_passes(key, latest.get('base') if latest else None, ctx.root)}",
    ]
    if latest:
        parts.append(
            f"Latest gates: passed {latest.get('passed')}; missing ACs {latest.get('missing_acs')}"
        )
    if reviews:
        r = reviews[-1]["data"]
        parts.append(
            f"## Latest review (cost ${r.get('cost_usd')}, decision {r.get('decision')})"
            f"{fallback.said(r)}\n"
            f"{_findings(r, 300)}\n{_proofs(r)}"
        )
    from . import fixloop

    if fixloop.BASE_TESTS_BLOCK in info["reason"]:
        try:
            parts.append(base_tests_evidence(ctx, entry))
        except (HarnessError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            parts.append(f"## To decide this block\n(not available: {_clean(str(exc), 300)})")
    return "\n\n".join(parts) + "\n"


def queue_block(ctx, entry: dict, info: dict) -> None:
    tg = publish.target(ctx.repo_cfg(entry["repo"]), entry["repo"])
    if tg is None:
        return
    key = entry["key"]
    md = block_report(ctx, entry, info)
    path = f"{tg.folder}/{key}-block-{info['id']}.md"
    publish.enqueue(
        tg, f"block-{info['id']}", {path: md, f"{tg.folder}/{key}.md": md},
        f"{entry['repo']} {key}: block report",
        f"{key} BLOCKED: {_clean(info['title'], 80)}. Reason in {path}", root=ctx.root,
    )  # fmt: skip


__all__ = ["block_report", "queue_block", "queue_ticket", "ticket_report"]
