"""One-off: re-level stored open rows with the #143 seniority rules.

probe.py now reads student positions as intern, lets a higher title
level beat an ATS intern or junior, and gives interns no table estimate.
Changed listings get this on their next poll, but a board whose content
hash matches, or that answers 304, is never re-read. This applies the
same rules (probe._resolve_seniority) to those rows once, and clears
the Israeli table estimate on every row it re-levels or that is intern.
The next poll of a re-levelled row refills the estimate from its new level.

A full read of the open rows, so run it off-peak. The matches are
collected first on a read-only connection, then written in small
committed batches, so the WAL stays small and no reader snapshot pins
it. Takes the heavy-io lock and leaves if another job holds it. Never
VACUUMs.

    python box/seniority_from_title.py --dry-run   # count, write nothing
    python box/seniority_from_title.py
"""

import argparse
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import probe  # noqa: E402
from lock import exclusive  # noqa: E402

DB = Path(os.environ.get("DATA_PATH", "/var/lib/otj/jobs.db"))
BATCH = 500


def matches(db: Path) -> list[tuple[str | None, str | None, int, str]]:
    """(old level, new level, clear the table estimate, id) for every open
    row the rules change."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        rows = conn.execute(
            "SELECT id, title, seniority, salary_source = 'table' AND salary_is_estimate = 1 FROM jobs"
            " WHERE closed_at IS NULL AND (seniority IN ('intern', 'junior')"
            " OR (seniority IS NULL AND (title LIKE '%student%' OR title LIKE '%סטודנט%')))")
        out = []
        for jid, title, old, table in rows:
            new = probe._resolve_seniority(old, title)
            clear = int(bool(table) and (new != old or new == "intern"))
            if new != old or clear:
                out.append((old, new, clear, jid))
        return out
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    with exclusive("seniority-backfill") as got:
        if not got:
            return 1
        todo = matches(DB)
        moves = Counter(f"{old}->{new}" for old, new, _, _ in todo if old != new)
        print(f"{len(todo)} open rows to change, {sum(t[2] for t in todo)} table estimates to clear: {dict(moves)}")
        if args.dry_run or not todo:
            return 0
        conn = sqlite3.connect(DB, timeout=60)
        conn.execute("PRAGMA journal_size_limit = 67108864")
        written = 0
        try:
            for i in range(0, len(todo), BATCH):
                # The old level in the WHERE skips a row a poll re-levelled meanwhile.
                cur = conn.executemany(
                    "UPDATE jobs SET seniority = :new,"
                    " salary_text = CASE WHEN :clear THEN NULL ELSE salary_text END,"
                    " salary_is_estimate = CASE WHEN :clear THEN 0 ELSE salary_is_estimate END,"
                    " salary_source = CASE WHEN :clear THEN NULL ELSE salary_source END,"
                    " salary_min_ils = CASE WHEN :clear THEN NULL ELSE salary_min_ils END,"
                    " salary_max_ils = CASE WHEN :clear THEN NULL ELSE salary_max_ils END"
                    " WHERE id = :id AND seniority IS :old AND closed_at IS NULL",
                    [{"old": o, "new": n, "clear": c, "id": j} for o, n, c, j in todo[i:i + BATCH]])
                conn.commit()
                written += cur.rowcount
        finally:
            conn.close()
        print(f"changed {written} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
