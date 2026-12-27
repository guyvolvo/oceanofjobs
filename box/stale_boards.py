"""Boards whose reads keep failing, once a day (#134).

A failed read keeps a board's listings open. That is right for one bad
read and wrong for two months: Check Point's site moved on 2026-10-21 and
its 312 listings stayed open and verified until 2026-12-27, and nothing
said so.

This lists boards with an error whose last good read (companies.last_checked,
which failed reads leave alone) is more than STALE_DAYS old, with their open
listings, most first. The top 20 go to stdout, so to the journal:

    journalctl -u otj-stale-boards -n 40

Boards that crossed STALE_DAYS since the run a day before (last good read
3 to 4 days ago) are new. The open listings on the biggest new one go to
CloudWatch as LargestNewStaleBoard, and infra/alarms.tf emails when that
is over 100.

Read-only. One pass over companies (about 24k rows) and one count per
stale board on idx_jobs_open_facets (company_domain), never a scan of jobs.

    python box/stale_boards.py              # print the report
    python box/stale_boards.py --publish    # and send the metric
"""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

DB = Path(os.environ.get("DATA_PATH", "/var/lib/otj/jobs.db"))
STALE_DAYS = 3
TOP = 20

# julianday, not a text compare: last_checked is ISO with a T, datetime()
# writes a space, and the two sort wrong on the boundary day.
BOARDS = ("SELECT domain, ats, error, last_checked, age <= ? AS new FROM"
          " (SELECT *, julianday('now') - julianday(last_checked) AS age FROM companies"
          "  WHERE COALESCE(error, '') <> '') WHERE age > ?")
OPEN = "SELECT count(*) FROM jobs WHERE company_domain = ? AND closed_at IS NULL"


def stale_boards(conn: sqlite3.Connection) -> list[dict]:
    """Stale boards with open listings, most open listings first."""
    out = []
    for domain, ats, error, checked, new in conn.execute(BOARDS, (STALE_DAYS + 1, STALE_DAYS)).fetchall():
        n = conn.execute(OPEN, (domain,)).fetchone()[0]
        if n:
            out.append({"domain": domain, "ats": ats, "error": error, "last_checked": checked,
                        "new": bool(new), "open": n})
    return sorted(out, key=lambda b: -b["open"])


def report(boards: list[dict]) -> str:
    lines = [f"{len(boards)} boards with no good read for {STALE_DAYS}+ days hold "
             f"{sum(b['open'] for b in boards)} open listings. Top {TOP}:"]
    for b in boards[:TOP]:
        lines.append(f"{b['open']:6d}  {b['domain']}  {b['ats'] or '-'}  last good read {(b['last_checked'] or '')[:10]}"
                     f"{'  NEW' if b['new'] else ''}  {(b['error'] or '')[:90]}")
    new = [b for b in boards if b["new"]]
    lines.append(f"New since yesterday: {len(new)} boards, {sum(b['open'] for b in new)} open listings.")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--publish", action="store_true", help="send LargestNewStaleBoard to CloudWatch")
    args = ap.parse_args()
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    try:
        boards = stale_boards(conn)
    finally:
        conn.close()
    print(report(boards))
    if args.publish:
        import boto3

        largest = max((b["open"] for b in boards if b["new"]), default=0)
        boto3.client("cloudwatch").put_metric_data(Namespace="OceanOfJobs", MetricData=[
            {"MetricName": "LargestNewStaleBoard", "Value": largest, "Unit": "Count"}])


if __name__ == "__main__":
    sys.exit(main())
