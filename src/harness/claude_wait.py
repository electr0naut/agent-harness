"""D27 part 1: a Claude usage limit makes a review wait and retry; it does not block the queue.

**What counts as a limit,** for a call that failed (one that returned a result never is):

1. a `rate_limit_event` in the CLI's `stream-json` output whose `rate_limit_info.status` is
   `"rejected"`. Its `resetsAt` is seconds since 1970 (seen in real output of this CLI, 2.1.332;
   the documentation gives the type, not the unit). Only that `status` field counts: the same real
   events say `overageStatus: "rejected"` while the call is **allowed**;
2. or `api_error_status` 429 on the result (the documented HTTP status of the error that ended it);
3. or, on a result marked `is_error` or on stderr, a line that *begins* with one of the documented
   or built-in texts: "You've hit your session | weekly | Opus | Sonnet | fast | monthly spend |
   individual spend | individual usage limit" (or just "limit"), "API Error: Request rejected
   (429)", "API Error: Server is temporarily limiting requests". A reset time written only in such
   a text is not read: it names no time zone.

A stop at our own `--max-budget-usd` or turn cap is never a limit. A review's own prose is never
searched: a model may well write about usage limits.

**Anything else that fails is a fault:** one automatic retry after 5 minutes, then the block of old.

The waits are kept on the host, where no worker can write them.

**The board** (tried on the real `hermes kanban`): `schedule` parks a ready or running card and
refuses an already scheduled or a blocked one; `unblock` returns a scheduled card to ready;
`block` refuses a scheduled card. So a refused park can end as a block, and a refused unpark
cannot: that one is said once, and tried again on every pass.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import HarnessError, trusted

FIRST_DELAY_S = 15 * 60
MAX_DELAY_S = 60 * 60
RESET_MARGIN_S = 60
MAX_RESET_AHEAD_S = 8 * 24 * 3600  # a weekly window, and a day: later than that is not believed
FAULT_DELAY_S = 5 * 60
LONG_WAIT_S = 6 * 3600
BOARD_TRIES = 3  # a park or unpark the board refuses: this pass and the next two

OUR_OWN_CAPS = ("error_max_budget_usd", "error_max_turns")
LIMIT_TEXT = re.compile(
    r"^[ \t]*(?:API Error: )?You(?:'|’)ve hit your "
    r"(?:(?:session|weekly|Opus|Sonnet|fast|monthly spend|individual spend|individual usage) )?"
    r"limit\b"
    r"|^[ \t]*API Error: (?:Request rejected \(429\)|Server is temporarily limiting requests)",
    re.M,
)


class ClaudeLimit(HarnessError):
    """The call was refused for a usage or rate limit. `resets_at`: epoch seconds, if named."""

    def __init__(self, why: str, resets_at: float | None = None):
        super().__init__(why)
        self.resets_at = resets_at


class ClaudeFault(HarnessError):
    """The Claude call failed for any other reason."""


def _events(stdout: str) -> list[dict]:
    out = []
    for line in stdout.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def interpret(returncode: int | None, stdout: str, stderr: str) -> dict:
    """The result object of a successful call; else raises `ClaudeLimit` or `ClaudeFault`.
    `returncode` None means the call ran into our time limit."""
    events = _events(stdout)
    results = [e for e in events if e.get("type") == "result"]
    if not results:  # a single plain result object, without a type
        results = [e for e in events if "structured_output" in e or "is_error" in e]
    result = results[-1] if results else None
    if (
        returncode is not None
        and result
        and not result.get("is_error")
        and "structured_output" in result
    ):
        return result
    if returncode is None:
        said = "claude -p timed out"
    elif result is None:
        said = f"claude -p returned no result (exit {returncode}): {stderr.strip()[-200:]}"
    else:
        said = f"claude -p failed: subtype={result.get('subtype')} error={result.get('is_error')}"
    if result and result.get("subtype") in OUR_OWN_CAPS:
        raise ClaudeFault(said)
    rejected = [
        e.get("rate_limit_info") or {}
        for e in events
        if e.get("type") == "rate_limit_event"
        and (e.get("rate_limit_info") or {}).get("status") == "rejected"
    ]
    if rejected:
        resets = rejected[-1].get("resetsAt")
        raise ClaudeLimit(
            f"usage limit ({rejected[-1].get('rateLimitType') or 'window not named'})",
            float(resets) if isinstance(resets, int | float) else None,
        )
    if result and result.get("api_error_status") == 429:
        raise ClaudeLimit("the API answered 429")
    texts = [stderr]
    if result and result.get("is_error"):
        errors = result.get("errors")
        texts += [str(result.get("result") or "")]
        texts += [str(x) for x in errors] if isinstance(errors, list) else []
    for text in texts:
        found = LIMIT_TEXT.search(text)
        if found:
            raise ClaudeLimit(found.group(0).strip())
    raise ClaudeFault(said)


# ---------- what the calls used ----------
# The CLI names, on each call, the window that call counted against and when it resets. It gives no
# share used, so the log keeps the cost of every call: the cost a window had reached when it
# refused is the only measure of its size.


def use_path(root: Path | None = None) -> Path:
    return (root or trusted.TRUSTED_ROOT).parent / "claude-use.jsonl"


def windows(stdout: str) -> list[dict]:
    """The last `rate_limit_info` of each window a call's output names; plain values only."""
    last = {}
    for e in _events(stdout):
        info = e.get("rate_limit_info")
        if e.get("type") == "rate_limit_event" and isinstance(info, dict):
            last[str(info.get("rateLimitType"))] = {
                k: v for k, v in info.items() if isinstance(v, str | int | float | bool)
            }
    return list(last.values())


def note_use(log: Path, at: float, cost: float, stdout: str) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as fh:
        fh.write(json.dumps({"at": at, "cost_usd": cost, "windows": windows(stdout)}) + "\n")


def by_window(log: Path, t0: float, t1: float) -> list[dict]:
    """One row per window (its type and reset time) named in the log, oldest reset first: the
    calls and cost of the whole window, those between t0 and t1, and what its last call said."""
    try:
        lines = log.read_text().splitlines()
    except FileNotFoundError:
        return []
    rows: dict[tuple, dict] = {}
    for n, line in enumerate(lines, 1):
        try:
            call = json.loads(line)
            at, cost, named = float(call["at"]), float(call["cost_usd"]), list(call["windows"])
        except (ValueError, KeyError, TypeError) as exc:
            raise HarnessError(f"{log.name} line {n} cannot be read: {exc}") from exc
        for info in named:
            resets = info.get("resetsAt")
            row = rows.setdefault(
                (str(info.get("rateLimitType")), resets if isinstance(resets, int | float) else 0),
                {"calls": 0, "cost_usd": 0.0, "span_calls": 0, "span_cost_usd": 0.0},
            )
            row["calls"] += 1
            row["cost_usd"] += cost
            if t0 <= at <= t1:
                row["span_calls"] += 1
                row["span_cost_usd"] += cost
            row["last"] = info
    return [
        {"type": kind, "resets_at": resets or None, **row}
        for (kind, resets), row in sorted(rows.items(), key=lambda x: (x[0][1], x[0][0]))
    ]


def window_line(row: dict) -> str:
    """One window in words; nothing of the ticket's span."""
    known = {"rateLimitType", "resetsAt", "status"}
    more = ", ".join(f"{k} {v}" for k, v in sorted(row["last"].items()) if k not in known)
    resets = when(row["resets_at"]) if row["resets_at"] else "at a time not named"
    return (
        f"`{row['type']}`, resets {resets}: {row['calls']} calls, ${row['cost_usd']:.2f} so far; "
        f"last answer `{row['last'].get('status')}`" + (f" ({more})" if more else "")
    )


# ---------- the waits ----------


def path(root: Path | None = None) -> Path:
    return (root or trusted.TRUSTED_ROOT).parent / "claude-waits.json"


def read(root: Path | None = None) -> dict:
    """{card id: wait}. Only a missing file is empty: a corrupt one raises."""
    try:
        data = json.loads(path(root).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise HarnessError(f"the Claude waits file is unreadable or corrupt: {exc}") from exc
    if not isinstance(data, dict):
        raise HarnessError("the Claude waits file is corrupt: not an object")
    return data


def write(waits: dict, root: Path | None = None) -> None:
    p = path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".claude-waits-")
    with os.fdopen(fd, "w") as fh:
        json.dump(waits, fh, indent=1)
    os.replace(tmp, p)


@dataclass(frozen=True)
class Step:
    wait: dict
    started: bool  # a wait of this kind starts now (say so, once)


def after_limit(old: dict | None, key: str, now: float, resets_at: float | None, why: str) -> Step:
    """Never before a named reset. Without one: 15 min, then doubling up to an hour."""
    going = old is not None and old.get("kind") == "limit"
    wait = dict(old) if going else {
        "key": key, "kind": "limit", "since": now, "tries": 0, "alerted_long": False,
        "fault_retried": bool(old and old.get("fault_retried")),
    }  # fmt: skip
    wait["tries"] += 1
    wait["why"] = why
    if resets_at is not None and now < resets_at <= now + MAX_RESET_AHEAD_S:
        wait["next_try"] = resets_at + RESET_MARGIN_S
        wait["named_reset"] = True
    else:
        delay = FIRST_DELAY_S * 2 ** min(wait["tries"] - 1, 10)
        wait["next_try"] = now + min(delay, MAX_DELAY_S)
        wait["named_reset"] = False
    return Step(wait, not going)


def after_fault(old: dict | None, key: str, now: float, why: str) -> Step | None:
    """The one automatic retry, or None when it has been used."""
    if old and old.get("fault_retried"):
        return None
    wait = {
        "key": key, "kind": "fault", "since": now, "tries": 1, "alerted_long": False,
        "fault_retried": True, "next_try": now + FAULT_DELAY_S, "why": why,
    }  # fmt: skip
    return Step(wait, True)


def when(at: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M %z", time.localtime(at))


def describe(wait: dict) -> str:
    stuck = "; due, but the board refuses to unpark it" if wait.get("unpark_alerted") else ""
    if wait.get("kind") == "limit":
        return (
            f"waiting for Claude's usage limit since {when(wait['since'])}, "
            f"next try {when(wait['next_try'])}{stuck}"
        )
    return f"retrying once after a Claude fault, at {when(wait['next_try'])}{stuck}"
