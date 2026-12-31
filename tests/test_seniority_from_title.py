"""The one-off box backfill for the #143 seniority rules, on a scratch
database. The rules themselves are covered in test_salary_estimate.py.

Run directly, no framework:  python tests/test_seniority_from_title.py
"""

import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


with tempfile.TemporaryDirectory() as d:
    db = Path(d) / "jobs.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, title TEXT, seniority TEXT, closed_at TEXT,"
                 " salary_text TEXT, salary_is_estimate INTEGER, salary_source TEXT,"
                 " salary_min_ils INTEGER, salary_max_ils INTEGER)")
    est = ("₪30K–37K", 1, "table", 30000, 37000)
    conn.executemany("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
        ("a", "NOC Engineer- Student Position", None, None, *est),
        ("b", "Linux kernel Team lead", "junior", None, *est),
        ("c", "Software Dev Engineer Intern", "intern", None, *est),
        ("d", "Sales Development Representative", "junior", None, *est),
        ("g", "Store Manager Trainee", "junior", None, *est),
        ("e", "Mechanical Engineer- Student Position", None, "2026-12-01", *est),
        ("f", "Machine Learning Student", None, None, "$40/hr", 0, "disclosed", None, None),
    ])
    conn.commit()
    conn.close()
    env = {**os.environ, "DATA_PATH": str(db), "PYTHONUTF8": "1"}
    script = str(ROOT / "box" / "seniority_from_title.py")
    dry = subprocess.run([sys.executable, script, "--dry-run"], env=env, capture_output=True, text=True)
    check("dry run counts four rows, three estimates",
          dry.returncode == 0 and dry.stdout.startswith("4 open rows to change, 3 table"), dry.stdout + dry.stderr)
    run = subprocess.run([sys.executable, script], env=env, capture_output=True, text=True)
    check("backfill runs", run.returncode == 0, run.stdout + run.stderr)
    conn = sqlite3.connect(db)
    got = {r[0]: r[1:] for r in conn.execute("SELECT id, seniority, salary_text, salary_min_ils FROM jobs")}
    conn.close()
    want = {"a": ("intern", None, None), "b": ("lead", None, None), "c": ("intern", None, None),
            "d": ("junior", "₪30K–37K", 30000), "e": (None, "₪30K–37K", 30000),
            "f": ("intern", "$40/hr", None), "g": ("junior", "₪30K–37K", 30000)}
    check("re-levels open rows, clears only table estimates", got == want, repr(got))

print(f"\n{len(failures)} failure(s)" if failures else "\nall passed")
sys.exit(1 if failures else 0)
