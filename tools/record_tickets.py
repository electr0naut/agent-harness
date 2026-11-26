"""Record the full text of already-loaded tickets in host-only state (D10).

Run on the host: PYTHONPATH=src python3 tools/record_tickets.py <ticket files from the reviewed
product-design repo>. The loader does this for every new load; this covers older loads.
"""

import sys
from pathlib import Path

from harness import specs
from harness.loader import parse_ticket

tickets = [parse_ticket(Path(a)) for a in sys.argv[1:]]
if not tickets:
    raise SystemExit("usage: record_tickets.py <ticket files>")
specs.record_tickets(tickets)
print("recorded:", ", ".join(t.key for t in tickets), "in", specs.tickets_dir())
