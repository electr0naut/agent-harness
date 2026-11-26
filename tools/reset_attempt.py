"""D11: a recorded reset of one ticket attempt's fix-pass budget (host only, operator only).

  python tools/reset_attempt.py KEY --reason "..." [--base SHA | --repo NAME]

Run it after a review file approves the reset. It appends a `reset` entry (key, base, reason, time)
to ~/.local/state/agent-harness/fix-ledger.json; passes written before it stop counting for that
key and base. Nothing is deleted. Without --base, the base is the trusted `main` of --repo (default
fix-lens), which is what a reload will use.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from harness import HarnessError, fixloop, trusted


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("key")
    ap.add_argument("--reason", required=True)
    ap.add_argument("--base")
    ap.add_argument("--repo", default="fix-lens")
    ap.add_argument("--trusted-root", default=str(trusted.TRUSTED_ROOT), help="tests only")
    args = ap.parse_args(argv)
    try:
        root = Path(args.trusted_root)
        base = args.base or trusted.trusted_main(root / f"{args.repo}.git")
        entry = fixloop.record_reset(args.key, base, args.reason, root=root)
    except (HarnessError, OSError) as exc:
        print(f"reset refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(entry, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
