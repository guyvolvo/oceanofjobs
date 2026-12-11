"""Apply pending delta fragments to the box's own jobs.db, in place.

The Lambda applier (scrape_maintenance_handler.py) pulls the 600MB
snapshot from S3, applies a few fragments, pushes it back and deletes
the fragments. This does the middle step against a file that never
moves, and nothing else: it does not delete fragments from S3, upload a
snapshot, or write status files, because while the box runs in the
shadow of the Lambda stack the Lambda still owns all of that.

Fragments come from the local spool that fetch_fragments.py fills, not
from S3 directly. That split is the whole reason the spool exists: the
Lambda deletes a fragment within minutes of it being written, an apply
here can take longer than that, and anything cleared during an apply
used to be lost to this box. See fetch_fragments.py.

What it does share is the loader. load_to_sqlite.py with --resolved and
--out and no --bucket is exactly "apply this to that file," and --box
adds the category column, canonical posted_at and the board's indexes.
Descriptions still go to S3 through the loader's own put_many, keyed by
job id, the same objects the Lambda writes, so the two appliers cannot
disagree about them.

One flag decides which of the two this is. While OTJ_PRIMARY is unset
the Lambda applier is still in charge and this does only what cannot
collide with it. Set it and this takes over the whole job: clearing
fragments from S3, evaluating alerts, writing the status files the site
reads, archiving closed listings and publishing the frontend's
artifacts. Everything behind that flag is something two appliers must
not both do, most obviously the alert digests, which would arrive
twice.

Runs from a systemd timer every minute. A run that finds nothing costs
one directory listing.
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "api", ROOT / "loader"):
    sys.path.insert(0, str(_p))

from deltas import PREFIX as DELTA_PREFIX, unpack, unpacked_size  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lock import clear_waiting, exclusive, note_waiting, someone_waiting  # noqa: E402

DB = Path(os.environ.get("DATA_PATH", "/var/lib/otj/jobs.db"))
BUCKET = os.environ["DATA_BUCKET"]
SPOOL = DB.parent / "deltas"
WORK = DB.with_name("delta-resolved.json")
# Bounded by bytes, like the Lambda, and lower than it rather than
# higher.
#
# This was 96MB, double the Lambda's 48MB, set on a box with 1.8GB of
# RAM against the Lambda's 3GB. On 2026-09-23 a 96MB batch reached
# 1,379,108kB resident and the kernel's OOM killer took the applier,
# and with it sshd and cloudflared: the machine stopped answering and
# the site went down until it was rebooted. read_fragments parses the
# whole batch into Python objects at once and these fragments are
# mostly long description strings, so the inflation is about 14x, not
# the 4x a rule of thumb suggests.
#
# 48MB, the Lambda's own figure, after 24MB proved too tight: a single
# fragment is about 19MB now, so a 24MB budget took exactly one per run
# against a sweep producing roughly 20MB a minute, which is break-even
# and drained a 70-fragment backlog at one fragment a minute.
#
# Back to 96MB on 2026-10-01 (4e4c2e3), on a t4g.medium with 4GB, so a
# run drains twice the fragments. Since 2026-10-17 _read holds one
# fragment at a time, not the whole batch, so the 14x above applies to
# a single fragment rather than to all 96MB.
#
# Measured at 48MB the process held about 86MB resident for a
# 19MB fragment. The much larger number systemd reports for the unit is
# mostly page cache, which cgroup v2 charges to whichever cgroup faults
# it in, so reading and writing a 2.7GB database inflates it well past
# what the program actually allocates. The cgroup limit is still the
# backstop against a runaway batch; it is just not a reading of this
# program's own appetite.
MAX_APPLY_BYTES = 96 * 1024 * 1024
# A run keeps taking batches until it has held the disk this long or
# another job is waiting for it. One batch per run left the timer's gap
# between batches. Four minutes plus the batch in hand is about what one
# slow batch held the lock for before (281s, 2026-10-21), so the
# publisher and the snapshot wait no longer than they did.
APPLY_BUDGET_S = 4 * 60
# Whether this box is the only applier. See the module docstring.
PRIMARY = os.environ.get("OTJ_PRIMARY") == "1"
# Listings closed longer ago than this leave the snapshot for S3. Same
# number the Lambda applier uses, and for the same reason: every reader
# of a closed job row works inside 14 days (loader/archive.py). Paced to
# once a day inside archive.py, not once per apply, except while a
# backlog is draining in batches.
ARCHIVE_CLOSED_DAYS = 14
# Alerts are evaluated at most this often. Each alert keeps its own
# watermark, so a later evaluation sends everything an earlier one would
# have; the cost was 78 to 100 seconds on every apply (2026-10-02), which
# is most of a run when the box is behind. An instant alert waits at most
# this long more.
ALERTS_EVERY_S = 10 * 60
# While more than another full batch is still queued, alerts wait for the
# queue instead, up to this long. They cost 120 to 310 seconds a run on a
# disk-bound box (2026-10-16), inside the apply lock, so evaluating them
# every ten minutes during an evening backlog left the box applying about
# half the time it held the disk.
ALERTS_DEFER_MAX_S = 30 * 60
ALERTS_STAMP = DB.with_name("alerts-ran-at")
# Touched only when an evaluation worked, for the AlertsOkAgeMinutes
# metric. ALERTS_STAMP is touched before the run, so it moves on failure too.
ALERTS_OK = DB.with_name("alerts-ok-at")


def _write_status(phase: str, detail: str = "") -> None:
    """merge-status.json, which the board's own status card and the
    countdown on it read through /api/pipeline-status. Same key and same
    shape as the Lambda applier writes, because it is the same file;
    only one of the two may write it, which is what PRIMARY decides.
    Never raises: a status write is not worth failing an apply over."""
    if not PRIMARY:
        return
    import boto3

    try:
        boto3.client("s3").put_object(
            Bucket=BUCKET, Key="merge-status.json", ContentType="application/json",
            Body=json.dumps({
                "phase": phase, "detail": detail,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }).encode("utf-8"),
        )
    except Exception as e:  # noqa: BLE001
        print(f"merge-status.json write failed (non-fatal): {e!r}", file=sys.stderr)


def _alerts_due(every: int = ALERTS_EVERY_S) -> bool:
    try:
        return time.time() - ALERTS_STAMP.stat().st_mtime >= every
    except OSError:
        return True


def _alerts_now(pending: int, taken: int) -> bool:
    """Due, and either the queue is about caught up or they have waited
    ALERTS_DEFER_MAX_S already. Caught up means what is left after this
    batch fits in one more."""
    behind = pending - taken > taken
    return _alerts_due() and (not behind or _alerts_due(ALERTS_DEFER_MAX_S))


def _owed_path() -> Path:
    return ALERTS_STAMP.with_name("alerts-owed")


def _owe_alerts() -> None:
    try:
        _owed_path().touch()
    except OSError:
        pass


def _alerts_owed() -> bool:
    return _owed_path().exists()


def _mark_alerts_ran() -> None:
    try:
        ALERTS_STAMP.touch()
        _owed_path().unlink(missing_ok=True)
    except OSError:
        pass


def _run_alerts() -> str:
    """Match new listings against saved filters and send the digests.

    The single most important thing on the other side of PRIMARY. Two
    appliers evaluating the same alerts send every digest twice, and a
    box that never evaluates them sends none at all while looking
    perfectly healthy, which is the failure nobody notices.

    watched-domains.json rides along because this is where the alert
    table is already being read: it tells the sweep which companies
    somebody is following so it can poll them more often (see
    loader/scrape_state.WATCHED_CEILING_S).
    """
    if not PRIMARY:
        return ""
    import boto3

    from alerts import evaluate_alerts

    _write_status("sending alerts", "matching new listings against saved filters")
    _mark_alerts_ran()
    try:
        result = evaluate_alerts(DB)
    except Exception as e:  # noqa: BLE001
        print(f"alert evaluation failed (non-fatal): {e!r}", file=sys.stderr)
        return ", alerts failed"
    if result.get("errors"):
        print(f"alert evaluation errors: {result['errors']}", file=sys.stderr)
    if len(result.get("errors") or []) < result.get("alerts_checked", 0) or not result.get("alerts_checked"):
        try:
            ALERTS_OK.touch()
        except OSError:
            pass
    domains = result.get("watched_domains")
    if domains is not None:
        # None means evaluate_alerts declined to run at all, and an
        # empty file would send every followed board back to the
        # four-hour polling ceiling.
        try:
            boto3.client("s3").put_object(
                Bucket=BUCKET, Key="watched-domains.json", ContentType="application/json",
                Body=json.dumps({
                    "domains": list(domains),
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }).encode("utf-8"),
            )
        except Exception as e:  # noqa: BLE001
            print(f"watched-domains.json write failed (non-fatal): {e!r}", file=sys.stderr)
    return (f", alerts {result.get('alerts_checked', 0)} checked"
            f"/{result.get('digests_sent', 0)} sent")


def _refresh_logos() -> None:
    """company-logos.json, which resolve_company_logos.py writes to S3 on
    its own schedule and the applier stamps onto the snapshot. Read-only
    and safe for either applier, so it is not behind PRIMARY: without it
    the box's logos are frozen at whenever it was seeded. Conditional on
    ETag, so a run that changes nothing costs one HEAD."""
    import boto3

    dest = DB.with_name("company-logos.json")
    tag = dest.with_suffix(".etag")
    try:
        s3 = boto3.client("s3")
        head = s3.head_object(Bucket=BUCKET, Key="company-logos.json")
        if dest.exists() and tag.exists() and tag.read_text(encoding="utf-8") == head["ETag"]:
            return
        s3.download_file(BUCKET, "company-logos.json", str(dest))
        tag.write_text(head["ETag"], encoding="utf-8")
        print(f"company-logos.json refreshed ({dest.stat().st_size} bytes)")
    except Exception as e:  # noqa: BLE001
        print(f"company-logos.json refresh skipped (non-fatal): {e!r}", file=sys.stderr)


def _read(paths: list[Path], out: Path) -> int:
    """Every result across these fragments, in name order, written to
    `out` one per line. Returns how many.

    Concatenated rather than merged, for the reason deltas.read_fragments
    gives: load_resolved is an upsert keyed on job id, so replaying an
    older entry before a newer one lands on the newer one.

    One line per result, so the loader's iter_resolved reads them one at
    a time. This used to build the whole batch as one list and dump it as
    one JSON array, which the loader then parsed whole a second time: two
    copies of the batch in memory, the shape that ran the box out of
    memory on 2026-09-23. Now at most one fragment is held at once.
    """
    n = 0
    with out.open("w", encoding="utf-8") as fh:
        for p in paths:
            try:
                results = json.loads(unpack(p.read_bytes()))
            except (OSError, ValueError) as e:
                # A fragment that cannot be parsed will never parse. Moving
                # it aside keeps the queue draining instead of retrying it
                # every minute forever, and leaves it for a human to look at.
                print(f"unreadable, set aside: {p.name}: {e!r}", file=sys.stderr)
                p.rename(p.with_suffix(".bad"))
                continue
            for r in results:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            n += len(results)
    return n


# The freshness metrics the alarms read, sent from here every five
# minutes. They used to go out only when a publisher run began, and a
# publisher run that steps aside for applies can last over an hour: no
# datapoints, which the alarms treat as breaching, and every per-source
# staleness alarm fired at once with listings minutes old (2026-10-02).
METRICS_EVERY_S = 5 * 60
METRICS_STAMP = DB.with_name("metrics-sent-at")


def _send_metrics() -> None:
    try:
        if time.time() - METRICS_STAMP.stat().st_mtime < METRICS_EVERY_S:
            return
    except OSError:
        pass
    try:
        METRICS_STAMP.touch()
        import metrics
        metrics.publish(DB, BUCKET)
    except Exception as e:  # noqa: BLE001 - a missed metric is the alarm's business, not the apply's
        print(f"metrics failed: {e!r}", file=sys.stderr)


def main() -> int:
    if PRIMARY:
        _send_metrics()
    # The publisher is waiting for the disk: let it have the next gap.
    # Applies run back to back and used to starve it (no precomputed
    # stats for five hours, 2026-10-01); one tick's delay here costs
    # nothing, the spool keeps.
    # Either way it leaves a marker while fragments are queued, so a long
    # holder can step aside for it (lock.let_through) instead of keeping
    # the disk for the whole of a slow precompute.
    queued = SPOOL.is_dir() and any(SPOOL.glob("*.json"))
    waiting = someone_waiting(but="apply")
    if waiting:
        if queued:
            note_waiting("apply")
        print(f"apply: yielding the disk to {waiting}")
        return 0
    with exclusive("apply") as got:
        if not got:
            # The snapshot job or the publisher has the disk. The spool
            # keeps filling and the next tick picks this up.
            if queued:
                note_waiting("apply")
            return 0
        try:
            return _apply()
        finally:
            clear_waiting("apply")


def _apply() -> int:
    started = time.monotonic()
    if not SPOOL.is_dir():
        print("no spool yet, waiting for fetch_fragments")
        return 0
    pending = sorted(SPOOL.glob("*.json"))
    if not pending:
        # The last apply may have skipped alerts as too soon; when the
        # queue runs dry, nothing else would ever send those.
        if _alerts_owed() and _alerts_due():
            print(f"alerts while idle{_run_alerts()}")
        _write_status("idle", "no pending deltas")
        print("nothing pending")
        return 0
    _refresh_logos()
    batches = 0
    while True:
        rc, take = _apply_batch(pending)
        if rc:
            return rc
        batches += 1
        left = sorted(SPOOL.glob("*.json"))
        if not left or time.monotonic() - started >= APPLY_BUDGET_S or someone_waiting(but="apply"):
            break
        pending = left

    alerts_started = time.monotonic()
    if _alerts_now(len(left) + len(take), len(take)):
        alerts = _run_alerts()
    else:
        _owe_alerts()
        alerts = ", alerts next time"
    print(f"run: {batches} batches, {len(left)} fragments left{alerts}, "
          f"total {time.monotonic() - started:.1f}s (alerts {time.monotonic() - alerts_started:.0f}s)")
    return 0


def _apply_batch(pending: list[Path]) -> tuple[int, list[Path]]:
    """Apply the oldest fragments in `pending` that fit MAX_APPLY_BYTES as
    one loader run. Returns the loader's exit code and what it took."""
    started = time.monotonic()
    take, total = [], 0
    for p in pending:
        # Uncompressed: the budget is about memory, and gzip shrinks a file ~10x.
        size = unpacked_size(p)
        if take and total + size > MAX_APPLY_BYTES:
            break
        take.append(p)
        total += size

    companies = _read(take, WORK)
    if not companies:
        print(f"{len(take)} fragments held nothing to apply")
        for p in take:
            p.unlink(missing_ok=True)
        return 0, take
    read_s = time.monotonic() - started

    _write_status("merging", f"applying {len(take)} of {len(pending)} delta fragments")
    logos = DB.with_name("company-logos.json")
    cmd = [sys.executable, str(ROOT / "loader" / "load_to_sqlite.py"),
           "--resolved", str(WORK), "--out", str(DB),
           "--drop-description", "--skip-vacuum", "--skip-known", "--box",
           "--last-fragment", DELTA_PREFIX + take[-1].name]
    if logos.exists():
        cmd += ["--logos", str(logos)]
    # Placing location strings starts the day this file is put on the box,
    # not when the code ships (loader/location_places.py).
    gazetteer = DB.with_name("gazetteer.tsv.gz")
    if gazetteer.exists():
        cmd += ["--gazetteer", str(gazetteer)]
    if PRIMARY and len(pending) - len(take) <= len(take):
        # Caps the file instead of letting it grow forever. Paced to
        # once a day inside archive.py. Only once the queue is about
        # caught up, the same test as alerts: a capped batch deletes
        # 20,000 rows and their index entries, about as many page writes
        # as the batch of fragments it rides with (2026-10-21).
        #
        # --archive-bucket, never --bucket. --bucket drives the loader's
        # whole pull-modify-push cycle, so passing it here downloaded
        # the S3 snapshot over this box's live database on every apply,
        # replaced the 2.66GB file with the 745MB copy that has the
        # search index deliberately stripped, and eventually left the
        # file malformed when the API had it open. load_to_sqlite now
        # refuses --box with --bucket outright.
        cmd += ["--archive-bucket", BUCKET,
                "--archive-closed-days", str(ARCHIVE_CLOSED_DAYS)]
    loader_started = time.monotonic()
    load = subprocess.run(cmd, capture_output=True, text=True, timeout=1500)
    loader_s = time.monotonic() - loader_started
    if load.stderr:
        print(load.stderr.strip())
    if load.returncode != 0:
        # The spool is left alone, so the next run retries exactly this
        # batch. Same posture as the Lambda's own "delete only after a
        # successful push".
        _write_status("error", f"load_to_sqlite.py exited {load.returncode}")
        print(f"load_to_sqlite.py exited {load.returncode}", file=sys.stderr)
        return load.returncode, take

    for p in take:
        p.unlink(missing_ok=True)
    # Fragments stay in S3 (a lifecycle rule expires deltas/ after 7 days,
    # infra/s3.tf), so S3 is a log rather than a queue: deleting here lost
    # a batch whenever the disk died before Litestream shipped it (up to
    # 30 s). A restore replays everything after meta.last_fragment_key.
    apply_s = time.monotonic() - started
    # The artifacts the site reads are built by box/publish.py on its own
    # timer, not here. They are not part of applying deltas, and their
    # memory used to add to this process's: the sitemap build alone is
    # 433MB and 392s, which on top of the fragments this already holds
    # reached the cgroup limit and stopped applies finishing at all.
    print(f"applied {companies} companies from {len(take)} of {len(pending)} spooled fragments "
          f"({total / 1048576:.0f}MB): read {read_s:.1f}s, apply {apply_s:.1f}s (loader {loader_s:.0f}s)")
    _write_status("idle", f"last apply: {companies} companies from {len(take)} fragments")
    return 0, take


if __name__ == "__main__":
    sys.exit(main())
