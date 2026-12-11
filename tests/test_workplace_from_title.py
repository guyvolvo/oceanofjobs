"""Workplace type read from a title tag (issue #107), and the one-off
box backfill that applies the same rules to stored rows.

Run directly, no framework:  python tests/test_workplace_from_title.py
"""

import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import probe  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


def title(t):
    return probe._classify_workplace(t, probe._TITLE_WORKPLACE_RULES)


# Real titles from open Israeli listings, plus the common suffix forms.
CASES = [
    ("Principal Engineer (Hybrid, ISR)", "hybrid"),
    ("Sr. Engineer - Silicon Validation- Hybrid", "hybrid"),
    ("Software Engineer -Hybrid", "hybrid"),
    ("Senior Backend Engineer (Remote)", "remote"),
    ("Account Executive | Remote", "remote"),
    ("Data Engineer - Remote, Israel", "remote"),
    ("Solutions Architect, Remote", "remote"),
    ("QA Engineer (Tel Aviv - On-site)", "onsite"),
    ("Technician [Onsite]", "onsite"),
    ("Engineer (Hybrid/Remote)", "remote"),
    ("Product Manager – Hybrid", "hybrid"),
    # Not a tag: the word is part of the role.
    ("Remote Sensing Engineer", None),
    ("Hybrid Cloud Architect", None),
    ("Senior Engineer - Hybrid Cloud", None),
    ("Data Scientist (Remote Sensing)", None),
    ("Remote-first Team Lead", None),
    ("Non-Remote Support Engineer", None),
    ("Site Reliability Engineer", None),
    ("Software Engineer", None),
    ("", None),
]
for t, want in CASES:
    got = title(t)
    check(f"title {t!r} -> {want}", got == want, repr(got))


def job(t, location="", workplace=None):
    j = probe.Job(ats="workday", token="t", external_id="1", title=t, location=location, url="https://x")
    j.workplace_type = workplace
    return j


j = probe._fill_classifications([job("Principal Engineer (Hybrid, ISR)", "Tel Aviv, Israel")])[0]
check("fill reads the title when location is silent", j.workplace_type == "hybrid", repr(j.workplace_type))
j = probe._fill_classifications([job("Engineer (Hybrid)", "Remote - Israel")])[0]
check("location beats title", j.workplace_type == "remote", repr(j.workplace_type))
j = probe._fill_classifications([job("Engineer (Remote)", "Tel Aviv", workplace="onsite")])[0]
check("structured ATS value beats title", j.workplace_type == "onsite", repr(j.workplace_type))
j = probe._fill_classifications([job("Remote Sensing Engineer", "Haifa, Israel")])[0]
check("no tag stays unknown", j.workplace_type is None, repr(j.workplace_type))

# The backfill on a scratch database.
with tempfile.TemporaryDirectory() as d:
    db = Path(d) / "jobs.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, title TEXT, workplace_type TEXT, closed_at TEXT)")
    conn.executemany("INSERT INTO jobs VALUES (?, ?, ?, ?)", [
        ("a", "Principal Engineer (Hybrid, ISR)", None, None),
        ("b", "Engineer (Remote)", "onsite", None),
        ("c", "Engineer (Remote)", None, "2026-12-01"),
        ("d", "Remote Sensing Engineer", None, None),
        ("e", "Validation- On Site", None, None),
    ])
    conn.commit()
    conn.close()
    env = {**os.environ, "DATA_PATH": str(db)}
    dry = subprocess.run([sys.executable, str(ROOT / "box" / "workplace_from_title.py"), "--dry-run"],
                         env=env, capture_output=True, text=True)
    check("dry run counts two", dry.returncode == 0 and dry.stdout.startswith("2 open rows"), dry.stdout + dry.stderr)
    run = subprocess.run([sys.executable, str(ROOT / "box" / "workplace_from_title.py")],
                         env=env, capture_output=True, text=True)
    check("backfill runs", run.returncode == 0, run.stdout + run.stderr)
    conn = sqlite3.connect(db)
    got = dict(conn.execute("SELECT id, workplace_type FROM jobs").fetchall())
    conn.close()
    want = {"a": "hybrid", "b": "onsite", "c": None, "d": None, "e": "onsite"}
    check("backfill touches only open NULL rows with a tag", got == want, repr(got))

print(f"\n{len(failures)} failure(s)" if failures else "\nall passed")
sys.exit(1 if failures else 0)
