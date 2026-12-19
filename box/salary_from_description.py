"""One-off: read the employer's pay range out of stored descriptions.

probe.py now reads a range written into a description ("Primary Level
Salary Range: $147,500.00 - $221,000.00") before it estimates one (issue
#113). New listings get it when their description is fetched, but most
open rows never send a description again: Workday's polls carry none
after the first, and a board whose content hash matches is never re-read.
Those rows keep our estimate. This reads each one's description once,
with the same rule (salary_model.pay_in_description), and stores what it
finds the way an ATS salary field is stored: salary_source 'disclosed',
salary_is_estimate 0.

Only open rows with no disclosed figure are touched. The candidates come
from a read-only connection and their text from descriptions/{id}.json in
S3 (the column is dropped on the box), both without the heavy-io lock, so
the slow part never holds up the applier. The lock is taken, waiting for
it, only for the writes, which go in small committed batches so the WAL
stays small. Each write re-checks that the row still has no disclosed
figure. Never VACUUMs.

    python box/salary_from_description.py --dry-run --limit 2000   # sample, write nothing
    python box/salary_from_description.py
"""

import argparse
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "loader", Path(__file__).resolve().parent):
    sys.path.insert(0, str(_p))

from descriptions import get_one  # noqa: E402
from lock import exclusive  # noqa: E402
from salary_model import pay_in_description  # noqa: E402

DB = Path(os.environ.get("DATA_PATH", "/var/lib/otj/jobs.db"))
BATCH = 500
WORKERS = 16


def candidates(db: Path, limit: int | None) -> list[tuple[str, str | None, str | None]]:
    """(id, country, description column) for open rows with a description
    and no disclosed salary. The column is usually NULL on the box."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        return conn.execute(
            "SELECT id, country, description FROM jobs WHERE closed_at IS NULL"
            " AND COALESCE(description_chars, 0) > 0"
            " AND (salary_text IS NULL OR salary_text = '' OR salary_is_estimate = 1)"
            + (" LIMIT ?" if limit else ""), (limit,) if limit else ()).fetchall()
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, help="only the first N candidates, for a trial")
    args = ap.parse_args()
    bucket = os.environ.get("DATA_BUCKET")
    rows = candidates(DB, args.limit)
    print(f"{len(rows)} open rows without a disclosed salary")

    s3 = None
    if bucket:
        import boto3
        s3 = boto3.client("s3")

    def one(row):
        jid, country, text = row
        found = pay_in_description(text or get_one(bucket, jid, s3), country)
        return (found, jid) if found else None

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        todo = [r for r in pool.map(one, rows, chunksize=64) if r]
    print(f"{len(todo)} carry a pay range in their description")
    for found, jid in todo[:20]:
        print(f"  {jid}  {found}")
    if args.dry_run or not todo:
        return 0

    with exclusive("salary-backfill", wait=900) as got:
        if not got:
            return 1
        conn = sqlite3.connect(DB, timeout=60)
        conn.execute("PRAGMA journal_size_limit = 67108864")
        written = 0
        try:
            for i in range(0, len(todo), BATCH):
                # The ₪ filter pair belongs to the old text; derive_salary_ranges
                # would clear it on the next load of this company anyway.
                cur = conn.executemany(
                    "UPDATE jobs SET salary_text = ?, salary_is_estimate = 0, salary_source = 'disclosed',"
                    " salary_min_ils = NULL, salary_max_ils = NULL"
                    " WHERE id = ? AND closed_at IS NULL"
                    " AND (salary_text IS NULL OR salary_text = '' OR salary_is_estimate = 1)",
                    todo[i:i + BATCH])
                conn.commit()
                written += cur.rowcount
        finally:
            conn.close()
        print(f"set a disclosed salary on {written} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
