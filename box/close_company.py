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

--frozen closes the rows a board swap left behind instead (#117). When
known.json moved a domain to a different board, the old board stopped
being read, and closing only reads (domain, ats) of the board being
polled, so its rows stayed open. These are the open rows whose ats is
not the one the company row holds now. Rows on the slow boards (Workday,
Oracle, big tech) and best-effort rows are left alone: those are read
by their own jobs beside the company's main board (Accenture: Workday
and Pinpoint), and so is every row of a domain whose company row is on
a slow board. The company row is not touched.

    python box/close_company.py --frozen --dry-run
    python box/close_company.py --frozen
"""

import argparse
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (Path(__file__).resolve().parent, ROOT):
    sys.path.insert(0, str(_p))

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


def frozen_ids(db: Path) -> list[str]:
    from probe import SLOW_BOARD_ATS

    skip = sorted({*SLOW_BOARD_ATS, "best_effort"})
    marks = ", ".join("?" * len(skip))
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        rows = conn.execute(
            "SELECT j.company_domain, j.ats, c.ats, j.id FROM jobs j JOIN companies c ON c.domain = j.company_domain"
            " WHERE j.closed_at IS NULL AND c.ats IS NOT NULL AND c.ats <> j.ats"
            f" AND j.ats NOT IN ({marks}) AND c.ats NOT IN ({marks})", skip + skip).fetchall()
    finally:
        conn.close()
    by_board = Counter((d, old, now) for d, old, now, _ in rows)
    for (d, old, now), n in by_board.most_common(30):
        print(f"  {d}: {n} open on {old}, company row on {now}")
    if len(by_board) > 30:
        print(f"  ... {len(by_board) - 30} more boards")
    return [jid for *_, jid in rows]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("domain", nargs="?")
    ap.add_argument("--frozen", action="store_true", help="close rows left on a board the domain no longer uses")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if bool(args.domain) == args.frozen:
        ap.error("give either a domain or --frozen")
    domain = (args.domain or "").strip().lower()
    with exclusive("close-company", wait=900) as got:
        if not got:
            return 1
        if args.frozen:
            todo = frozen_ids(DB)
            print(f"{len(todo)} open rows on a board their domain no longer uses")
        else:
            todo = open_ids(DB, domain)
            print(f"{domain}: {len(todo)} open rows to close")
        if args.dry_run:
            return 0
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn = sqlite3.connect(DB, timeout=60)
        conn.execute("PRAGMA journal_size_limit = 67108864")
        closed = 0
        try:
            update = "UPDATE jobs SET closed_at = ? WHERE id = ? AND closed_at IS NULL"
            if args.frozen:
                # Skips a row whose board became the company's board again since the select.
                update += " AND ats IS NOT (SELECT ats FROM companies WHERE domain = jobs.company_domain)"
            for i in range(0, len(todo), BATCH):
                cur = conn.executemany(update, [(ts, jid) for jid in todo[i:i + BATCH]])
                conn.commit()
                closed += cur.rowcount
            if args.frozen:
                print(f"closed {closed} rows")
                return 0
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
