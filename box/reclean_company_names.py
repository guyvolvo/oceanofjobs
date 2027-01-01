"""Run today's Workday name cleaning over the names already stored (#133).

The resolver only asks a board again on --refresh, so a name stored
before PR #138 keeps the old cleaning ("GSK India Global Services
Private", "ZMC-US MA ZOLL Medical"). This re-cleans the stored names
with _clean_org and the domain's own labels, with no network calls,
and prints what would change, most open listings first:

    python box/reclean_company_names.py            # diff only, writes nothing
    python box/reclean_company_names.py --write    # update the local company-names.json

--write changes the file beside the database, which the resolver writes
first and box/apply_company_names.py reads last, so it wins over S3.
Run apply_company_names.py after it to put the names on the site.

The initials guard needs to know which source gave a name, and the file
does not keep that. Names that agree only through initials on a short
label are listed on stderr for a hand check, not changed.
"""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from referral_boards import REFERRAL_BOARDS  # noqa: E402
from resolve_company_names import NAMES_KEY, STATIC_NAMES, _agrees, _clean_org, _labels  # noqa: E402

DB = Path(os.environ.get("DATA_PATH", "/var/lib/otj/jobs.db"))


def reclean(names: dict[str, str], workday: list[tuple[str, str]]) -> list[tuple[str, str, str]]:
    """(domain, old, new) for each stored Workday name the rules now change.
    A name the rules reject outright becomes "", which shows the domain."""
    out = []
    for domain, token in workday:
        old = names.get(domain)
        if not old or domain in STATIC_NAMES or domain in REFERRAL_BOARDS:
            continue
        labels = _labels({"domain": domain, "ats": "workday", "token": token})
        _agrees(old, labels)  # prints the initials-only names to stderr
        new = _clean_org(old, labels) or ""
        if new != old:
            out.append((domain, old, new))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="update the local company-names.json")
    args = ap.parse_args()

    path = DB.with_name(NAMES_KEY)
    names = json.loads(path.read_text(encoding="utf-8"))
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    try:
        workday = conn.execute("SELECT domain, token FROM companies WHERE ats = 'workday'").fetchall()
        changes = reclean(names, workday)
        # One lookup per changed domain on idx_jobs_open_company, never a
        # GROUP BY over jobs: a full scan on the live database 503s the API.
        rows = [(conn.execute("SELECT count(*) FROM jobs WHERE company_domain = ? AND closed_at IS NULL",
                              (d,)).fetchone()[0], d, old, new) for d, old, new in changes]
    finally:
        conn.close()

    rows.sort(key=lambda r: -r[0])
    for n, d, old, new in rows:
        print(f"{n}\t{d}\t{old}\t{new}")
    print(f"{len(rows)} of {len(workday)} Workday names change, {sum(r[0] for r in rows)} open listings",
          file=sys.stderr)
    if args.write and rows:
        names.update({d: new for _, d, _, new in rows})
        path.write_text(json.dumps(names, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        print(f"wrote {path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
