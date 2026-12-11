"""The pipeline's freshness, as CloudWatch metrics, from the box.

Everything that watched the pipeline before 2026-09-30 asked the wrong
question. /api/health asked whether the database was up; the Lambda
alarms asked whether a function had thrown. Both were green for the 40
hours in which no Greenhouse, Ashby or SmartRecruiters listing reached
the board, because the database was up and the failing runs threw
nothing the alarms counted. What was wrong was visible only in the data:
the newest Greenhouse listing was a day and a half old.

So this publishes that, once per publish tick (box/publish.py, every 15
minutes): for each of the main sources, how many minutes since the last
listing from it arrived, plus how many delta fragments are waiting to be
applied. infra/alarms.tf turns those into alarms. A source that has been
quiet for three hours is not a quiet market, it is a stalled scraper.
"""

import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

NAMESPACE = "OceanOfJobs"
# The sources whose silence means something. Each is polled every few
# minutes and posts many times an hour in normal times.
SOURCES = ("greenhouse", "ashby", "smartrecruiters", "lever", "comeet", "workday")
# Only the sources infra/alarms.tf watches are sent: each metric is billed
# monthly past the free ten.
ALARMED = ("greenhouse", "ashby", "smartrecruiters")


def _parse(stamp: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def freshness_minutes(conn, now: datetime | None = None) -> dict[str, float]:
    """Minutes since the newest listing from each source arrived.

    One grouped MAX over the jobs table, about five seconds on the box's
    4.8GB database (measured 2026-09-30), so it runs once a tick and not
    once a source. A source with no rows at all is left out rather than
    reported as infinitely stale: that is an empty database, not a
    stalled scraper, and the alarm treats a missing value on its own.
    """
    now = now or datetime.now(timezone.utc)
    marks = ",".join("?" * len(SOURCES))
    out: dict[str, float] = {}
    for ats, seen in conn.execute(
            f"SELECT ats, MAX(first_seen) FROM jobs WHERE ats IN ({marks}) GROUP BY ats", SOURCES):
        when = _parse(seen or "")
        if when is not None:
            out[ats] = max(0.0, (now - when).total_seconds() / 60)
    return out


def pending_fragments(spool: Path) -> int:
    """How many fetched fragments wait for an apply. Counted in the box's
    spool: S3 keeps every fragment for 7 days now (a log, see
    box/shadow_apply.py), so its count no longer means a backlog."""
    return sum(1 for _ in spool.glob("*.json"))


def publish(db: Path, bucket: str, cw=None, s3=None, now: datetime | None = None) -> dict:
    """Read the numbers and put them to CloudWatch in one call. Returns
    what was sent, for the log and the tests."""
    import sqlite3

    import boto3

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        fresh = freshness_minutes(conn, now)
    finally:
        conn.close()
    pending = pending_fragments(db.parent / "deltas") if bucket else None

    data = [{"MetricName": "SourceFreshnessMinutes", "Dimensions": [{"Name": "ats", "Value": ats}],
             "Value": round(minutes, 1), "Unit": "None"} for ats, minutes in sorted(fresh.items()) if ats in ALARMED]
    if pending is not None:
        data.append({"MetricName": "PendingFragments", "Value": pending, "Unit": "Count"})
    disk = shutil.disk_usage(db.parent)
    data.append({"MetricName": "DiskUsedPercent", "Value": round(100 * disk.used / disk.total, 1), "Unit": "Percent"})
    ok = db.with_name("alerts-ok-at")
    if ok.exists():
        # Minutes since alerts last ran without failing (box/shadow_apply.py).
        data.append({"MetricName": "AlertsOkAgeMinutes", "Unit": "None",
                     "Value": round((time.time() - ok.stat().st_mtime) / 60, 1)})
    not_polled = None
    if bucket:
        try:
            import known_gap

            not_polled = known_gap.count(db, bucket, s3)
            data.append({"MetricName": "CompaniesNotPolled", "Value": not_polled, "Unit": "Count"})
        except Exception as e:  # noqa: BLE001 -- never costs the freshness numbers
            print(f"known.json gap check failed: {e!r}", file=sys.stderr)
    if data:
        cw = cw or boto3.client("cloudwatch")
        cw.put_metric_data(Namespace=NAMESPACE, MetricData=data)
    return {"freshness_minutes": fresh, "pending_fragments": pending, "companies_not_polled": not_polled}


def heartbeat(cw=None) -> None:
    """One PublishRuns datapoint: a publish pass finished. infra/alarms.tf
    pages when none arrive for two hours, which is how a stopped or hung
    publisher shows up (2026-10-16: stopped four days, nothing noticed)."""
    import boto3

    cw = cw or boto3.client("cloudwatch")
    cw.put_metric_data(Namespace=NAMESPACE, MetricData=[{"MetricName": "PublishRuns", "Value": 1, "Unit": "Count"}])


if __name__ == "__main__":
    import os

    sent = publish(Path(os.environ.get("DATA_PATH", "/var/lib/otj/jobs.db")), os.environ.get("DATA_BUCKET", ""))
    print(sent, file=sys.stderr)
