"""D22: run mutation again for a landed ticket, on the commits that landed.

  python tools/rerun_mutation.py KEY [--repo NAME --base SHA --head SHA]

Host only, operator only. It takes the landed range from the host's approval record (or from --base
and --head for a ticket that has none), checks it against the trusted repository, makes a plain
throwaway copy of the head, and runs the gate's own mutation step on it inside the container, with
the same config and the same changed-line ranges (`gates.changed_line_map`). The result, the
engine's whole output and Stryker's raw report are added to the ticket's host records. Nothing
else is changed: no repository, card, run file or ledger. It refuses while a worker card of that
repository is running.
"""

from __future__ import annotations

import argparse
import json
import sys

from harness import HarnessError, isolated, trusted
from harness.rerun import CONTAINER_KIT, RAW_REPORT, Docker, kanban, keep_raw_report, rerun

__all__ = ["RAW_REPORT", "keep_raw_report", "main"]


def main(argv: list[str] | None = None, docker: Docker = isolated.docker_run, board=kanban) -> int:
    ap = argparse.ArgumentParser(prog="rerun_mutation")
    ap.add_argument("key")
    ap.add_argument("--repo")
    ap.add_argument("--base")
    ap.add_argument("--head")
    ap.add_argument("--trusted-root", default=str(trusted.TRUSTED_ROOT), help="tests only")
    ap.add_argument("--kit", default=str(CONTAINER_KIT), help="the container's kit folder")
    ap.add_argument("--container", default="hermes")
    ap.add_argument("--python", help="interpreter in the container (default: the kit's venv)")
    ap.add_argument("--pythonpath", help="tests only")
    args = ap.parse_args(argv)
    try:
        out = rerun(args, docker, board)
    except (HarnessError, OSError, ValueError, KeyError) as exc:
        print(f"rerun_mutation refused: {exc}", file=sys.stderr)
        return 2
    m = out["mutation"]
    shown = ("ran", "killed", "survived", "timeout", "no_tests", "unrun", "incomplete",
             "static_not_measured", "source_text_tests_left_out", "skipped", "error")  # fmt: skip
    print(json.dumps({**out, "mutation": {k: m[k] for k in shown if k in m}}, indent=1))
    return 1 if m.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
