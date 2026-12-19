"""backfill_places writes only rows whose country or city changed.

A PLACES_VERSION bump re-reads every row in jobs, about 2M on the box,
to change a fraction of a percent of them. Rewriting the rest is disk
writes and WAL growth on a disk-bound box for nothing.

Run directly, no framework:  python tests/test_places_backfill.py
"""

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "loader"))
sys.path.insert(0, str(ROOT / "api"))

import load_to_sqlite as lts  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE jobs (id TEXT PRIMARY KEY, location TEXT, country TEXT, city TEXT);
    CREATE TABLE writes (id TEXT);
    CREATE TRIGGER count_writes AFTER UPDATE ON jobs BEGIN
        INSERT INTO writes VALUES (new.id);
    END;
""")
conn.executemany("INSERT INTO jobs VALUES (?, ?, ?, ?)", [
    ("a", "Tel Aviv, Israel", "IL", "Tel Aviv"),   # already right
    ("b", "Dublin, OH", "IE", "Dublin"),           # tagged by the old resolver
    ("c", "Remote", "", ""),                       # no place, already stored as such
    ("d", "Berlin, Germany", None, None),          # never filled
])
conn.commit()

# A version bump walks every row.
lts._meta_set(conn, "places_version", "old")
conn.commit()
seen = lts.backfill_places(conn)
written = sorted(r[0] for r in conn.execute("SELECT id FROM writes"))
check("the re-tag visits every row", seen == 4, repr(seen))
check("only changed rows are written", written == ["b", "d"], repr(written))
check("the changed rows hold the new answer",
      [tuple(r) for r in conn.execute("SELECT country, city FROM jobs WHERE id IN ('b', 'd') ORDER BY id")]
      == [("US", "Dublin"), ("DE", "Berlin")],
      repr([tuple(r) for r in conn.execute("SELECT id, country, city FROM jobs")]))
check("the version is recorded", lts._meta_get(conn, "places_version") == lts.PLACES_VERSION)

# The fill-only pass after it finds nothing left to fill.
conn.execute("DELETE FROM writes")
seen = lts.backfill_places(conn)
check("nothing left to fill", seen == 0 and not conn.execute("SELECT 1 FROM writes").fetchone(), repr(seen))

print()
if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
