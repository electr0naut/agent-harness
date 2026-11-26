"""D13: record a person's approval of one fix-pass edit to base tests (host only, operator only).

  python tools/approve_test_edit.py KEY --head SHA --files F [F ...] --reason "..."
      [--base SHA | --repo NAME]

Run it after a review file approves the exact edit. It appends an `approved_test_edit` entry
(key, base, head, files, reason, time) to ~/.local/state/agent-harness/fix-ledger.json. The
gatekeeper then ignores exactly those files at exactly that head; any other file, or a later
head, still blocks. It is not a fix pass and never counts toward a budget. Without --base, the
base is the trusted `main` of --repo (default fix-lens).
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
    ap.add_argument("--head", required=True)
    ap.add_argument("--files", nargs="+", required=True)
    ap.add_argument("--reason", required=True)
    ap.add_argument("--base")
    ap.add_argument("--repo", default="fix-lens")
    ap.add_argument("--trusted-root", default=str(trusted.TRUSTED_ROOT), help="tests only")
    args = ap.parse_args(argv)
    try:
        root = Path(args.trusted_root)
        base = args.base or trusted.trusted_main(root / f"{args.repo}.git")
        entry = fixloop.record_test_edit_approval(
            args.key, base, args.head, args.files, args.reason, root=root
        )
    except (HarnessError, OSError) as exc:
        print(f"approval refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(entry, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
