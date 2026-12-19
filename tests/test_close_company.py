"""box/close_company.py on a scratch database: closes only the named
company's open rows and releases its company row (issues #114-#116).

Run directly, no framework:  python tests/test_close_company.py
"""

import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = str(ROOT / "box" / "close_company.py")
failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


with tempfile.TemporaryDirectory() as d:
    db = Path(d) / "jobs.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, company_domain TEXT, closed_at TEXT)")
    conn.execute("CREATE TABLE companies (domain TEXT PRIMARY KEY, ats TEXT, token TEXT, confidence TEXT,"
                 " job_count INTEGER, error TEXT, last_checked TEXT)")
    conn.executemany("INSERT INTO jobs VALUES (?, ?, ?)", [
        ("a", "eworgmbh.com", None),
        ("b", "eworgmbh.com", None),
        ("c", "eworgmbh.com", "2026-12-01T00:00:00+00:00"),
        ("d", "other.com", None),
    ])
    conn.executemany("INSERT INTO companies VALUES (?, ?, ?, ?, ?, ?, ?)", [
        ("eworgmbh.com", "teamtailor", "eworgmbh", "high", 500, None, None),
        ("other.com", "greenhouse", "other", "high", 1, None, None),
    ])
    conn.commit()
    conn.close()
    env = {**os.environ, "DATA_PATH": str(db)}

    dry = subprocess.run([sys.executable, SCRIPT, "eworgmbh.com", "--dry-run"], env=env, capture_output=True, text=True)
    check("dry run counts two", dry.returncode == 0 and "2 open rows" in dry.stdout, dry.stdout + dry.stderr)
    conn = sqlite3.connect(db)
    check("dry run writes nothing",
          conn.execute("SELECT COUNT(*) FROM jobs WHERE closed_at IS NULL").fetchone()[0] == 3)
    conn.close()

    run = subprocess.run([sys.executable, SCRIPT, "eworgmbh.com"], env=env, capture_output=True, text=True)
    check("run succeeds", run.returncode == 0, run.stdout + run.stderr)
    conn = sqlite3.connect(db)
    closed = dict(conn.execute("SELECT id, closed_at FROM jobs").fetchall())
    companies = {r[0]: r[1:] for r in conn.execute("SELECT domain, ats, token, job_count, error FROM companies")}
    conn.close()
    check("the company's open rows are closed", closed["a"] and closed["b"] and closed["a"] == closed["b"], repr(closed))
    check("an already closed row keeps its date", closed["c"] == "2026-12-01T00:00:00+00:00", repr(closed))
    check("another company is untouched", closed["d"] is None, repr(closed))
    ew = companies["eworgmbh.com"]
    check("the company row is released", ew[:3] == (None, None, 0) and "no longer in domains.txt" in ew[3], repr(ew))
    check("another company row is untouched", companies["other.com"][:2] == ("greenhouse", "other"))

    again = subprocess.run([sys.executable, SCRIPT, "eworgmbh.com"], env=env, capture_output=True, text=True)
    check("a second run is a no-op", again.returncode == 0 and "0 open rows" in again.stdout, again.stdout)

print(f"\n{len(failures)} failure(s)" if failures else "\nall passed")
sys.exit(1 if failures else 0)
