"""Ask Workday, one job at a time, about open jobs its listing can't show.

Workday's listing stops at 2,000 jobs, so a read of a bigger board is
incomplete and closes nothing (probe.WORKDAY_TOTAL_LIMIT). Without this,
a job that really closes on one of those boards stays open on ours for
good. On 2026-11-05 70 boards held 17,735 open jobs their latest read
had not returned; a sample of 40 was half still live, half gone.

Each such job gets its detail endpoint asked. The answer feeds the same
clock a complete read does (loader/load_to_sqlite.close_missing_jobs):
live resets it, gone advances it, and a job closes after 6 hours and 3
gone answers. Workday's own answers, checked against a listing search by
id on those 40: 200 with a title is live, 404 or a 403 with errorCode
S22 is gone. Anything else (a block, a 406, a timeout) says nothing.

Rotation lives in CHECKED next to jobs.db: when each job is next due.
Gone jobs come back in 2 hours so they can close, live ones in 12.

Open Workday jobs with no location are asked too, on any board: a live
answer carries the place (probe.workday_detail_location), written where
the stored location is still empty. Accenture's list sends no location,
and its 29,389 open jobs had none (#132).

A bot challenge stops the run (probe.is_challenge). It answers nothing,
so it moves no clock and closes nothing.

    python box/workday_checks.py --limit 2000
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "loader", ROOT / "box"):
    sys.path.insert(0, str(_p))

import probe  # noqa: E402
from load_to_sqlite import CLOSE_AFTER, CLOSE_AFTER_READS  # noqa: E402
from lock import exclusive  # noqa: E402

DB = Path(os.environ.get("DATA_PATH", "/var/lib/otj/jobs.db"))
CHECKED = DB.with_name("workday-checked.json")
TENANTS = ROOT / "workday-tenants.json"
WORKERS = 8
RECHECK = {"gone": timedelta(hours=2), "live": timedelta(hours=12), None: timedelta(hours=6)}
OPEN_ROWS = ("SELECT id, url, IFNULL(location, '') = '' FROM jobs"
             " WHERE company_domain = ? AND ats = 'workday' AND closed_at IS NULL")
BIG_BOARD = ("SELECT id, url FROM (SELECT id, url, location, last_seen, max(last_seen) OVER () AS latest FROM jobs"
             "  WHERE company_domain = ? AND ats = 'workday' AND closed_at IS NULL)"
             " WHERE julianday(last_seen) < julianday(latest) - 1.0 / 48 OR IFNULL(location, '') = ''")


def detail_url(url: str) -> str | None:
    """The cxs detail endpoint behind a job's public Workday URL."""
    u = urllib.parse.urlsplit(url)
    parts = [p for p in u.path.split("/") if p]
    if parts and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", parts[0]):
        parts = parts[1:]  # locale prefix
    if "myworkdayjobs.com" not in u.netloc or len(parts) < 3 or parts[1] != "job":
        return None
    return f"https://{u.netloc}/wday/cxs/{u.netloc.split('.')[0]}/{parts[0]}/job/{'/'.join(parts[2:])}"


def verdict(status: int, body: str) -> str | None:
    """"live", "gone", or None when the answer proves nothing."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if status == 200:
        return "live" if (data.get("jobPostingInfo") or {}).get("title") else None
    if status == 404 or (status == 403 and data.get("errorCode") == "S22"):
        return "gone"
    return None


def candidates(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """(job id, url) of open jobs on boards past Workday's listing limit
    that the board's latest read did not return, and of open jobs with no
    location on any board. The latest read is the board's newest
    last_seen: an unchanged board's read moves no rows.

    One board at a time on idx_jobs_company. Boards come from
    workday-tenants.json as well as companies, because a domain whose
    companies row names another ATS can still have a Workday board
    (pwc.com: 3,916 open). Only boards past the limit read last_seen,
    which sits after description and raw_json in the row. Grouping all
    open rows by board took 18 to 25 minutes; this took 10.4 for the same
    226,049 jobs on 2026-12-31, under the service's IO cap (#140)."""
    domains = {t["domain"] for t in json.loads(TENANTS.read_text(encoding="utf-8"))}
    domains |= {d for (d,) in conn.execute("SELECT domain FROM companies WHERE ats = 'workday'")}
    rows = []
    for domain in sorted(domains):
        jobs = conn.execute(OPEN_ROWS, (domain,)).fetchall()
        if len(jobs) >= probe.WORKDAY_TOTAL_LIMIT:
            rows += conn.execute(BIG_BOARD, (domain,)).fetchall()
        else:
            rows += [(jid, url) for jid, url, unplaced in jobs if unplaced]
    return rows


def record(conn: sqlite3.Connection, answers: dict[str, str], ts: str,
           places: dict[str, str] | None = None) -> dict[str, int]:
    """Feed the answers into the missing clock; close what has been gone
    for CLOSE_AFTER and CLOSE_AFTER_READS answers. places gives a live
    job's location, written only over an empty one, with its country and
    city read from it the way the loader reads them."""
    placed = [(loc, probe.country_string(loc), probe.city_string(loc), jid)
              for jid, loc in (places or {}).items() if loc and answers.get(jid) == "live"]
    n_placed = conn.executemany("UPDATE jobs SET location = ?, country = ?, city = ?"
                                " WHERE id = ? AND IFNULL(location, '') = ''", placed).rowcount
    live = [(jid,) for jid, v in answers.items() if v == "live"]
    gone = [(ts, jid) for jid, v in answers.items() if v == "gone"]
    conn.executemany("UPDATE jobs SET missing_since = NULL, missing_reads = 0"
                     " WHERE id = ? AND closed_at IS NULL AND missing_since IS NOT NULL", live)
    conn.executemany("UPDATE jobs SET missing_since = COALESCE(missing_since, ?),"
                     " missing_reads = COALESCE(missing_reads, 0) + 1 WHERE id = ? AND closed_at IS NULL", gone)
    cutoff = (datetime.fromisoformat(ts) - CLOSE_AFTER).isoformat(timespec="seconds")
    closing = [(ts, jid) for (_, jid) in gone if conn.execute(
        "SELECT 1 FROM jobs WHERE id = ? AND closed_at IS NULL AND missing_since <= ? AND missing_reads >= ?",
        (jid, cutoff, CLOSE_AFTER_READS)).fetchone()]
    conn.executemany("UPDATE jobs SET closed_at = ? WHERE id = ?", closing)
    return {"live": len(live), "gone": len(gone), "closed": len(closing), "placed": n_placed}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=2000)
    args = ap.parse_args()
    now = datetime.now(timezone.utc)
    ts = now.isoformat(timespec="seconds")
    try:
        due_at = json.loads(CHECKED.read_text())
    except (OSError, ValueError):
        due_at = {}
    ro = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    try:
        rows = candidates(ro)
    finally:
        ro.close()
    due_at = {jid: due_at[jid] for jid, _ in rows if jid in due_at}  # forget jobs no longer waiting
    todo = sorted((r for r in rows if due_at.get(r[0], "") <= ts), key=lambda r: due_at.get(r[0], ""))[:args.limit]
    print(f"{len(rows)} jobs past the listing limit, {len(todo)} asked this run")

    sess = probe.session()

    def ask(row):
        url = detail_url(row[1])
        if not url or probe.workday_challenged():
            return row[0], None, ""
        try:
            r = sess.get(url, timeout=20, headers={"Accept": "application/json"})
            if probe.is_challenge(r):
                probe.note_workday_challenge()
                return row[0], None, ""
            v = verdict(r.status_code, r.text)
            place = probe.workday_detail_location(json.loads(r.text)["jobPostingInfo"], row[1]) if v == "live" else ""
            return row[0], v, place
        except Exception:  # noqa: BLE001 -- no answer is not evidence either way
            return row[0], None, ""

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        answered = list(pool.map(ask, todo))
    for jid, v, _ in answered:
        due_at[jid] = (now + RECHECK[v]).isoformat(timespec="seconds")
    answers = {jid: v for jid, v, _ in answered if v}
    places = {jid: loc for jid, _, loc in answered if loc}
    if probe.workday_challenged():
        print("WORKDAY CHALLENGE: Workday answered with a bot challenge; the run stopped asking")
    # The same metric the Workday Lambda's log feeds, so infra/alarms.tf's
    # workday-challenged alarm emails for the box too (#131). No Unit: the
    # log filter's datapoints have none, and an alarm over mixed units is
    # undefined.
    try:
        import boto3

        boto3.client("cloudwatch").put_metric_data(Namespace="OceanOfJobs", MetricData=[
            {"MetricName": "WorkdayChallenged", "Value": int(probe.workday_challenged())}])
    except Exception as e:  # noqa: BLE001 -- the answers are recorded either way
        print(f"WorkdayChallenged not sent: {e!r}", file=sys.stderr)

    # 25 minutes: publish and apply took the disk past 10 on 2026-12-31 and the answers were lost (#140).
    with exclusive("workday-checks", wait=1500) as got:
        if not got:
            print("disk lock busy, answers dropped; the jobs stay due")
            return 1
        conn = sqlite3.connect(DB, timeout=30)
        conn.execute("PRAGMA busy_timeout = 30000")
        try:
            with conn:
                counts = record(conn, answers, ts, places)
        finally:
            conn.close()
    CHECKED.write_text(json.dumps(due_at))
    print(f"workday checks: {counts['live']} live, {counts['gone']} gone, {counts['closed']} closed,"
          f" {counts['placed']} given a location, {len(answered) - len(answers)} no answer")
    return 0


if __name__ == "__main__":
    sys.exit(main())
