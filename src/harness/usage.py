"""Per-profile model usage and cost since a start time, read-only from Hermes's `state.db` files.

Run inside the container (the databases are there): `docker exec hermes python3 -I
/srv/lab/agent-harness/src/harness/usage.py <since-epoch>`. Prints a markdown table; no secrets.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

DATA = Path("/opt/data/profiles")


def usage(data: Path, since: float) -> list[tuple]:
    rows: list[tuple] = []
    for db in sorted(data.glob("*/state.db")):
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            cur = con.execute(
                "SELECT model, billing_provider, count(*), sum(api_call_count), sum(input_tokens),"
                " sum(output_tokens), sum(coalesce(actual_cost_usd, estimated_cost_usd, 0)),"
                " round(sum(ended_at - started_at)) FROM sessions WHERE started_at >= ?"
                " GROUP BY model, billing_provider",
                (since,),
            )
            rows += [(db.parent.name, *r) for r in cur.fetchall()]
        finally:
            con.close()
    return rows


def table(rows: list[tuple]) -> str:
    out = [
        "| Profile | Model | Provider | Sessions | API calls | Input tok | Output tok | Cost USD | Seconds |",  # noqa: E501
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for p, model, prov, n, calls, tin, tout, cost, secs in rows:
        out.append(
            f"| {p} | {model} | {prov} | {n} | {calls or 0} | {tin or 0} | {tout or 0} |"
            f" {cost or 0:.4f} | {int(secs or 0)} |"
        )
    return "\n".join(out)


if __name__ == "__main__":
    print(table(usage(DATA, float(sys.argv[1]))))
