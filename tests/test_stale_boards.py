"""box/stale_boards.py: boards with no good read for 3 days (#134).

Run directly, no framework:  python tests/test_stale_boards.py
"""

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "box"))

import stale_boards  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


def ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat(timespec="seconds")


conn = sqlite3.connect(":memory:")
conn.execute("CREATE TABLE companies (domain TEXT PRIMARY KEY, ats TEXT, error TEXT, last_checked TEXT)")
conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, company_domain TEXT, closed_at TEXT)")
# The box's index the count relies on, trimmed to its leading column.
conn.execute("CREATE INDEX idx_jobs_open_facets ON jobs(company_domain, closed_at) WHERE closed_at IS NULL")
conn.executemany("INSERT INTO companies VALUES (?, ?, ?, ?)", [
    ("checkpoint.com", "checkpoint", "no complete checkpoint read this run", ago(days=67)),
    ("fresh-fail.com", "greenhouse", "HTTP 503", ago(hours=5)),         # failing, but read today
    ("healthy.com", "ashby", None, ago(days=10)),                        # no error: not this report
    ("new.com", "workday", "no valid board on re-poll", ago(days=3, hours=6)),
    ("empty.com", "lever", "HTTP 404", ago(days=20)),                    # nothing open
])
rows = [("cp%d" % i, "checkpoint.com", None) for i in range(5)] + [("n%d" % i, "new.com", None) for i in range(2)]
rows += [("f1", "fresh-fail.com", None), ("h1", "healthy.com", None), ("e1", "empty.com", "2026-12-01")]
conn.executemany("INSERT INTO jobs VALUES (?, ?, ?)", rows)

boards = stale_boards.stale_boards(conn)
check("lists only failing boards past 3 days that hold open listings, most first",
      [(b["domain"], b["open"]) for b in boards] == [("checkpoint.com", 5), ("new.com", 2)], repr(boards))
check("a board that crossed 3 days since yesterday is new, an old one is not",
      [b["new"] for b in boards] == [False, True], repr(boards))
text = stale_boards.report(boards)
check("the report names the board, its last good read and its error",
      "checkpoint.com" in text and ago(days=67)[:10] in text and "no complete checkpoint read" in text, text)
check("the report counts the new ones", "New since yesterday: 1 boards, 2 open listings." in text, text)
plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + stale_boards.OPEN, ("x",)))
check("the per-board count reads an index, not the jobs table", "USING COVERING INDEX" in plan, plan)

print()
if failures:
    print("%d failed" % len(failures))
    sys.exit(1)
print("all passed")
