"""D20: the runner's state file: what a person (or a fresh session) needs to know right now.

`state.json` is host-only and rewritten whenever something changed. A readable copy is published as
`STATE.md` only on events: a ticket finished, a block, a hold or release, a decision applied, the
kit commit changed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from . import (
    HarnessError,
    acceptance,
    claude_wait,
    decisions,
    hostkit,
    pipeline,
    publish,
    records,
    trusted,
)
from .gates import GIT_SAFE

REPORT_AS = re.compile(r"Report (?:as|in) `([\w.-]+\.md)`")
# profile -> (default model, [fallback models])
Profiles = Callable[[list[str]], dict]


def state_path(root: Path | None = None) -> Path:
    return (root or trusted.TRUSTED_ROOT).parent / "state.json"


def parse_models(listing: str) -> list[str]:
    """`model (provider)` per entry of `hermes config get fallback_providers`."""
    out, provider = [], None
    for line in listing.splitlines():
        m = re.match(r"\s*(?:- )?(provider|model):\s*(\S+)", line)
        if not m:
            continue
        if m.group(1) == "provider":
            provider = m.group(2)
        else:
            out.append(f"{m.group(2)} ({provider})")
    return out


def profile_models(names: list[str]) -> dict:
    """Read from each profile's own files, through Hermes."""

    def get(profile: str, what: str) -> str:
        p = subprocess.run(
            ["docker", "exec", "-u", "hermes", "hermes", "hermes", "-p", profile, "config", "get",
             what],
            capture_output=True, text=True, check=False, timeout=60,
        )  # fmt: skip
        if p.returncode != 0:
            raise HarnessError(f"config get {what} failed for {profile}")
        return p.stdout

    out = {}
    for name in names:
        try:
            out[name] = {
                "default": get(name, "model.default").strip(),
                "fallbacks": parse_models(get(name, "fallback_providers")),
            }
        except (HarnessError, OSError, subprocess.SubprocessError) as exc:
            out[name] = {"error": str(exc)[:120]}
    return out


def unreported_instructions(bare: Path, ref: str, docs: str) -> list[str]:
    """Instruction files that say "Report as `X.md`" where no file of that name exists yet."""

    def git(*args: str) -> str:
        p = subprocess.run(
            ["git", "-C", str(bare), *GIT_SAFE, *args], capture_output=True, check=False
        )
        if p.returncode != 0:
            raise HarnessError(f"git {args[0]} failed on the decisions mirror")
        return p.stdout.decode("utf-8", "replace")

    paths = [p for p in git("ls-tree", "-r", "--name-only", "-z", ref, f"{docs}/").split("\0") if p]
    names = {p.rsplit("/", 1)[-1] for p in paths}
    out = []
    for path in paths:
        if "/reports/" not in path or "review" not in path.rsplit("/", 1)[-1]:
            continue
        wanted = REPORT_AS.findall(git("cat-file", "blob", f"{ref}:{path}"))
        if wanted and not any(w in names for w in wanted):
            out.append(path.rsplit("/", 1)[-1])
    return sorted(out)


def fingerprint(ctx: pipeline.Context, cards: dict) -> str:
    """Changes when the kit, a tracked ticket's cards, a hold or the registry changes."""
    entries = pipeline.read_registry(ctx.root)
    live = [e for e in entries if not e["dropped"]]
    keys = {e["key"] for e in live}
    mine = sorted(
        (c["id"], c["status"])
        for c in cards.values()
        if c.get("title", "").split(" ")[0] in keys or _is_hold(c)
    )
    waits = sorted(
        (w["key"], w["kind"], w["since"], w["next_try"])
        for w in claude_wait.read(ctx.root).values()
    )
    return json.dumps([hostkit.reviewed_sha(), mine, live, waits], sort_keys=True)


def _is_hold(card: dict) -> bool:
    title = card.get("title", "")
    return title.startswith(("hold before ", "HOLD:")) and card.get("status") != "done"


def mutation_error(entry: dict, root: Path | None = None) -> str | None:
    """D22: the error of this ticket's latest mutation run (the gate's, or a later rerun), from the
    host's own records. None when the latest run had no error."""
    runs = [
        (r["at"], r["data"].get("mutation") or {})
        for kind in ("gates", "mutation-rerun")
        for r in records.load(entry["key"], kind, entry["loaded_at"], root)
    ]
    if not runs:
        return None
    error = max(runs, key=lambda x: x[0])[1].get("error")
    return " ".join(str(error).split())[:200] if error else None


def build(ctx: pipeline.Context, cards: dict, profiles: dict, instructions) -> dict:
    tickets, blocks, holds, last = [], [], [], None
    for e in pipeline.read_registry(ctx.root):
        if e["dropped"]:
            continue
        stage = {
            c["title"]: c["status"]
            for c in cards.values()
            if c.get("title", "").startswith(f"{e['key']} · ")
        }
        tickets.append(
            {"key": e["key"], "repo": e["repo"], "finished": bool(e["finished"]), "cards": stage}
        )
        waiting = [w for w in claude_wait.read(ctx.root).values() if w["key"] == e["key"]]
        if waiting and not e["finished"]:
            tickets[-1]["claude_wait"] = claude_wait.describe(waiting[0])
        failed = mutation_error(e, ctx.root)
        if failed:
            tickets[-1]["mutation_error"] = failed
        for c in cards.values():
            if c.get("title", "").startswith(f"{e['key']} · ") and c["status"] == "blocked":
                shown = json.loads(ctx.kanban(["show", c["id"], "--json"]))
                ev = [x for x in shown.get("events", []) if x.get("kind") == "blocked"]
                payload = (ev[-1].get("payload") if ev else None) or {}
                blocks.append(
                    {
                        "card": c["title"],
                        "id": c["id"],
                        "reason": str(payload.get("reason", ""))[:400],
                        "head": records.last_head(e["key"], e["loaded_at"], ctx.root),
                    }  # fmt: skip
                )
        gate = cards.get(e["gate"])
        if e["held"] and gate and gate["status"] != "done":
            why = acceptance.hold_reason(e["result"] or {})
            holds.append(f"{gate['title']} ({why} after {e['key']})")
        if e["result"]:
            r = e["result"]
            last = {
                "ticket": e["key"], "enabled": r.get("enabled"), "passed": r.get("passed"),
                "total": r.get("total"), "regressions": r.get("regressions"),
                "trusted_main": r.get("trusted_main"),
            }  # fmt: skip
    holds += sorted(c["title"] for c in cards.values() if _is_hold(c))
    return {
        "kit": hostkit.reviewed_sha(),
        "tickets": tickets,
        "blocks": blocks,
        "holds": holds,
        "last_hidden_suite": last,
        "claude_windows": _open_windows(ctx.root),
        "profiles": profiles,
        "instructions_without_report": instructions,
    }


def _open_windows(root: Path | None) -> list[str]:
    """Claude's usage windows that have not reset yet, as of this writing of the page."""
    now = time.time()
    try:
        rows = claude_wait.by_window(claude_wait.use_path(root), now, now)
    except (HarnessError, OSError) as exc:
        return [f"not available: {exc}"]
    return [claude_wait.window_line(r) for r in rows if r["resets_at"] and r["resets_at"] > now]


def markdown(state: dict, events: list[str], now: str) -> str:
    out = [
        "# Harness state",
        "",
        f"Written by the runner at {now}. Host-only copy: `state.json`.",
        f"Kit: `{state['kit']}`",
        "",
        "## What changed",
        *([f"- {e}" for e in events] or ["- (no event)"]),
        "",
        "## Tickets",
    ]
    for t in state["tickets"]:
        cards = ", ".join(f"{k.split('· ', 1)[-1]}: {v}" for k, v in sorted(t["cards"].items()))
        out.append(f"- **{t['key']}** ({'finished' if t['finished'] else 'open'}): {cards}")
        if t.get("claude_wait"):
            out.append(f"  - **{t['claude_wait']}**")
        if t.get("mutation_error"):
            text = t["mutation_error"].replace("`", "'")
            out.append(f"  - **mutation run errored** (report-only, no result): {text}")
    out += ["" if state["tickets"] else "- none loaded", "## Blocks"]
    out += [
        f"- {b['card']} (`{b['id']}`), head `{b['head']}`: {' '.join(b['reason'].split())}"
        for b in state["blocks"]
    ] or ["- none"]
    out += ["", "## Holds", *([f"- {h}" for h in state["holds"]] or ["- none"])]
    out += ["", "## Last hidden-suite result", f"{state['last_hidden_suite'] or 'none yet'}"]
    open_windows = state.get("claude_windows") or ["none open (as far as the review calls say)"]
    out += ["", "## Claude's usage windows", *[f"- {w}" for w in open_windows]]
    out += ["", "## Profiles", "| profile | default | fallbacks |", "|---|---|---|"]
    out += [
        f"| {n} | {p.get('default', p.get('error'))} | {', '.join(p.get('fallbacks', []))} |"
        for n, p in state["profiles"].items()
    ]
    missing = state["instructions_without_report"]
    out += ["", "## Instructions without a report"]
    if missing is None:
        out.append("- unknown (the decisions mirror is not there)")
    else:
        out += [f"- {m}" for m in missing] or ["- none"]
    return "\n".join(out).replace("@", "(at)") + "\n"


def update(
    ctx: pipeline.Context,
    cards: dict,
    events: list[str],
    profiles: Profiles = profile_models,
) -> bool:
    """Rewrite `state.json` if something changed; queue `STATE.md` if there was an event (or the
    kit commit changed). Returns whether the state was written."""
    path = state_path(ctx.root)
    try:
        old = json.loads(path.read_text())
    except (OSError, ValueError):
        old = {}
    mark = fingerprint(ctx, cards)
    events = list(events)
    if old.get("kit") != hostkit.reviewed_sha():
        events.append(f"kit commit is now {hostkit.reviewed_sha()}")
    if old.get("fingerprint") == mark and not events:
        return False
    cfg = ctx.cfg.get("state", {})
    instructions = None
    ds = decisions.settings(ctx.cfg)
    bare = (ctx.root or trusted.TRUSTED_ROOT).parent / "decisions.git"
    if ds is not None and bare.exists():
        try:
            instructions = unreported_instructions(
                bare, decisions.REF, str(cfg.get("docs", "docs/agent-harness"))
            )
        except HarnessError as exc:
            ctx.log(f"state: {exc}")
    state = build(ctx, cards, profiles(list(cfg.get("profiles", []))), instructions)
    if "holds" in old and sorted(old["holds"]) != sorted(state["holds"]):  # placed or released
        events.append(f"holds now: {', '.join(state['holds']) or 'none'}")
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    with os.fdopen(fd, "w") as fh:
        json.dump(state | {"at": now, "fingerprint": mark}, fh, indent=1)
    os.replace(tmp, path)
    if events and cfg.get("publish_repo"):
        tg = publish.target(ctx.cfg, str(cfg["publish_repo"]))
        if tg is not None:
            publish.enqueue(
                tg, "state", {str(cfg["path"]): markdown(state, events, now)},
                "harness state", None, root=ctx.root, replace=True,
            )  # fmt: skip
    return True
