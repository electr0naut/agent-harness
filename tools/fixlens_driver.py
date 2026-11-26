"""D6 operator driver: wait for each FIX Lens ticket, then write its evidence and report it.

For every ticket, in order: wait until its `scribe` card is done (or a card of the ticket stays
blocked), then write `FXL-<n>.patch` (git format-patch of the ticket's approved commits, taken from
the host-only trusted repo) and `FXL-<n>.md` (models, cost, tier, gates, findings and proofs,
mutation survivors, fix pass) into docs/agent-harness/fix-lens/runs/, push and comment on PR #47.
On a block it writes the reason into FXL-<n>.md, comments, and STOPS: it never unblocks anything.
It changes nothing in the fix-lens repository or its trusted main.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

KIT = Path("/srv/lab/agent-harness")
WORK = KIT / "work"
PD = Path.home() / "product-design"
OUT = PD / "docs" / "agent-harness" / "fix-lens" / "runs"
TRUSTED = Path.home() / ".local" / "state" / "agent-harness" / "trusted" / "fix-lens.git"
LEDGER = Path.home() / ".local" / "state" / "agent-harness" / "fix-ledger.json"
KEYS = [f"FXL-{i}" for i in range(1, 8)]
STATE = Path.home() / ".local" / "state" / "agent-harness"
HIDDEN = STATE / "acceptance" / "fix-lens"  # host-only; the reviewer's hidden tests (D10)
HISTORY = STATE / "acceptance-history" / "fix-lens.json"
HOST_KIT = Path.home() / ".local" / "share" / "agent-harness" / "kit"
BRANCH = "claude/amazing-gauss-xk4abw"
GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]


def sh(argv, cwd=None, check=True) -> str:
    p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
    if check and p.returncode:
        raise RuntimeError(f"{' '.join(argv[:4])} failed: {p.stderr.strip()[:300]}")
    return p.stdout


def board() -> list[dict]:
    out = sh(["docker", "exec", "-u", "hermes", "hermes", "hermes", "kanban", "list", "--json"])
    return json.loads(out)


def cards_of(key: str, cards: list[dict]) -> list[dict]:
    return [c for c in cards if c["title"].startswith(f"{key} ·") or c["title"] == key]


def state(key: str) -> tuple[str, list[dict]]:
    cards = cards_of(key, board())
    scribe = [c for c in cards if c["title"] == f"{key} · scribe"]
    if scribe and scribe[0]["status"] == "done":
        return "done", cards
    blocked = [c for c in cards if c["status"] == "blocked"]
    return ("blocked" if blocked else "running"), cards


def block_id(cards: list[dict]) -> str:
    """Names one block: each blocked card with how many times it has been blocked, so the same card
    blocking again after an unblock is a new block even if no poll saw it running."""
    out = []
    for c in cards:
        if c["status"] != "blocked":
            continue
        shown = json.loads(
            sh(["docker", "exec", "-u", "hermes", "hermes", "hermes", "kanban", "show", c["id"],
                "--json"])
        )  # fmt: skip
        n = sum(1 for e in shown.get("events", []) if e.get("kind") == "blocked")
        out.append(f"{c['id']}-{n}")
    return "_".join(sorted(out))


def wait(key: str, reported: set[str]) -> tuple[str, list[dict], str]:
    """Until `key` is done, or blocked in a way not reported yet. A block never ends the driver: it
    keeps polling until the card moves on (D15: an unblock or release applied by the runner)."""
    while True:
        try:
            st, cards = state(key)
            if st == "done":
                return st, cards, ""
            if st == "blocked":
                time.sleep(25)  # a fix pass blocks then archives its failed card: look again
                st, cards = state(key)
                if st == "done":
                    return st, cards, ""
                if st == "blocked":
                    bid = block_id(cards)
                    if bid not in reported:
                        return st, cards, bid
        except (RuntimeError, ValueError, OSError) as exc:  # docker or the board, briefly away
            print(f"poll failed, trying again: {exc}", flush=True)
        time.sleep(30)


def usage(t0: float, t1: float) -> list[tuple]:
    code = (
        "import sqlite3,glob,json;rows=[]\n"
        "for db in sorted(glob.glob('/opt/data/profiles/*/state.db')):\n"
        " c=sqlite3.connect('file:'+db+'?mode=ro',uri=True)\n"
        ' q="select model,billing_provider,count(*),sum(api_call_count),sum(input_tokens),'
        "sum(output_tokens),sum(coalesce(actual_cost_usd,estimated_cost_usd,0)) from sessions "
        'where started_at>=? and started_at<? group by model,billing_provider"\n'
        f" if not db.split('/')[-2].startswith('bake-'):\n"
        f"  rows+=[[db.split('/')[-2],*r] for r in c.execute(q,({t0},{t1}))]\n"
        "print(json.dumps(rows))"
    )
    return json.loads(sh(["docker", "exec", "hermes", "python3", "-I", "-c", code]))


def attempt_ledger(key: str, base: str) -> list[dict]:
    """The fix passes of this attempt: after the latest reset (D11) of this key and base."""
    out: list[dict] = []
    for e in jload(LEDGER) or []:
        if e["key"] != key:
            continue
        if e.get("approved_test_edit"):
            continue  # D13: a person's approval, not a fix pass
        if e.get("reset"):
            if e.get("base") == base:
                out = []
        elif e.get("base", base) == base:
            out.append(e)
    return out


def jload(p: Path):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def evidence(key: str, cards: list[dict], t0: float) -> str:
    run = WORK / "runs" / key
    scribe = next(c for c in cards if c["title"] == f"{key} · scribe")
    t1 = float(scribe["completed_at"] or time.time())
    base = (run / "base.txt").read_text().strip()
    patch = sh([*GIT, "-C", str(TRUSTED), "format-patch", "--stdout", f"{base}..main"])
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{key}.patch").write_text(patch)
    log = sh([*GIT, "-C", str(TRUSTED), "log", "--format=%h %s", f"{base}..main"]).strip()
    gates, review = jload(run / "gates.json") or {}, jload(run / "review.json") or {}
    ledger = attempt_ledger(key, base)
    mut = gates.get("mutation", {})
    models = "\n".join(
        f"| {r[0]} | {r[1]} | {r[2]} | {r[3]} | {r[4]} | {r[5]} | {r[6]} | {r[7]:.4f} |"
        for r in usage(t0, t1)
    )
    reviews = sorted(run.glob("review-*.json"))
    claude = review.get("cost_usd", 0) + sum((jload(p) or {}).get("cost_usd", 0) for p in reviews)
    earlier = ""
    for p in reviews:  # reviews that triggered a fix pass: what they found and proved
        r = jload(p) or {}
        earlier += f"\n### {p.name} (cost ${r.get('cost_usd')}, decision {r.get('decision')})\n"
        for f in r.get("findings", []):
            earlier += f"- {f['id']} [{f['severity']}, conf {f['confidence']}] {f['file']}:{f['line']} {f['claim'][:200]}\n"
        for q in r.get("proofs", []):
            earlier += f"- proof {q['finding_id']}: proven={q.get('proven')} ({q.get('note')}) test `{q.get('test_id')}`\n"
    finds = (
        "\n".join(
            f"- {f['id']} [{f['severity']}, conf {f['confidence']}] {f['file']}:{f['line']} {f['claim'][:160]}"
            for f in review.get("findings", [])
        )
        or "none"
    )
    proofs = (
        "\n".join(
            f"- {p['finding_id']}: proven={p.get('proven')} ({p.get('note')})"
            for p in review.get("proofs", [])
        )
        or "none"
    )
    surv = (
        "\n".join(
            f"- {s['file']}:{s['line']} `{s['original'][:70]}` -> `{s['mutated'][:50]}` ACs {s['acs']}"
            for s in mut.get("survivors", [])[:12]
        )
        or "none"
    )
    fix = (
        "; ".join(f"pass {e['retry']} ({e['trigger']})" for e in ledger)
        if ledger
        else "no fix pass"
    )
    md = f"""# {key}: evidence

Patch: `{key}.patch` (`git format-patch {base[:7]}..main` of the trusted repo; commits below).
```
{log}
```

## Models and cost (sessions started while this ticket ran)
| profile | model | provider | sessions | api calls | input tok | output tok | cost USD |
|---|---|---|---|---|---|---|---|
{models}

Claude (refuter and prover) on the review(s): **${claude:.4f}**.

## Tier, gates, mutation
- Tier: **{review.get("risk", {}).get("tier")}** ({review.get("risk", {}).get("reason")}); refuter skipped: {review.get("risk", {}).get("refuter_skipped")}
- Gates: passed **{gates.get("passed")}**; valid tests {len(gates.get("valid_tests", []))}; lint {gates.get("lint", {}).get("passed")}; pass_to_pass {gates.get("pass_to_pass", {}).get("passed")}
- Mutation ({mut.get("engine")}): killed {mut.get("killed")}, survived {mut.get("survived")}, timeout {mut.get("timeout")}, no tests {mut.get("no_tests")}, unrun {mut.get("unrun")}, {mut.get("seconds")} s; incomplete: {mut.get("incomplete")}; warning: {mut.get("warning")}; error: {mut.get("error")}
- Survivors (up to 12):
{surv}

## Reviews that led to a fix pass{earlier or " (none)"}

## Findings and proofs (final review)
Findings:
{finds}

Proofs:
{proofs}

Decision: {review.get("decision")}

## Fix pass
{fix}
"""
    (OUT / f"{key}.md").write_text(md)
    return md


# Runs harness.acceptance once, keeping the rows its scoring run returned, so the failing tests can
# be named without putting the hidden tests on disk a second time.
NAMED = """
import sys
from harness import acceptance, score
seen = []
real = score.score
def keep(*a, **k):
    seen.append(real(*a, **k))
    return seen[-1]
score.score = keep
code = acceptance.main(sys.argv[1:])
if seen:
    _sha, rows, names = seen[-1]
    bad = [(t, s) for t, s in rows if s != "pass" and t.split(" > ")[0].rsplit("/", 1)[-1] in names]
    print("\\nFailing hidden tests, by name:\\n")
    print("\\n".join(f"- `{t}` ({s})" for t, s in sorted(bad)) or "- none")
raise SystemExit(code)
"""


def hidden_suite(key: str) -> tuple[str, bool]:
    """Run the hidden acceptance suite on the trusted main with the deployed kit (D10).
    Returns (markdown for FXL-<n>.md, regression?). Not enabled until the host folder exists."""
    if not any(HIDDEN.glob("*.test.js")):
        return "Hidden acceptance suite: not enabled (no host-only folder yet).", False
    p = subprocess.run(
        [
            sys.executable, "-B", "-c", NAMED, "--repo", str(WORK / "fix-lens"),
            "--hidden", str(HIDDEN), "--history", str(HISTORY), "--ticket", key, "--markdown",
        ],  # fmt: skip
        env={**os.environ, "PYTHONPATH": str(HOST_KIT / "src")},
        capture_output=True,
        text=True,
        check=False,
        timeout=1800,
    )
    if p.returncode in (0, 4):
        return p.stdout.strip(), p.returncode == 4
    return f"Hidden acceptance suite FAILED to run (exit {p.returncode}): {p.stderr.strip()[-400:]}", True


def hold_next(key: str, nxt: str | None) -> str:
    """After a regression: an unassigned hold card that the next ticket's triage waits on."""
    body = WORK / f"hold-acceptance-{key}.md"
    body.write_text(f"Hold: hidden acceptance regression after {key}.\nComplete this card to go on.\n")
    kb = ["docker", "exec", "-u", "hermes", "hermes", "hermes", "kanban"]
    out = sh([*kb, "create", f"hold before {nxt}" if nxt else f"HOLD: acceptance regression after {key}", "--body-file", str(body),
              "--idempotency-key", f"hold:acc:{key}", "--json"])  # fmt: skip
    hold = json.loads(out)["id"]
    tri = next((c["id"] for c in board() if nxt and c["title"] == f"{nxt} · triage"), None)
    if tri:
        sh([*kb, "link", hold, tri])
    return f"hold card {hold}" + (f" linked to {nxt} triage {tri}" if tri else " (no next ticket)")


def run_summary(key: str) -> str:
    """What the run files say, for a block: fix pass, both reviews, gates, costs."""
    run = WORK / "runs" / key
    try:
        base = (run / "base.txt").read_text().strip()
    except OSError:
        base = ""
    ledger = attempt_ledger(key, base)
    out = ["## Run summary"]
    out.append(
        "Fix pass: "
        + ("; ".join(f"pass {e['retry']} triggered by {e['trigger']}" for e in ledger) or "none")
    )
    for name, title in (("gates-1.json", "First attempt's gates"), ("gates.json", "Latest gates")):
        g = jload(run / name)
        if g:
            bad = {
                k: v
                for k, v in g.items()
                if k
                in (
                    "passed",
                    "missing_acs",
                    "fails_on_head",
                    "unmapped",
                    "over_budget",
                    "unknown_acs",
                )
                and v not in ([], {}, None)
            }
            out.append(
                f"- {title}: {json.dumps(bad)[:400]}; lint {g.get('lint', {}).get('passed')}; pass_to_pass {g.get('pass_to_pass', {}).get('passed')}"
            )
    for name, title in (("review-1.json", "First review"), ("review.json", "Latest review")):
        r = jload(run / name)
        if not r:
            continue
        out.append(
            f"\n### {title}: tier {r.get('risk', {}).get('tier')}, cost ${r.get('cost_usd')}, decision {r.get('decision')}"
        )
        for f in r.get("findings", []):
            out.append(
                f"- {f['id']} [{f['severity']}, conf {f['confidence']}] {f['file']}:{f['line']} {f['claim'][:300]}"
            )
            out.append(f"  failure: {f['failure'][:300]}")
        for p in r.get("proofs", []):
            out.append(
                f"- proof {p['finding_id']}: proven={p.get('proven')} ({p.get('note')}); test `{p.get('test_id')}`"
            )
    fx = jload(run / "fix-1.json")
    if fx:
        out.append(f"\nFix feedback trigger: {fx.get('trigger')}")
    return "\n".join(out)


def head_line(run: Path) -> str:
    """The latest gated head in full (FXL-8-review): what an approval decision file must name."""
    head = (jload(run / "gates.json") or {}).get("head")
    return f"Head the latest gates ran on (full sha): `{head}`" if head else "Head: no gates report yet."


def blocked_note(key: str, cards: list[dict]) -> str:
    bad = [c for c in cards if c["status"] == "blocked"]
    lines = []
    for c in bad:
        shown = sh(
            ["docker", "exec", "-u", "hermes", "hermes", "hermes", "kanban", "show", c["id"]],
            check=False,
        )
        tail = "\n".join(shown.strip().splitlines()[-14:])
        lines.append(f"## {c['title']} ({c['id']}) is blocked\n```\n{tail}\n```")
    run = WORK / "runs" / key
    files = ", ".join(sorted(p.name for p in run.glob("*"))) if run.exists() else "none"
    md = (
        f"# {key}: BLOCKED for a human\n\n"
        + "\n\n".join(lines)
        + f"\n\nRun files: {files}\n\n{head_line(run)}\n\n{run_summary(key)}\n"
    )
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{key}.md").write_text(md)
    return md


def publish(key: str, headline: str, *extra: Path) -> None:
    sh(["git", "add", f"docs/agent-harness/fix-lens/runs/{key}.md"], cwd=PD)
    for path in extra:
        sh(["git", "add", str(path.relative_to(PD))], cwd=PD)
    patch = OUT / f"{key}.patch"
    if patch.exists():
        sh(["git", "add", str(patch.relative_to(PD))], cwd=PD)
    sh(
        [
            "git",
            "commit",
            "-q",
            "-m",
            f"FIX Lens {key}: evidence\n\nCo-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>",
        ],
        cwd=PD,
    )
    for attempt in range(
        5
    ):  # the reviewer pushes to the same branch: pull, then push, again if needed
        sh(["git", "pull", "-q", "--rebase", "origin", BRANCH], cwd=PD, check=False)
        if (
            subprocess.run(
                ["git", "push", "-q", "origin", f"HEAD:{BRANCH}"], cwd=PD, capture_output=True
            ).returncode
            == 0
        ):
            break
        time.sleep(3 + attempt * 3)
    else:
        raise RuntimeError("could not push the evidence after 5 tries")
    sha = sh(["git", "rev-parse", "--short", "HEAD"], cwd=PD).strip()
    sh(
        [
            "gh",
            "pr",
            "comment",
            "47",
            "--body",
            f"{headline} (docs/agent-harness/fix-lens/runs/{key}.md, {sha})",
        ],
        cwd=PD,
    )


def main() -> int:
    keys = sys.argv[1].split(",") if len(sys.argv) > 1 else KEYS
    t0 = float((WORK / (sys.argv[2] if len(sys.argv) > 2 else "fixlens.start")).read_text())
    reported: set[str] = set()
    for key in keys:
        while True:
            st, cards, bid = wait(key, reported)
            if st != "blocked":
                break
            note = blocked_note(key, cards)
            copy = OUT / f"{key}-block-{bid}.md"  # kept: the landing report replaces <key>.md
            copy.write_text(note)
            publish(
                key,
                f"FIX Lens {key} BLOCKED for a human; the queue holds. Reason in the file; I will not unblock it",
                copy,
            )
            reported.add(bid)
            print(f"{key} blocked ({bid}); still watching", flush=True)
        evidence(key, cards, t0)
        acc, regressed = hidden_suite(key)
        with (OUT / f"{key}.md").open("a") as fh:
            fh.write(f"\n## Hidden acceptance suite\n{acc}\n")
        if regressed:
            nxt = keys[keys.index(key) + 1] if keys.index(key) + 1 < len(keys) else None
            with (OUT / f"{key}.md").open("a") as fh:
                fh.write(f"\n**The queue holds:** {hold_next(key, nxt)}. Nothing was unblocked.\n")
            publish(key, f"FIX Lens {key} landed, but the hidden suite REGRESSED; the queue holds")
            print(f"{key} regression; the next ticket is held; still watching", flush=True)
        scribe = next(c for c in cards if c["title"] == f"{key} · scribe")
        t0 = float(scribe["completed_at"] or time.time())
        publish(key, f"FIX Lens {key} completed on the trusted main: patch and evidence")
        print(f"{key} done")
    print("all done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
