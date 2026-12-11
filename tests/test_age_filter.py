"""min_age_days / max_age_days count from when a listing first appeared.

Employers re-date listings (Workday reposts, Ashby ones coming back), so
posted_at alone made a role we first saw weeks ago answer "posted in the
last day" (issue #106). Age is the earliest of posted_at, first_posted_at
and first_seen.

Run directly, no framework:  python tests/test_age_filter.py
"""

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "loader"))
sys.path.insert(0, str(ROOT / "api"))

import load_to_sqlite as lts  # noqa: E402
from job_filters import _read_caps, build_jobs_where  # noqa: E402

failures: list[str] = []


def check(name: str, got, want) -> None:
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}: {name}")
    if not ok:
        failures.append(f"{name}: got {got!r}, want {want!r}")


def ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")


# id: (posted_at, first_posted_at, first_seen)
ROWS = {
    "fresh": (ago(0.5), None, ago(0.4)),
    "redated": (ago(0.5), None, ago(20)),           # Ashby style: new date, seen 20 days ago
    "workday": (ago(0.5), ago(40), ago(0.5)),       # repost; the old date is kept
    "old": (ago(20), None, ago(20)),
    "undated_new": (None, None, ago(0.5)),
    "undated_old": (None, None, ago(20)),
}


def make_conn(migrated: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript((ROOT / "db" / "schema.sql").read_text(encoding="utf-8"))
    if migrated:
        lts._migrate(conn)
    conn.execute("INSERT INTO companies (domain, ats, first_seen, last_checked) VALUES ('a.com', 'workday', ?, ?)",
                 (ago(90), ago(0)))
    for jid, (posted, first_posted, seen) in ROWS.items():
        conn.execute("INSERT INTO jobs (id, company_domain, ats, title, url, posted_at, first_seen, last_seen,"
                     " confidence) VALUES (?, 'a.com', 'workday', 't', 'u', ?, ?, ?, 'verified')",
                     (jid, posted, seen, seen))
        if migrated and first_posted:
            conn.execute("UPDATE jobs SET first_posted_at = ? WHERE id = ?", (first_posted, jid))
    return conn


def ids(conn, **params) -> list[str]:
    sql, args = build_jobs_where(params, _read_caps(conn))
    return sorted(r[0] for r in conn.execute(f"SELECT id FROM jobs WHERE {sql}", args))


conn = make_conn()
check("max_age_days=1 keeps only listings new by every date", ids(conn, max_age_days="1"), ["fresh"])
check("max_age_days=7 drops the re-dated one and the 40-day Workday date",
      ids(conn, max_age_days="7"), ["fresh"])
check("past 7 days only the employer's date counts, which keeps 30 days fast",
      ids(conn, max_age_days="30"), ["fresh", "old", "redated", "workday"])
check("min_age_days=10 counts from the earliest date, undated rows from first_seen",
      ids(conn, min_age_days="10"), ["old", "redated", "undated_old", "workday"])

# A snapshot from before the loader added first_posted_at: the filter
# must not name the column, and still counts from first_seen.
old = make_conn(migrated=False)
sql, _ = build_jobs_where({"max_age_days": "1", "min_age_days": "1"}, _read_caps(old))
check("an older snapshot never names first_posted_at", "first_posted_at" in sql, False)
check("and still drops the re-dated listing", ids(old, max_age_days="1"), ["fresh", "workday"])

print()
if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
