"""A sweep's unchanged and failed reads reach the database (issue #116).

put_fragment used to drop both, so companies.last_checked only moved when
a board changed and confirmed_open_at sat at first_seen on quiet boards.
This pushes one unchanged and one failed probe result through the real
fragment writer and the real loader, then reads confirmed_open_at the way
the API does.

Run directly, no framework:  python tests/test_confirmed_open_sweep.py
"""

import gzip
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "loader"))
sys.path.insert(0, str(ROOT / "api"))

for k, v in {"ALERTS_TABLE": "test-alerts", "DATA_BUCKET": "test-bucket", "DATA_KEY": "jobs.db",
             "AWS_DEFAULT_REGION": "il-central-1", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing"}.items():
    os.environ.setdefault(k, v)

import deltas  # noqa: E402
import handler  # noqa: E402
from load_to_sqlite import load_resolved, open_db  # noqa: E402

TS_OLD = "2026-09-01T00:00:00+00:00"
failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + repr(detail)))
    if not ok:
        failures.append(name)


class FakeS3:
    def __init__(self):
        self.bodies = []

    def put_object(self, Bucket=None, Key=None, Body=None, ContentType=None):
        self.bodies.append(Body)


tmp = Path(tempfile.mkdtemp())
conn = open_db(tmp / "jobs.db")
with conn:
    for domain, ats in (("quiet.com", "greenhouse"), ("down.com", "lever")):
        conn.execute("INSERT INTO companies (domain, ats, token, confidence, job_count, tried, first_seen, last_checked)"
                     " VALUES (?, ?, ?, 'verified', 1, 1, ?, ?)", (domain, ats, domain[:-4], TS_OLD, TS_OLD))
        conn.execute("INSERT INTO jobs (id, company_domain, ats, external_id, title, confidence, first_seen, last_seen)"
                     " VALUES (?, ?, ?, '1', 'Engineer', 'verified', ?, ?)", (domain[:-4] + "-1", domain, ats, TS_OLD, TS_OLD))
jobs_before = [tuple(r) for r in conn.execute("SELECT * FROM jobs ORDER BY id")]

# Shaped like probe.py's --out lines (asdict(Resolution)).
probe_lines = [
    {"domain": "quiet.com", "ats": "greenhouse", "token": "quiet", "job_count": 0, "tried": 1, "error": None,
     "retryable": False, "deferred": False, "unchanged": True, "etag": "W/\"abc\"", "last_modified": None,
     "content_hash": "f" * 64, "logo_url": None, "logo_source": None,
     "observed_at": "2026-12-18T10:00:00+00:00", "jobs": []},
    {"domain": "down.com", "ats": None, "token": None, "job_count": 0, "tried": 1,
     "error": "known lever:down did not return a valid board on re-poll", "retryable": True, "deferred": False,
     "unchanged": False, "observed_at": "2026-12-18T10:00:00+00:00", "jobs": []},
    # Never asked: must not be recorded as a read.
    {"domain": "later.com", "ats": None, "token": None, "job_count": 0, "tried": 0, "error": "deadline",
     "retryable": True, "deferred": True, "jobs": []},
]

fake = FakeS3()
deltas.boto3 = type("m", (), {"client": staticmethod(lambda *a, **k: fake)})()
keys = deltas.put_fragment("bucket", probe_lines)
sent = [r for body in fake.bodies for r in json.loads(gzip.decompress(body))]
check("unchanged and failed reads are sent, a deferred board is not",
      [r["domain"] for r in sent] == ["quiet.com", "down.com"], sent)
check("as stubs with no jobs or validators", all("jobs" not in r and "etag" not in r for r in sent), sent)
check("in one fragment", len(keys) == 1, keys)

resolved = tmp / "resolved.ndjson"
resolved.write_text("".join(json.dumps(r) + "\n" for r in sent), encoding="utf-8")
listed = set()
with conn:
    load_resolved(conn, resolved, listed=listed)

rows = {r["domain"]: r for r in conn.execute("SELECT domain, ats, error, last_checked FROM companies")}
confirmed = dict(conn.execute(f"SELECT company_domain, {handler._confirmed_open_select(conn)} FROM jobs"))
check("the unchanged board's last_checked moves", rows["quiet.com"]["last_checked"] > TS_OLD, rows["quiet.com"])
check("and its open job is confirmed at that read",
      confirmed["quiet.com"] == rows["quiet.com"]["last_checked"], confirmed)
check("the failed board records the error and keeps its ats",
      rows["down.com"]["error"] and rows["down.com"]["ats"] == "lever", rows["down.com"])
check("and keeps its job confirmed at the last good read (#131)", confirmed["down.com"] == TS_OLD, confirmed)
check("and leaves last_checked at the last good read", rows["down.com"]["last_checked"] == TS_OLD, rows["down.com"])
check("no jobs row is written for either board",
      [tuple(r) for r in conn.execute("SELECT * FROM jobs ORDER BY id")] == jobs_before)
check("and neither counts as a board whose jobs were applied", listed == set(), listed)
check("the deferred board is untouched", "later.com" not in rows, sorted(rows))

# The next good read clears the error and moves last_checked.
resolved.write_text(json.dumps({"domain": "down.com", "ats": "lever", "token": "down", "tried": 1,
                                "unchanged": True, "observed_at": "2026-12-18T10:20:00+00:00"}) + "\n", encoding="utf-8")
with conn:
    load_resolved(conn, resolved)
row = conn.execute("SELECT error, last_checked FROM companies WHERE domain = 'down.com'").fetchone()
check("a later good read clears the error and moves last_checked", row["error"] is None and row["last_checked"] > TS_OLD,
      tuple(row))

print()
if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
