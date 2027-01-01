"""confirmed_open_at, reposts and first_posted_at in the REST job routes,
and the job page's "checked N ago" taken from the board's last good read
(issues #91 and #92).

last_seen does not move when a board answers 304, so a quiet board's open
job read "checked 11 days ago" when it was checked this morning.

Job ids are hex because the page route answers 404 for anything else.

Run directly, no framework:  python tests/test_lifetime_fields.py
"""

import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "api"))

for k, v in {"ALERTS_TABLE": "test-alerts", "DATA_BUCKET": "test-bucket", "DATA_KEY": "jobs.db",
             "AWS_DEFAULT_REGION": "il-central-1", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing"}.items():
    os.environ.setdefault(k, v)

import handler  # noqa: E402
import job_filters  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


def iso(**ago):
    return (datetime.now(timezone.utc) - timedelta(**ago)).isoformat(timespec="seconds")


OLD_SEEN, CHECKED = iso(days=11), iso(hours=3)

conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.execute("""CREATE TABLE jobs (id TEXT PRIMARY KEY, company_domain TEXT, ats TEXT, external_id TEXT, title TEXT,
    location TEXT, department TEXT, seniority TEXT, workplace_type TEXT, url TEXT, posted_at TEXT, confidence TEXT,
    first_seen TEXT, last_seen TEXT, closed_at TEXT, skills TEXT, description TEXT, salary_text TEXT,
    salary_is_estimate INT, reposts INTEGER, first_posted_at TEXT)""")
conn.execute("""CREATE TABLE companies (domain TEXT PRIMARY KEY, ats TEXT, token TEXT, company_name TEXT,
    error TEXT, last_checked TEXT)""")
companies = [
    # A 304-only board: read three hours ago, nothing changed for eleven days.
    ("quiet.com", "ashby", "quiet", "Quiet", None, CHECKED),
    # The last read failed.
    ("broken.com", "comeet", "broken", "Broken", "HTTP 503", CHECKED),
    ("redate.com", "workday", "redate", "Redate", None, CHECKED),
    ("gh.com", "greenhouse", "gh", "GH", None, CHECKED),
    # Every read has failed for 67 days (#134, Check Point).
    ("stale.com", "checkpoint", "stale", "Stale", "no complete checkpoint read this run", iso(days=67)),
    # The company row is on another board than the job (pwc.com: niloosoft row, Workday jobs).
    ("other.com", "niloosoft", "other", "Other", "HTTP 404", CHECKED),
]
conn.executemany("INSERT INTO companies VALUES (?, ?, ?, ?, ?, ?)", companies)
jobs = [
    ("aaaaaaa1", "quiet.com", "ashby", "Engineer", iso(days=40), OLD_SEEN, None, None, None),
    ("aaaaaaa2", "quiet.com", "ashby", "Closed role", iso(days=40), OLD_SEEN, iso(days=2), None, None),
    ("bbbbbbb1", "broken.com", "comeet", "Controller", iso(days=40), OLD_SEEN, None, None, None),
    ("ccccccc1", "redate.com", "workday", "Analyst", iso(days=40), iso(days=1), None, 1, "2026-09-01T00:00:00+00:00"),
    ("ddddddd1", "gh.com", "greenhouse", "Designer", iso(days=40), iso(days=1), None, None, None),
    ("fffffff1", "stale.com", "checkpoint", "Developer", iso(days=70), iso(days=67), None, None, None),
    ("abcabca1", "other.com", "workday", "Auditor", iso(days=40), iso(days=1), None, None, None),
]
conn.executemany(
    "INSERT INTO jobs (id, company_domain, ats, external_id, title, url, confidence, posted_at, first_seen, last_seen,"
    " closed_at, reposts, first_posted_at, description)"
    " VALUES (?, ?, ?, 'x', ?, 'https://example.com/apply', 'verified', datetime('now'), ?, ?, ?, ?, ?, 'Do things.')",
    jobs,
)
conn.commit()
job_filters.register_functions(conn)
handler.get_connection = lambda: conn
handler._description_from_s3 = lambda job_id: None

listed = {j["id"]: j for j in handler.route_jobs({"include_closed": "1"})["jobs"]}
detail = {i: handler.route_job_detail(i) for i in ("aaaaaaa1", "aaaaaaa2", "bbbbbbb1", "ccccccc1", "ddddddd1", "fffffff1")}

for where, rows in (("list", listed), ("detail", detail)):
    q1 = rows.get("aaaaaaa1") or {}
    check(f"{where}: a 304-only board's open job is confirmed at the board's last read, not last_seen",
          q1.get("confirmed_open_at") == CHECKED and q1.get("last_seen") == OLD_SEEN, repr(q1))
    b1 = rows.get("bbbbbbb1") or {}
    check(f"{where}: a failed read keeps the last good read and says it failed (#131)",
          b1.get("confirmed_open_at") == CHECKED and b1.get("board_error") == "HTTP 503", repr(b1))
    check(f"{where}: a healthy board has no board_error", "board_error" in q1 and q1["board_error"] is None, repr(q1))
    w1 = rows.get("ccccccc1") or {}
    check(f"{where}: a re-dated Workday row carries reposts and first_posted_at",
          w1.get("reposts") == 1 and w1.get("first_posted_at") == "2026-09-01T00:00:00+00:00", repr(w1))
    g1 = rows.get("ddddddd1") or {}
    check(f"{where}: a Greenhouse row has no repost data", g1.get("reposts") is None and g1.get("first_posted_at") is None,
          repr(g1))
    s1 = rows.get("fffffff1") or {}
    check(f"{where}: a board with no good read for 67 days is stale, not verified, and still listed",
          s1.get("confidence") == "stale" and s1.get("board_checked_at", "")[:10] == iso(days=67)[:10], repr(s1))
    check(f"{where}: a failed read three hours after a good one is still verified",
          (rows.get("bbbbbbb1") or {}).get("confidence") == "verified", repr(rows.get("bbbbbbb1")))
check("list: another board's read failure is not this job's board_error",
      "board_error" in listed["abcabca1"] and listed["abcabca1"]["board_error"] is None, repr(listed["abcabca1"]))
q2 = listed.get("aaaaaaa2") or detail["aaaaaaa2"]
check("a closed job is never confirmed open", q2.get("confirmed_open_at") is None, repr(q2))
check("a closed job keeps its stored confidence", q2.get("confidence") == "verified", repr(q2))

# The job page, through its own query.
quiet_page = handler.route_job_page("aaaaaaa1")["body"]
check("the quiet board's page says checked 3 hours ago, not 11 days",
      "checked 3 hours ago" in quiet_page and "11 days" not in quiet_page, quiet_page[quiet_page.find("pg-seen"):][:200])
broken_page = handler.route_job_page("bbbbbbb1")["body"]
check("a failed read says so plainly and drops the check time",
      "We couldn't read Broken's job board on our last check." in broken_page
      and "Check that the job is still open on their site before you apply." in broken_page
      and "checked " not in broken_page, broken_page[broken_page.find("pg-notice"):][:300])
check("the failure notice is not shown on a healthy board", "couldn't read" not in quiet_page)
check("another board's read failure is not shown on this job's page",
      "couldn't read" not in handler.route_job_page("abcabca1")["body"])

# Deploy skew: a database without the new columns still answers, with nulls.
old = sqlite3.connect(":memory:")
old.row_factory = sqlite3.Row
old.execute("""CREATE TABLE jobs (id TEXT PRIMARY KEY, company_domain TEXT, ats TEXT, external_id TEXT, title TEXT,
    location TEXT, department TEXT, seniority TEXT, workplace_type TEXT, url TEXT, posted_at TEXT, confidence TEXT,
    first_seen TEXT, last_seen TEXT, closed_at TEXT, skills TEXT, description TEXT, salary_text TEXT, salary_is_estimate INT)""")
old.execute("CREATE TABLE companies (domain TEXT PRIMARY KEY)")
old.execute("INSERT INTO jobs (id, company_domain, ats, title, url, confidence, first_seen, last_seen)"
            " VALUES ('eeeeeee1', 'a.com', 'lever', 'E', 'https://x', 'verified', datetime('now'), datetime('now'))")
job_filters.register_functions(old)
handler.get_connection = lambda: old
j = handler.route_jobs({})["jobs"][0]
check("before the columns exist the fields are null",
      j["confirmed_open_at"] is None and j["reposts"] is None and j["first_posted_at"] is None, repr(j))
check("and the page still renders", handler.route_job_page("eeeeeee1")["statusCode"] == 200)

print()
if failures:
    print("%d failed" % len(failures))
    sys.exit(1)
print("all passed")
