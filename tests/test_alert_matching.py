"""Which listings an alert catches.

Reported 2026-12-08: alerts missed most of Israel. 80% of open Israeli
listings never say their workplace, 65% never say their level, a fifth
name no city, and the rest name a region ("גוש דן") or a city in the
other language. An alert now lets an unknown value through and matches a
place by all its names; the board's own filters are unchanged. It also
looks two days behind its watermark, for listings that came to match
after they were first seen, without sending any job twice.

Run directly, no framework:  python tests/test_alert_matching.py
"""

import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "loader"))
sys.path.insert(0, str(ROOT / "api"))

os.environ.setdefault("ALERTS_TABLE", "test-alerts")
os.environ.setdefault("DATA_BUCKET", "test-bucket")
os.environ.setdefault("DATA_KEY", "jobs.db")
os.environ.setdefault("AWS_DEFAULT_REGION", "il-central-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

import alerts  # noqa: E402
import job_filters  # noqa: E402
import load_to_sqlite as lts  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


NOW = datetime.now(timezone.utc).replace(microsecond=0)
WATERMARK = (NOW - timedelta(hours=1)).isoformat()


def ago(**kw):
    return (NOW - timedelta(**kw)).isoformat()


conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript((ROOT / "db" / "schema.sql").read_text(encoding="utf-8"))
lts._migrate(conn)
job_filters.register_functions(conn)
conn.execute("INSERT INTO companies (domain, ats, token, confidence, job_count, first_seen, last_checked)"
             " VALUES ('x.com', 'greenhouse', 'x', 'verified', 10, ?, ?)", (ago(days=60), ago(days=60)))

# id, country, city, workplace, seniority, first_seen
JOBS = [
    ("tlv", "IL", "Tel Aviv", "hybrid", "senior", ago(minutes=10)),
    ("nowork", "IL", "Tel Aviv", None, None, ago(minutes=10)),
    ("ramatgan", "IL", "Ramat Gan", None, None, ago(minutes=10)),
    ("gushdan", "IL", "גוש דן", None, None, ago(minutes=10)),
    ("ta_he", "IL", 'ת"א', None, None, ago(minutes=10)),
    ("nocity", "IL", "", None, None, ago(minutes=10)),
    ("haifa", "IL", "Haifa", None, None, ago(minutes=10)),
    ("nocity_us", "US", "", None, None, ago(minutes=10)),
    ("late", "IL", "Tel Aviv", None, None, ago(days=1)),
    ("before", "IL", "Tel Aviv", None, None, ago(days=3)),
]
for jid, country, city, work, level, seen in JOBS:
    conn.execute(
        "INSERT INTO jobs (id, company_domain, ats, title, location, url, confidence, first_seen, last_seen,"
        " posted_at, country, city, workplace_type, seniority)"
        " VALUES (?, 'x.com', 'greenhouse', 'DevOps Engineer', ?, 'https://x.com', 'verified', ?, ?, ?, ?, ?, ?, ?)",
        (jid, city, seen, seen, seen, country, city, work, level))
conn.commit()


def ids(filter_, **alert):
    a = {"alert_id": "1", "filter": filter_, "last_notified_at": WATERMARK, "created_at": ago(days=30),
         "sent_ids": {}, **alert}
    return {m["id"] for m in alerts._find_new_matches(conn, a)}


got = ids({"country": "IL", "workplace": "remote,hybrid,onsite"})
check("all three workplaces ticked lets a listing with no workplace through", "nowork" in got, repr(got))
got = ids({"country": "IL", "workplace": "remote"})
check("one workplace still keeps a listing with a different one out", "tlv" not in got and "nowork" in got, repr(got))
got = ids({"country": "IL", "seniority": "junior"})
check("a listing with no level reaches a junior alert", "nowork" in got and "tlv" not in got, repr(got))

got = ids({"country": "IL", "city": "גוש דן"})
check("Gush Dan, written in Hebrew, reaches its cities in either language",
      {"tlv", "ramatgan", "gushdan", "ta_he"} <= got and "haifa" not in got, repr(got))
got = ids({"country": "IL", "city": "Tel Aviv"})
check("Tel Aviv reaches its Hebrew name and the regions around it",
      {"tlv", "ta_he", "gushdan"} <= got and "ramatgan" not in got and "haifa" not in got, repr(got))
check("a listing in the country with no city reaches a city alert", "nocity" in got, repr(got))
check("but not from another country", "nocity_us" not in got, repr(got))
got = ids({"city": "IL:Tel Aviv"})
check("the same with the country written into the city", "nocity" in got and "nocity_us" not in got, repr(got))

def board(params):
    where, args = job_filters.build_jobs_where(params, False, True)
    return {r[0] for r in conn.execute(f"SELECT id FROM jobs WHERE {where}", args)}


got = board({"country": "IL", "city": "גוש דן"})
check("the board's city filter is unchanged", got == {"gushdan"}, repr(got))
got = board({"country": "IL", "workplace": "remote,hybrid,onsite"})
check("the board's workplace filter is unchanged", got == {"tlv"}, repr(got))

got = ids({"country": "IL"})
check("a listing first seen before the watermark, inside the look-back, is caught", "late" in got, repr(got))
check("one older than the look-back is not", "before" not in got, repr(got))
check("nor any for an alert saved before the look-back, whose sent jobs are unknown",
      "late" not in {m["id"] for m in alerts._find_new_matches(conn, {"filter": {"country": "IL"},
                                                                        "last_notified_at": WATERMARK})})
check("nor one already sent", "late" not in ids({"country": "IL"}, sent_ids={"late": ago(days=1)}))
check("nor one from before the alert existed", "late" not in ids({"country": "IL"}, created_at=ago(hours=2)))
check("nor one from before the filter was edited", "late" not in ids({"country": "IL"}, covered_from=ago(hours=2)))

sent, covered = alerts._remember({"sent_ids": {"old": ago(days=3), "keep": ago(days=1)}}, [{"id": "n"}],
                                 [{"id": "n", "first_seen": ago(minutes=5)}], NOW)
check("sent ids keep this pass's and drop those past the look-back", set(sent) == {"keep", "n"}, repr(sent))
sent, covered = alerts._remember({"last_notified_at": WATERMARK}, [], [], NOW)
check("an alert saved before the look-back starts it at its old watermark", covered == WATERMARK, covered)
full = [{"id": str(i), "first_seen": ago(minutes=i)} for i in range(alerts.MAX_MATCHES)]
sent, covered = alerts._remember({"sent_ids": {"keep": ago(days=1)}}, full, full, NOW)
check("a full pass covers everything up to now and keeps no ids", sent == {} and covered == NOW.isoformat(),
      repr((sent, covered)))
many = [{"id": str(i), "first_seen": ago(seconds=i)} for i in range(alerts.SENT_KEEP + 5)]
sent, covered = alerts._remember({}, [], many, NOW)
check("past SENT_KEEP the oldest go and covered_from moves up to the oldest kept",
      len(sent) == alerts.SENT_KEEP and covered == min(sent.values()), repr((len(sent), covered)))

print()
if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
