"""EventBridge-triggered Lambda for Workday's own fast re-poll cycle.

A dedicated function, not folded into scrape_handler.py's fast-poll
alongside everything else -- Workday was excluded from that Lambda after
a real production outage (see probe.py's WORKDAY_MAX_JOBS comment):
Workday's own connection pool competing with the rest of the fleet's, in
one shared process, for a Lambda concurrency budget too small to reserve
against. Measured live (2026-09-07) that yesterday's Israel-facet
filtering brought a full 12-company run down to ~7s from real Lambda
infrastructure, comfortably safe today -- but a SEPARATE function keeps
it that way structurally as domains.txt keeps growing, instead of
relying on re-measuring before it quietly drifts back toward the
failure point. jobs.db/known.json are a third independent writer now,
on top of the fast-poll and the once-daily discover run -- safe, same
as any number of writers, because of load_to_sqlite.py's own
conditional-write retry loop (see s3_push_conditional's docstring).

Reads its company list from companies.yml (bundled in this Lambda's own
deployment package -- see deploy-scrape-lambda.yml -- same as probe.py's
own PINS), not S3's known.json, which doesn't carry israel_facets.

Partition & Merge (2026-09-08): writes its own jobs-partition-workday.db
instead of the shared jobs.db -- scrape_handler.py's own docstring has
the full "why" (jobs.db's total size, not company count, was what
actually caused the 2026-09-08 outage). Never touches known.json at all
(never did -- companies.yml/PINS drives this Lambda instead), so
--skip-known here is a no-op in effect, just consistent with the other
writer. scrape_maintenance_handler.py's hourly merge treats this
partition as pinned, not shard-numbered: every row here is trusted as-is,
no reassignment concept applies to a hand-maintained company list -- see
loader/merge_partitions.py's own docstring.

Tenants and change detection (2026-09-21): the tenant list is
companies.yml's pins plus workday-tenants.json, which discovery fills
from Common Crawl (1,609 tenants in one snapshot against 26 pins). Each
tenant is polled on its own schedule, kept in workday-poll-state.json.gz
with loader/scrape_state.py, the fast poll's own module: one request for
page 1, whose total and newest twenty ids are the board's fingerprint,
and only a board whose fingerprint moved is walked, with its pages
fetched together. Measured live on 3M's 677: 1.4s unchanged, 12.7s
walked with ids known, 75s the first time with every description.
every_hours no longer applies to Workday tenants; the state's own
backoff does (5 minutes to 4 hours, reset on change), under this
Lambda's hourly schedule.

Deliver, then remember (2026-09-22): put_fragment runs before
scrape_state.record and before KNOWN_KEY is saved. The old
order wrote each tenant's fingerprint to S3 and only then delivered, so
a run that died in between left tenants whose state said "read it,
nothing new" about jobs that had never reached jobs-read.db. deltas.py
drops unchanged results from fragments, so those tenants were gone for
good unless their board moved on its own. Counted on 2026-09-22 against
/api/companies?ats=workday: 1,212 of 2,800 tenants had ever landed.
WORKDAY_STATE_VERSION below is how the 1,614 that had not get read
again without anybody editing S3.

Known-state-gated descriptions (2026-09-08, same day, once partitioning
made this cadence affordable to shrink): Workday's own search endpoint
sends Cache-Control: no-store, no-cache and no ETag at all (confirmed
live) -- unlike Greenhouse/Lever/Ashby/SmartRecruiters, there's no
protocol-level "has this changed" to condition on. _load_known() reads
the last-known open job ids (from KNOWN_KEY) before probing, and probe.f_workday's own known_external_ids parameter
uses that to skip the (real cost driver) per-job description fetch for
jobs we already have -- see probe.py's own docstring for why the
description gets skipped, not the whole job. A job whose description
isn't refetched keeps whatever's already in jobs-read.db: load_to_
sqlite.py's own upsert_job() already only overwrites description when
the new value is non-empty, so an unfetched (None) description is a
correct no-op there, not a silent wipe.
"""

import gzip
import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import boto3

import probe

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT / "loader"))
import scrape_state  # noqa: E402
from deltas import put_fragment  # noqa: E402

# Reported live: "most Workday listings have no description." Workday's
# own list endpoint never has one at all -- _workday_job_detail() only
# fills it in on a per-job detail fetch, previously gated on this same
# flag being globally on (only scrape-discover.yml's once-daily full
# batch sets it). This Lambda is now the exception: the master switch
# stays on, but known_external_ids (see this module's own docstring)
# gates it per job now, not per run -- a job we already have skips the
# description fetch regardless of this flag, so the real cost is roughly
# "new/changed jobs only" rather than "every open job, every cycle."
probe.FETCH_FULL_DESCRIPTIONS = True

# Microsoft, Google, Apple and Amazon, read globally. Same Lambda for the
# same reason Workday is here: hundreds of pages a company is too slow for
# the five-minute sweep. About 33,000 roles between them, so each run
# describes only jobs this partition has no description for yet, at most
# NEW_DESCRIPTIONS_PER_RUN a company, and the first run's backlog drains
# over the next few hours instead of one run that cannot finish.
#
# Check Point rides along here for a different reason: its site is one
# 4MB page read in about a second, but it has no dates and no API, so it
# is read hourly rather than every five minutes to go easy on it.
# WP Job Openings sites (NSO) are here because nsogroup.com refuses
# GitHub's runners, and that is the only way into the sweep.
# Oracle Recruiting Cloud boards read a couple of hundred roles a page
# and want a per-job call for each full posting, so they read hourly
# with a budget rather than every five minutes.
BIG_TECH_ATS = probe.BIG_TECH_ATS
# Two budgets, because the two kinds of description cost different things.
# Microsoft and Apple need a request per description, so theirs is a time
# budget: 300 calls fits a run beside Workday, four global reads and the
# load in 900s. Google and Amazon carry the text in their listing pages, so
# theirs is a memory budget: the first global run built all 25,000 of them
# and died at 1024MB before writing anything.
NEW_DESCRIPTIONS_PER_RUN = 1000
DETAIL_CALLS_PER_RUN = 300
CHECKPOINT_DESCRIPTIONS_PER_RUN = 100
# Left for the load and the fragments once polling is done.
BIG_TECH_TIME_RESERVE_MS = 300_000
# Discovery's Workday tenants (merge_discovered_batch.py writes it, the
# deploy bundles it), read beside companies.yml's hand-verified pins.
TENANTS_PATH = ROOT / "workday-tenants.json"
# Discovery's Oracle boards, the same way (merge_discovered_batch.py
# writes it, the deploy bundles it), read beside companies.yml's oracle pins.
ORACLE_PATH = ROOT / "oracle-boards.json"
# This Lambda's own poll state, the same shape and module as the fast
# poll's (loader/scrape_state.py) under its own key: per tenant, when it
# is next due and the fingerprint of its board when last read.
WORKDAY_STATE_KEY = "workday-poll-state.json.gz"
# Bumped when a stored fingerprint stops meaning "the jobs behind this
# were delivered". A tenant whose row was written by an older version is
# read in full once, whatever its fingerprint says, and then goes back to
# normal fingerprint behaviour. Same shape as LOGO_CHECK_VERSION in
# resolve_company_logos.py, and it exists for the same reason: the rows
# live in S3 and there is no way to go and edit them by hand.
#
# 2 because version 1 rows are the ones the old ordering stranded. That
# ordering saved the fingerprint before put_fragment had sent anything,
# so every run that died in between left tenants whose state said "read
# it, nothing new" while jobs-read.db had never seen them once. A
# stranded tenant only escapes by posting a job, which moves its
# fingerprint. A quiet board waits forever.
#
# Measured 2026-09-22 against /api/companies?ats=workday: 1,212 of the
# 2,800 tenants had ever landed, and the 1,614 that never did hold about
# 372,000 jobs at probe.WORKDAY_MAX_JOBS.
#
# The re-read this forces is cheap. The partition still has those jobs
# with description_sha set, so described covers them and f_workday skips
# every detail fetch. It is a page walk, not a first read.
WORKDAY_STATE_VERSION = 2
# Tenants read at once. Each is its own host, so Workday's limits do not
# add up across them; the ceiling is this process's own connections
# (probe.session() keeps 16 per host, and a tenant uses up to 8 for
# pages plus 4 for details).
TENANT_WORKERS = 6
# Stop taking on tenants when this much time is left: the big-tech reads
# and the partition load still have to run, and the tenants already in
# flight finish first. Whatever was not reached stays due and goes first
# next run (scrape_state.due orders by overdue). Measured 2026-09-21:
# the first run stopped taking tenants at 450s left and still timed out
# at 900s, because twelve first-time tenants were in flight and PwC's
# 4,049 descriptions alone were minutes.
WORKDAY_TIME_RESERVE_MS = BIG_TECH_TIME_RESERVE_MS + 240_000
# New descriptions per tenant per run. A tenant's first read describes
# this many and leaves the rest for later runs; the gate is the set of
# jobs already described (from KNOWN_KEY), not merely seen, so an
# undescribed job is described on its next turn, not never.
WORKDAY_DESCRIBE_PER_TENANT = 300

BUCKET = os.environ["DATA_BUCKET"]
# What this Lambda remembers between runs, per company: its open job ids,
# which of those already have a description, and when it was last read.
# A few MB gzipped. It replaced the 1.29GB jobs-partition-workday.db,
# which was pulled twice and pushed once a run to answer those three
# questions, and whose loader step had failed on every run since
# 2026-09-23 (a module missing from the package), so every tenant looked
# new and every_hours never held.
KNOWN_KEY = "workday-known.json.gz"


def _write_status(s3, phase: str, detail: str = "") -> None:
    """Same shape and same file as scrape_handler.py's own -- see that
    function's docstring. Both Lambdas share one status.json; whichever
    ran most recently is simply what /api/pipeline-status reports.
    """
    try:
        s3.put_object(
            Bucket=BUCKET, Key="status.json", ContentType="application/json",
            Body=json.dumps({
                "phase": phase, "detail": detail, "run": "workday-poll",
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }).encode("utf-8"),
        )
    except Exception as e:
        print(f"status.json write failed (non-fatal): {e!r}")


def _load_known(s3) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, str]]:
    """(open ids, described ids, last good read) per company, from
    KNOWN_KEY. Unreadable, the run ends here: nothing is written before
    this, so a failed read costs one run. Carrying on with empty maps did
    not: _save_known writes only the companies a run reaches, so one S3
    timeout would have left the file with a hundred of its 3,400 and made
    the rest new for weeks of full re-reads."""
    raw = json.loads(gzip.decompress(s3.get_object(Bucket=BUCKET, Key=KNOWN_KEY)["Body"].read()))
    return ({d: set(v.get("open") or ()) for d, v in raw.items()},
            {d: set(v.get("described") or ()) for d, v in raw.items()},
            {d: v["polled"] for d, v in raw.items() if v.get("polled")})


def _remember(known, described, polled, results, now: str) -> None:
    """Fold this run's reads into the three maps. A failed read keeps what
    was known and its old read time, so it stays due."""
    for r in results:
        if not r.get("ats"):
            continue
        domain = r["domain"]
        polled[domain] = now
        if r.get("unchanged"):
            continue
        ids = r["ids"]
        known[domain] = ids
        # A job skipped for being described already comes back with no text.
        described[domain] = ((described.get(domain) or set()) & ids) | r["described_ids"]


def _spill(fh, r: dict) -> dict:
    """Write one company's full read to the run's file and keep only what
    the counts, the poll state and _remember need, so a run holds one
    company's jobs at a time instead of every tenant's."""
    fh.write(json.dumps(r, separators=(",", ":")) + "\n")
    jobs = r.get("jobs") or []
    return {**{k: v for k, v in r.items() if k != "jobs"},
            "ids": {j["external_id"] for j in jobs},
            "described_ids": {j["external_id"] for j in jobs if j.get("description")}}


def _replay(fh):
    fh.seek(0)
    for line in fh:
        yield json.loads(line)


def _save_known(s3, known, described, polled) -> bool:
    body = {d: {"open": sorted(known.get(d) or ()), "described": sorted(described.get(d) or ()),
                "polled": polled.get(d)} for d in set(known) | set(polled)}
    try:
        s3.put_object(Bucket=BUCKET, Key=KNOWN_KEY, ContentType="application/json", ContentEncoding="gzip",
                      Body=gzip.compress(json.dumps(body, separators=(",", ":")).encode("utf-8")))
        return True
    except Exception as e:  # noqa: BLE001 -- the jobs already went out; this costs re-reads only
        print(f"KNOWN STATE NOT SAVED: {e!r}")
        return False


# Slack under the interval, so a board set to every hour is still due on an
# hourly schedule that fires a minute or two early.
DUE_SLACK_S = 600


def _due(pin: dict, last_polled: str | None, now: datetime | None = None) -> bool:
    """Whether a pin is due this run. every_hours in companies.yml, default
    1. The heavy global boards that change slowly (Apple, Google, Microsoft,
    the non-AWS half of Amazon) are read every four hours instead of every
    hour, which is most of this Lambda's run time and none of what makes the
    board fresh. Unknown or unparseable history counts as due.
    """
    try:
        hours = float(pin.get("every_hours") or 1)
    except (TypeError, ValueError):
        hours = 1.0
    if not last_polled:
        return True
    try:
        last = datetime.fromisoformat(str(last_polled).replace("Z", "+00:00"))
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return (now - last).total_seconds() >= hours * 3600 - DUE_SLACK_S


def _poll_big_tech(sess, ats: str, domain: str, pin: dict, described: set[str],
                   open_ids: set[str] | None = None) -> dict:
    token = pin.get("token")
    kwargs = {"known_ids": described}
    if ats == "checkpoint":
        # Its site shows no posting date, so f_checkpoint dates a role by
        # the run that first sees it, and needs every open id for that,
        # not only the described ones.
        kwargs["open_ids"] = open_ids or set()
        # A company web server behind a firewall that already turns away
        # one user agent, so its 406-role backlog fills over a few runs
        # instead of all at once.
        kwargs["description_budget"] = CHECKPOINT_DESCRIPTIONS_PER_RUN
    elif ats in ("microsoft", "apple"):
        kwargs["detail_budget"] = DETAIL_CALLS_PER_RUN
    else:
        kwargs["description_budget"] = NEW_DESCRIPTIONS_PER_RUN
    try:
        probe._cond.capped = False
        jobs = probe.FETCHERS[ats](sess, token, **kwargs)
        err = None
    except Exception as e:
        jobs, err = None, repr(e)
    if jobs is None:
        # A partial global read returns None (see probe._fetch_all), so the
        # company keeps its listings rather than losing a page's worth.
        return {"domain": domain, "ats": None, "token": None, "job_count": 0, "tried": 1,
                "error": err or f"no complete {ats} read this run", "retryable": True, "jobs": []}
    undescribed = {j.external_id for j in jobs if not j.description}
    jobs = probe._fill_classifications(jobs, domain)
    new = 0
    for j in jobs:
        if j.external_id in undescribed:
            # Skills from the title alone would replace the tags the full
            # text gave this job last time. Empty keeps the stored ones.
            j.skills = []
            continue
        new += 1
        if new > NEW_DESCRIPTIONS_PER_RUN:
            # Over this run's budget. Tags stay (they came from the full
            # text); the text itself waits, so the next run sends it.
            j.description = None
    rows = [asdict(j) for j in jobs]
    del jobs
    return {"domain": domain, "ats": ats, "token": token, "job_count": len(rows), "tried": 1,
            "error": None, "retryable": False, "complete": not probe._cond.capped, "jobs": rows}


def _workday_entries() -> list[dict]:
    """companies.yml's pins first, then workday-tenants.json, one entry
    per tenant and site; a pin wins over a discovered copy of itself."""
    entries = []
    seen = set()
    for domain, pin in probe.PINS.get("workday", {}).items():
        seen.add((pin["tenant"].lower(), pin["site"].lower()))
        entries.append({"domain": domain, **pin})
    if TENANTS_PATH.exists():
        domains = {e["domain"] for e in entries}
        for t in json.loads(TENANTS_PATH.read_text(encoding="utf-8")):
            key = (t["tenant"].lower(), t["site"].lower())
            if key in seen or t.get("domain") in domains:
                continue
            seen.add(key)
            domains.add(t["domain"])
            entries.append(t)
    return entries


def _oracle_boards() -> list[tuple[str, str, dict]]:
    """oracle-boards.json as big-tech entries, minus any board
    companies.yml already pins by domain or token."""
    if not ORACLE_PATH.exists():
        return []
    pins = probe.PINS.get("oracle", {})
    tokens = {str(p.get("token") or "").lower() for p in pins.values()}
    return [("oracle", b["domain"], b) for b in json.loads(ORACLE_PATH.read_text(encoding="utf-8"))
            if b["domain"] not in pins and b["token"].lower() not in tokens]


def _this_run(state: dict, entries: list[dict]) -> list[dict]:
    """The tenants this run reads: every pin, then the rotation's most
    overdue. The pins are companies.yml's hand-verified employers, the
    ones people search for; sorted into the rotation with 3,000
    discovered tenants, NVIDIA waited about 20 hours between reads. An
    unchanged board is one request, so reading them every run is cheap."""
    pins = set(probe.PINS.get("workday", {}))
    return [e for e in entries if e["domain"] in pins] + [e for e in scrape_state.due(state, entries) if e["domain"] not in pins]


def _delivered_under_current_rules(state_row: dict | None) -> bool:
    """Whether a stored fingerprint still stands for jobs that were sent.

    A row written before the current WORKDAY_STATE_VERSION may be one of
    the stranded ones, where the fingerprint was saved and the jobs were
    not. Those are read again once, and record() stamps the current
    version on the way back out, so the next run trusts the fingerprint.
    """
    if not state_row:
        return False
    try:
        return int(state_row.get("version") or 0) >= WORKDAY_STATE_VERSION
    except (TypeError, ValueError):
        return False


def _poll_workday(sess, entry: dict, state_row: dict | None, known_ids: set[str] | None) -> dict:
    """One tenant: page 1 always, the rest only when the board moved.

    The fingerprint (probe.workday_fingerprint: the total and the twenty
    newest ids) stands in for the ETag Workday never sends. Equal to the
    one saved last time, with our own open set on hand to keep, the
    board is reported unchanged: one request, and load_to_sqlite leaves
    its rows alone. Different, or nothing known yet, and every page is
    fetched; the first one is handed over so it is not fetched twice.

    A fingerprint from an older WORKDAY_STATE_VERSION is ignored, so the
    board is walked once after a deploy that bumps it. See that constant.
    """
    tenant, wd, site = entry["tenant"], entry["wd"], entry["site"]
    token = f"{tenant}:{wd}:{site}"
    miss = {"domain": entry["domain"], "ats": None, "token": None, "job_count": 0,
            "tried": 1, "error": "no valid board on re-poll", "retryable": True, "jobs": []}
    # A challenge says nothing about the board, so it is a retryable miss
    # like any failed read: no closures, the tenant stays due.
    challenged = {**miss, "error": "provider_challenge"}
    if probe.workday_challenged():
        return challenged
    try:
        page1 = probe.workday_page1(sess, tenant, wd, site)
        if page1 is None:
            return challenged if probe.workday_challenged() else miss
        fingerprint = probe.workday_fingerprint(page1)
        if (state_row and state_row.get("content_hash") == fingerprint
                and known_ids is not None and _delivered_under_current_rules(state_row)):
            return {"domain": entry["domain"], "ats": "workday", "token": token, "job_count": len(known_ids),
                    "tried": 1, "error": None, "retryable": False, "unchanged": True,
                    "content_hash": fingerprint, "jobs": []}
        probe._cond.capped = False
        jobs = probe.f_workday(sess, tenant, wd, site, israel_facets=entry.get("israel_facets"),
                               known_external_ids=known_ids, page1=page1, describe_budget=WORKDAY_DESCRIBE_PER_TENANT)
    except Exception as e:
        return {**miss, "error": repr(e)}
    if jobs is None:
        return challenged if probe.workday_challenged() else miss
    return {"domain": entry["domain"], "ats": "workday", "token": token, "job_count": len(jobs),
            "tried": 1, "error": None, "retryable": False, "content_hash": fingerprint,
            "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            # Past WORKDAY_MAX_JOBS: the loader closes nothing from this read.
            "complete": not probe._cond.capped,
            "jobs": [asdict(j) for j in probe._fill_classifications(jobs)]}


def lambda_handler(event, context):
    s3 = boto3.client("s3")
    entries = _workday_entries()
    # {"workday_only": true}: a run invoked by hand between the hourly
    # ones, to seed a long tenant list faster. It skips the big-tech
    # reads (the hourly run keeps them) and reserves only what the load
    # needs, so nearly the whole 15 minutes goes to tenants.
    workday_only = bool((event or {}).get("workday_only"))
    reserve_ms = 180_000 if workday_only else WORKDAY_TIME_RESERVE_MS
    big_tech = [] if workday_only else [(ats, domain, pin) for ats in BIG_TECH_ATS for domain, pin in probe.PINS.get(ats, {}).items()] + _oracle_boards()
    if not entries and not big_tech:
        print("no workday tenants or big-tech pins, skipping")
        return {"skipped": True}

    known_ids, described, polled = _load_known(s3)
    not_due = [d for _, d, pin in big_tech if not _due(pin, polled.get(d))]
    if not_due:
        print(f"not due this run (every_hours): {', '.join(sorted(not_due))}")
    # Longest unread first. In a fixed order the same few sites used up the
    # time every run, and the ones after them went unread for weeks.
    # Pins ahead of discovered Oracle boards, so hundreds of those cannot
    # push Google or Microsoft out of a run's time.
    pinned = {d for ats in BIG_TECH_ATS for d in probe.PINS.get(ats, {})}
    big_tech.sort(key=lambda t: (t[1] not in pinned, polled.get(t[1]) or ""))
    print(f"known state: {sum(len(v) for v in known_ids.values())} open jobs across "
          f"{len(known_ids)} companies")

    state, state_etag = scrape_state.load(BUCKET, s3, key=WORKDAY_STATE_KEY)
    due = _this_run(state, entries)
    print(f"{len(due)} of {len(entries)} Workday tenants this run, the {len(probe.PINS.get('workday', {}))} pins first")
    _write_status(s3, "scraping", f"re-checking {len(due)} Workday tenants and {len(big_tech)} big-tech companies")

    sess = probe.session()
    # Every read goes to disk as it lands and comes back one company at a
    # time for the fragment writer. /tmp is 3GB on this Lambda.
    spill = tempfile.TemporaryFile("w+", encoding="utf-8")
    results = []
    reached = 0
    with ThreadPoolExecutor(max_workers=TENANT_WORKERS) as pool:
        pending = set()
        queue = iter(due)
        while True:
            # A window of a few in flight, so stopping at the deadline
            # leaves only what is already running, not a backlog.
            while len(pending) < TENANT_WORKERS:
                if context is not None and context.get_remaining_time_in_millis() < reserve_ms:
                    break
                if probe.workday_challenged():
                    break  # the rest stay due for the next run
                entry = next(queue, None)
                if entry is None:
                    break
                pending.add(pool.submit(_poll_workday, sess, entry, state.get(entry["domain"]), described.get(entry["domain"], set()) if entry["domain"] in known_ids else None))
                reached += 1
            if not pending:
                break
            done = next(as_completed(pending))
            pending.discard(done)
            results.append(_spill(spill, done.result()))
    changed = sum(1 for r in results if r["ats"] and not r.get("unchanged"))
    unchanged = sum(1 for r in results if r.get("unchanged"))
    failed = sum(1 for r in results if not r["ats"])
    print(f"workday: {reached}/{len(due)} due tenants reached, {changed} changed, {unchanged} unchanged, {failed} failed"
          + (f", {len(due) - reached} left for next run" if reached < len(due) else ""))
    # One line a run for the WorkdayChallenged alarm (infra/alarms.tf).
    print(json.dumps({"workday_challenged": sum(1 for r in results if r.get("error") == "provider_challenge")}))
    # Where the tenant results end and the big-tech ones begin. The poll
    # state is keyed on Workday fingerprints, so only this slice belongs
    # in it, the same slice that used to be recorded right here.
    n_tenants = len(results)

    for ats, domain, pin in big_tech:
        if domain in not_due:
            continue
        if context is not None and context.get_remaining_time_in_millis() < BIG_TECH_TIME_RESERVE_MS:
            print(f"{domain}: out of time this run, first in line next run")
            results.append(_spill(spill, {"domain": domain, "ats": None, "token": None, "job_count": 0, "tried": 0,
                                          "error": "out of time this run", "retryable": True, "jobs": []}))
            continue
        r = _poll_big_tech(sess, ats, domain, pin, described.get(domain, set()), known_ids.get(domain))
        print(f"{domain}: {ats} {'%d jobs' % r['job_count'] if r['ats'] else r['error']}")
        results.append(_spill(spill, r))

    hits = [r for r in results if r["ats"]]
    n_jobs = sum(r["job_count"] for r in hits)
    print(f"{len(hits)}/{len(results)} workday and big-tech companies re-verified, {n_jobs} jobs")

    # Delivery comes first, and everything else in this function is
    # downstream of it.
    #
    # The fragment is the only thing here that reaches jobs-read.db,
    # exactly as the fast sweep's does. The partition written further
    # down is this Lambda's own memory, not a delivery mechanism. It
    # stopped being one when delta fragments replaced the partition
    # merge: nothing has merged jobs-partition-*.db into jobs-read.db
    # since. That was found by asking why 700 Workday listings in the
    # served snapshot all carried the previous day's last_seen while this
    # Lambda ran every 30 minutes without an error.
    _write_status(s3, "loading", f"delivering {n_jobs} Workday and big-tech jobs")
    with spill:
        fragments = put_fragment(BUCKET, _replay(spill))
    print(f"delta fragments: {len(fragments)} written"
          if fragments else "delta fragments: (nothing to apply, none written)")

    # Only now may a fingerprint be remembered, because remembering one
    # is a promise that the jobs behind it went out. This used to run
    # before put_fragment, so any run that died in between told the next
    # run "already read, nothing new" about tenants jobs-read.db had
    # never seen. 1,614 of 2,800 tenants were sitting in that hole on
    # 2026-09-22, holding about 372,000 jobs, and nothing in the pipeline
    # could ever ask for them again. Now a run that dies before delivery
    # loses only its scheduling, and every tenant it touched is still due
    # next run. Re-delivery is an upsert, so doing it twice is free.
    counts = scrape_state.record(state, results[:n_tenants], version=WORKDAY_STATE_VERSION)
    saved = scrape_state.save(BUCKET, s3, state, state_etag, key=WORKDAY_STATE_KEY)
    print(f"poll state {'saved' if saved else 'NOT saved'}: {counts}")

    # Same order as the poll state, for the same reason: remembering a
    # read promises its jobs went out.
    _remember(known_ids, described, polled, results, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    known_saved = _save_known(s3, known_ids, described, polled)

    _write_status(s3, "idle", f"last run: {len(hits)}/{len(results)} Workday and big-tech companies, "
                              f"{n_jobs} jobs" + ("" if known_saved else " (known state not saved)"))
    return {"hits": len(hits), "jobs": n_jobs, "fragments": len(fragments),
            "state_saved": saved, "known_saved": known_saved}
