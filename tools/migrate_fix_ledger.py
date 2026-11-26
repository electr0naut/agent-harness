"""One-off: give the fix ledger's pre-D7 entries a `base` (see fixloop.migrate_legacy_bases).

  python tools/migrate_fix_ledger.py [--dry-run]

Run it from the host kit. For each entry without `base` it computes the merge-base of the entry's
first-attempt head and the trusted main in the host-only trusted repo. Unresolvable entries are left
as they are. The old file is kept as ~/.local/state/agent-harness/fix-ledger.json.bak.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib

from harness import HarnessError, fixloop, hostkit, repos
from harness.reviewer import KIT


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    try:
        cfg = tomllib.loads((hostkit.code_root() / "harness.host.toml").read_text())
        out = fixloop.migrate_legacy_bases(KIT, tuple(repos.registry(cfg)), dry_run=args.dry_run)
    except (HarnessError, OSError) as exc:
        print(f"migration refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
