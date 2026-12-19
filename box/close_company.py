"""One-off: close a removed company's open rows on the box and release it.

Taking a domain out of domains.txt only reaches the full sweep's working
copy (loader prune_stale_companies on jobs-full-discover.db), which closes
its jobs there and drops it from known.json. Nothing tells the box: the
fast poll just stops reading the board, so its rows stay open in the
served jobs.db forever. This does the same close-and-release here.
First use: eworgmbh.com, a founder fellowship listed as ~500 jobs
(issues #114-#116).

Run it after known.json has lost the domain (the next full sweep after
the removal merges), or the fast poll reads the board again and reopens
the rows.

closed_at is set the way the normal close path sets it, so counts, facets
and sitemaps follow on the next publish. The company row goes to
ats/token NULL with the same reason prune_stale_companies writes, so
/api/companies and the CompaniesNotPolled check stop counting it. Ids are
collected on a read-only connection, then written in small committed
batches. Waits for the heavy-io lock. Never VACUUMs.

    python box/close_company.py eworgmbh.com --dry-run   # count, write nothing
    python box/close_company.py eworgmbh.com
"""

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lock import exclusive  # noqa: E402

DB = Path(os.environ.get("DATA_PATH", "/var/lib/otj/jobs.db"))
BATCH = 500


def open_ids(db: Path, domain: str) -> list[str]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        return [jid for (jid,) in conn.execute(
            "SELECT id FROM jobs WHERE company_domain = ? AND closed_at IS NULL", (domain,))]
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("domain")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    domain = args.domain.strip().lower()
    with exclusive("close-company", wait=900) as got:
        if not got:
            return 1
        todo = open_ids(DB, domain)
        print(f"{domain}: {len(todo)} open rows to close")
        if args.dry_run:
            return 0
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn = sqlite3.connect(DB, timeout=60)
        conn.execute("PRAGMA journal_size_limit = 67108864")
        closed = 0
        try:
            for i in range(0, len(todo), BATCH):
                cur = conn.executemany("UPDATE jobs SET closed_at = ? WHERE id = ? AND closed_at IS NULL",
                                       [(ts, jid) for jid in todo[i:i + BATCH]])
                conn.commit()
                closed += cur.rowcount
            released = conn.execute(
                "UPDATE companies SET ats = NULL, token = NULL, confidence = NULL, job_count = 0,"
                " error = ?, last_checked = ? WHERE domain = ? AND ats IS NOT NULL",
                (f"no longer in domains.txt/companies.yml as of {ts}", ts, domain)).rowcount
            conn.commit()
        finally:
            conn.close()
        print(f"closed {closed} rows, released {released} company row")
    return 0


if __name__ == "__main__":
    sys.exit(main())
