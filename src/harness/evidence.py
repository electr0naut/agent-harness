"""D20: evidence and block reports (what the operator's driver wrote), from host-only records."""

from __future__ import annotations

import json
import subprocess
import time

from . import HarnessError, acceptance, publish, records, trusted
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


def ticket_report(ctx, entry: dict) -> tuple[str, str]:
    """(markdown, patch). Everything comes from the trusted repository and host-only records."""
    key, since = entry["key"], entry["loaded_at"]
    approvals = records.load(key, "approval", since, ctx.root)
    gates = records.load(key, "gates", since, ctx.root)
    reviews = [r["data"] for r in records.load(key, "review", since, ctx.root)]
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
        f"\n### review {n} (cost ${r.get('cost_usd')}, decision {r.get('decision')})\n"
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

## Tier, gates, mutation
{tier}
{gates_line}
{mutation_line}
- Survivors (up to 12):
{survivors or "none"}
- Host copies the review read: {copies_line}

## Reviews that led to a fix pass{earlier or " (none)"}

## Findings and proofs (final review)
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
            f"## Latest review (cost ${r.get('cost_usd')}, decision {r.get('decision')})\n"
            f"{_findings(r, 300)}\n{_proofs(r)}"
        )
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
