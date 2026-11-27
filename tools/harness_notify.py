#!/usr/bin/env python3
"""Kanban alert pings (no agent). One line per newly blocked card and per finished ticket (scribe
done), and, since D11, two stall alerts:

- one ping when no card has changed state for 45 minutes while any card is `ready` or `running`;
- one ping when the host runner has failed 5 passes in a row (read from `work/runner-status.json`,
  which `harness.reviewer` writes after every pass; the container cannot see systemd).

Prints nothing when there is nothing new (the cron job then stays silent). The first run only seeds
the state file. Install: copy to /opt/data/scripts/harness_notify.py in the container (the D11
report has the line); the previous version is kept as harness_notify.py.bak-d11.
"""

import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "harness_notify_state.json")
RUNNER_STATUS = os.environ.get(
    "HARNESS_RUNNER_STATUS", "/srv/lab/agent-harness/work/runner-status.json"
)
STALL_S = 45 * 60
FAILS = 5


def cards():
    out = subprocess.run(
        ["hermes", "kanban", "list", "--json"], capture_output=True, text=True, timeout=60
    )
    if out.returncode != 0:
        print(f"harness_notify: kanban list failed (exit {out.returncode})")
        sys.exit(0)
    return json.loads(out.stdout)


def load_state(path=STATE):
    """The state file; the pre-D11 format was a bare list of seen event keys."""
    if not os.path.exists(path):
        return None
    with open(path) as fh:
        raw = json.load(fh)
    if isinstance(raw, list):
        return {"seen": raw}
    return raw


def signature(board):
    return json.dumps(sorted((c["id"], c["status"]) for c in board))


def stall_message(board, state, now):
    """Update state["sig"/"sig_at"/"stall_pinged"]; the ping text once per stall, else None."""
    sig = signature(board)
    if state.get("sig") != sig:
        state.update(sig=sig, sig_at=now, stall_pinged=False)
        return None
    active = [c for c in board if c["status"] in ("ready", "running")]
    idle = now - state.get("sig_at", now)
    if active and idle >= STALL_S and not state.get("stall_pinged"):
        state["stall_pinged"] = True
        names = ", ".join(c.get("title", c["id"]) for c in active[:3])
        return f"idle: no card has changed state for {int(idle // 60)} min; waiting: {names}"
    return None


def runner_message(status, state):
    """One ping when the runner has failed FAILS passes in a row; re-armed by a good pass."""
    if not status or status.get("consecutive_failures", 0) < FAILS:
        if status and status.get("consecutive_failures", 0) == 0:
            state.pop("runner_pinged_since", None)
        return None
    since = status.get("failing_since")
    if state.get("runner_pinged_since") == since:
        return None
    state["runner_pinged_since"] = since
    n, why = status["consecutive_failures"], str(status.get("message", ""))[:160]
    return f"alert: host reviewer runner failed {n} passes in a row since {since}: {why}"


def read_runner_status(path=RUNNER_STATUS):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def main(now=None):
    state = load_state()
    first = state is None
    state = state or {}
    seen = set(state.get("seen", []))
    now = time.time() if now is None else now
    board = cards()
    events = {}
    for c in board:
        title = c.get("title", "")
        if c["status"] == "blocked":
            who = c.get("assignee") or "no assignee"
            events["blocked:" + c["id"]] = f"stuck: {title} blocked ({who})"
        elif c["status"] == "done" and c.get("assignee") == "scribe":
            events["done:" + c["id"]] = "done: " + title.replace(" · scribe", "") + " finished"
    if first:
        seen, new = set(events), []
    else:
        new = [m for k, m in events.items() if k not in seen]
        seen |= set(events)
    for msg in (stall_message(board, state, now), runner_message(read_runner_status(), state)):
        if msg and not first:
            new.append(msg)
    state["seen"] = sorted(seen)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE)
    if new:
        print("\n".join(sorted(new)))


if __name__ == "__main__":
    main()
