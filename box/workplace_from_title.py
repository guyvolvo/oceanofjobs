"""One-off: set workplace_type from the title on open rows that have none.

probe.py now reads "(Hybrid, ISR)" or "- Remote" out of a title when the
ATS and the location say nothing (issue #107). New and changed listings
get it on their next poll, but a board whose content hash matches, or that
answers 304, is never re-read, so its stored rows would stay NULL. This
fills those once with the same rules (probe._TITLE_WORKPLACE_RULES).

Only rows that are open and NULL are touched; a value from the ATS or the
location is never replaced. The matches are collected first on a
read-only connection, then written in small committed batches, so the WAL
stays small and no reader snapshot pins it. Takes the heavy-io lock and
leaves if another job holds it. Never VACUUMs.

    python box/workplace_from_title.py --dry-run   # count, write nothing
    python box/workplace_from_title.py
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


def matches(db: Path) -> list[tuple[str, str]]:
    """(workplace_type, id) for every open NULL row whose title has a tag.
    LIKE narrows the scan to titles that hold a needle at all."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        rows = conn.execute(
            "SELECT id, title FROM jobs WHERE closed_at IS NULL AND workplace_type IS NULL"
            " AND (title LIKE '%remote%' OR title LIKE '%hybrid%' OR title LIKE '%site%'"
            " OR title LIKE '%wfh%' OR title LIKE '%from home%')")
        out = []
        for jid, title in rows:
            level = probe._classify_workplace(title, probe._TITLE_WORKPLACE_RULES)
            if level:
                out.append((level, jid))
        return out
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    with exclusive("workplace-backfill") as got:
        if not got:
            return 1
        todo = matches(DB)
        print(f"{len(todo)} open rows to set: {dict(Counter(level for level, _ in todo))}")
        if args.dry_run or not todo:
            return 0
        conn = sqlite3.connect(DB, timeout=60)
        conn.execute("PRAGMA journal_size_limit = 67108864")
        written = 0
        try:
            for i in range(0, len(todo), BATCH):
                cur = conn.executemany(
                    "UPDATE jobs SET workplace_type = ? WHERE id = ? AND workplace_type IS NULL AND closed_at IS NULL",
                    todo[i:i + BATCH])
                conn.commit()
                written += cur.rowcount
        finally:
            conn.close()
        print(f"set workplace_type on {written} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
