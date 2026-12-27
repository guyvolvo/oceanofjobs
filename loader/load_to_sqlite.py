#!/usr/bin/env python3
"""
Build/refresh jobs.db from probe.py's resolved.json (and, optionally, the
best-effort deep-scraper's results), then optionally push it to S3.

This is an UPSERT against the existing jobs.db, not a wipe-and-reload.
That's what lets first_seen/last_seen/closed_at survive across runs.

Usage:
    # local only, for testing
    python load_to_sqlite.py --resolved ../resolved.json --out jobs.db

    # with the best-effort scraper's output layered in
    python load_to_sqlite.py --resolved ../resolved.json --deep deep.json --out jobs.db

    # pull current jobs.db from S3 first (true incremental upsert), then push back
    python load_to_sqlite.py --resolved ../resolved.json --out jobs.db \\
        --bucket iljobs-data --key jobs.db

Dependencies: none beyond stdlib for local use. boto3 only if --bucket is given.
"""

import time as _time

_STARTED = _time.monotonic()  # before the imports: their cost is part of every apply

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from descriptions import description_sha, get_one, put_many

_s3_client = None


def _s3_reader():
    """One S3 client for the description reads a metadata change needs,
    made on first use so a run that needs none never pays for it."""
    global _s3_client
    if _s3_client is None:
        import boto3
        _s3_client = boto3.client("s3")
    return _s3_client
from localtime import israel_local_to_utc

# countries.py is one definition shared by the tagger, the loader and the
# API, so this file has to find it in two different layouts.
#
# In the repo it sits at api/, a sibling of this file's parent. In a
# Lambda package it is copied flat to the package root, and the merge
# runs this file as a SUBPROCESS, so sys.path[0] is loader/ and the root
# is not on the path at all. Inserting only the api/ guess found nothing
# there: the import raised, the loader exited 1, and the merge stopped
# publishing every five minutes while the scrape side kept writing
# fragments in front of it. The board's data froze for forty minutes and
# the only visible symptom was an empty filter dropdown.
#
# Checking for the file rather than guessing a layout, so adding a third
# one later fails loudly here instead of at import.
_LOADER_DIR = Path(__file__).resolve().parent
for _candidate in (_LOADER_DIR.parent / "api", _LOADER_DIR.parent, _LOADER_DIR):
    if (_candidate / "countries.py").exists():
        sys.path.insert(0, str(_candidate))
        break
from countries import city_string, country_string  # noqa: E402
from role_class import TECH_COMPANY_MIN_SOFTWARE_ROLES, classify_role  # noqa: E402
from same_company import SAME_COMPANY  # noqa: E402

SCHEMA_PATH = Path(__file__).parent.parent / "db" / "schema.sql"

# Stamped via PRAGMA user_version on every DB this loader writes (see
# open_db). Partition & Merge's own merge step (loader/merge_partitions.py)
# reads this back before touching a partition file's rows -- a mismatch
# means that partition was written by a loader version whose schema this
# merge code doesn't know how to trust (a column added/renamed/dropped
# since), and the safe move is to skip that one partition and alert, not
# crash the whole merge or silently merge mismatched rows. Bump this any
# time schema.sql or _NEW_COLUMNS changes in a way old readers couldn't
# handle.
SCHEMA_VERSION = 1

# Where description blobs go (loader/descriptions.py). Read from the
# environment rather than passed as a flag so every existing caller of
# this script picks it up without a signature change; unset simply means
# no blobs are written and the description column remains the only copy,
# which is exactly the pre-existing behaviour.
DESCRIPTIONS_BUCKET = os.environ.get("DATA_BUCKET")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def http_url(url) -> str | None:
    """The apply link, or None unless it is http(s). A scraped page picks
    it, and a javascript: or data: link would run on this site's pages."""
    return url if isinstance(url, str) and url[:8].lower().startswith(("http://", "https://")) else None


def job_id(domain: str, ats: str, external_id: str | None, url: str | None, title: str) -> str:
    """Stable id for a job row. Prefers external_id (ATS-assigned) over url
    (can pick up tracking params) over title (last resort).
    """
    key = f"{domain}|{ats}|{external_id or url or title}"
    return hashlib.md5(key.encode("utf-8")).hexdigest()[:16]


# The exact text schema.sql uses, so the fallback strips precisely this
# and nothing else.
FTS_DELETE_OPTION = ",\n    contentless_delete=1"


def _create_schema(conn: sqlite3.Connection, sql: str) -> None:
    """Apply schema.sql, degrading the FTS table on an older SQLite.

    contentless_delete=1 needs 3.43+. Rather than hard-fail the whole
    pipeline on a runtime that predates it, fall back to a plain
    contentless table; index_description detects which one it got.
    """
    try:
        conn.executescript(sql)
    except sqlite3.OperationalError as e:
        if "contentless_delete" not in str(e):
            raise
        print(f"sqlite {sqlite3.sqlite_version} lacks contentless_delete, "
              f"falling back to a plain contentless index", file=sys.stderr)
        conn.executescript(sql.replace(FTS_DELETE_OPTION, ""))


def _retired_indexes(conn: sqlite3.Connection) -> list[str]:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'retired_indexes'").fetchone()
    except sqlite3.Error:
        return []   # a fresh file: no meta table yet, nothing retired
    return [n for n in (row[0] if row else "").split(",") if n]


def _fts_retired(conn: sqlite3.Connection) -> bool:
    """Whether this file has given up on carrying a search index.

    Set by retire_fts() and never unset except by a run that builds a
    complete index (loader/fts_full.py). It exists because the index
    cannot half-exist usefully: schema.sql creates jobs_fts on every
    open, so dropping the table put it straight back, empty, and
    index_description refilled it with only the listings that changed
    since. Measured on the live snapshot 2026-09-23, a day after the
    drop: 234MB of index over 130,740 of 1,007,133 rows, 13% of the
    board, growing about 20MB an hour toward the 2.4GB that stopped
    api/db.py pulling the file inside API Gateway's 29 seconds.

    api/job_filters.has_fts_index() refuses an index that is not marked
    complete, so the API degrades to title, company, location and
    department rather than searching a thirteenth of the corpus and
    reporting it as the whole.
    """
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'fts_retired'").fetchone()
    except sqlite3.Error:
        return False
    return bool(row) and row[0] == "1"


def retire_fts(conn: sqlite3.Connection) -> int:
    """Drop the search index and mark the file so it stays dropped.

    Returns the pages the drop released, counted on the freelist rather
    than on page_count: DROP TABLE hands its pages back to the file's
    own free list and the file does not get smaller, so page_count is
    unchanged and only a VACUUM turns those pages into disk space. The
    caller decides whether to pay for one, since it rewrites the whole
    file.
    """
    before = conn.execute("PRAGMA freelist_count").fetchone()[0]
    conn.execute("DROP TABLE IF EXISTS jobs_fts")
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('fts_retired', '1')"
        " ON CONFLICT(key) DO UPDATE SET value = '1'"
    )
    conn.execute("DELETE FROM meta WHERE key = 'fts_complete'")
    return conn.execute("PRAGMA freelist_count").fetchone()[0] - before


def open_db(path: Path) -> sqlite3.Connection:
    # 60s, not the 5s default. On the box the file is shared with the
    # API's readers and with Litestream, whose RESTART checkpoint holds
    # the write lock while it waits for a long read to finish; the first
    # such wait cost two applies to "database is locked" at the very
    # first PRAGMA. On Lambda nothing else has the file open and this
    # never waits.
    conn = sqlite3.connect(path, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # Cap the WAL where the file is in WAL mode at all, which is the box
    # and not Lambda (a /tmp snapshot is journal_mode=delete). It is a
    # per-connection setting, not a property of the file, so it has to
    # be set on every connection that might checkpoint rather than once.
    # Left uncapped the WAL reached 839MB beside a 2.3GB database,
    # because a checkpoint only truncates down to this limit and the
    # default is no limit at all.
    conn.execute("PRAGMA journal_size_limit = 67108864")
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    for name in _retired_indexes(conn):
        # See RETIRED_INDEXES. The schema's CREATE INDEX IF NOT EXISTS
        # would rebuild each one on every open, five seconds apiece.
        schema = re.sub(rf"CREATE INDEX IF NOT EXISTS {name} ON [^;]+;", "", schema)
    if _fts_retired(conn):
        # Likewise, and this one is why _fts_retired exists at all: the
        # IF NOT EXISTS made dropping the table a no-op that lasted
        # until the next open.
        schema = re.sub(r"CREATE VIRTUAL TABLE IF NOT EXISTS jobs_fts [^;]+;", "", schema)
    _create_schema(conn, schema)
    _migrate(conn)
    # See SCHEMA_VERSION's own comment. Stamped unconditionally on every
    # open, not just a fresh DB, so an existing jobs.db built before this
    # existed picks up the current version the next time anything writes
    # to it -- there's no meaningful "old" version to preserve, only "not
    # stamped yet."
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return conn


# One-off column additions for a jobs.db predating these columns --
# schema.sql's CREATE TABLE IF NOT EXISTS is a no-op against an
# already-existing table. Checked via table_info rather than try/except
# on ALTER TABLE, since SQLite has no ADD COLUMN IF NOT EXISTS.
#
# Reported live last time (description_snippet): api/handler.py reads
# jobs.db directly and doesn't go through this function at all, so
# deploying an API change that SELECTs a column only this migration adds
# broke every /api/jobs call until jobs.db in S3 was migrated by hand.
# Apply this migration to the live S3 file BEFORE deploying the API
# change next time, not after.
_NEW_COLUMNS = {
    "description_sha": "TEXT",
    "skills": "TEXT",
    "country": "TEXT",
    "city": "TEXT",
    "salary_text": "TEXT",
    "salary_is_estimate": "INTEGER NOT NULL DEFAULT 0",
    "salary_source": "TEXT",
    # salary_text as two numbers, for the board's salary filter. Derived
    # after the load by derive_salary_ranges, not through the upsert.
    "salary_min_ils": "INTEGER",
    "salary_max_ils": "INTEGER",
    # The tech-role verdict (api/role_class.py): tech, adjacent, non-tech
    # or unknown, its score, and the evidence it rests on. Filled by
    # classify_roles after every load, for rows still NULL.
    "role_class": "TEXT",
    "role_score": "REAL",
    "role_evidence": "TEXT",
    # The category (api/job_filters.CATEGORIES), stored rather than
    # computed per row at query time. Empty string means the rules
    # matched nothing; NULL means not classified yet. Filled by
    # classify_categories after every load, same shape as role_class.
    # Measured before it existed: department=Security was a 33 second
    # query on 846k rows, a regex in Python for every one of them.
    "category": "TEXT",
    # When this listing, the same ATS id, was last observed again after
    # being missing from our reads of the employer's board for at least two
    # days. That is what we saw, not why: the employer may have reposted
    # it, but a board that failed or read incompletely for two days looks
    # the same. NULL: no such absence seen since first_seen, or since
    # 2026-10-19, when this started being recorded. Two days keeps out the
    # common case, one bad read closing listings and the next restoring
    # them. A new id for the same role is a new listing, never a return:
    # nothing here guesses from titles or from an old first_seen.
    "reopened_at": "TEXT",
    # A Workday repost (_WORKDAY_REPOST) replaces posted_at, so the date
    # it replaced is kept here the first time, and every repost counts.
    # How long a job has really been open, for the ghost job score. NULL
    # until a job's first repost; recorded since 2026-10-23, and the
    # reposts let through from 09:16 that day lost their old date.
    "first_posted_at": "TEXT",
    "reposts": "INTEGER",
    # When a complete read of its board first came back without this open
    # job, and how many complete reads in a row have since. NULL/0 while it
    # keeps being seen. See close_missing_jobs.
    "missing_since": "TEXT",
    "missing_reads": "INTEGER",
}


# Same idea as _NEW_COLUMNS above, for the companies table. Kept
# separate rather than folded in because the two tables' migrations have
# nothing to do with each other and a single dict would have to carry the
# table name on every entry.
_NEW_COMPANY_COLUMNS = {
    "company_name": "TEXT",
    "domain_verified": "INTEGER",
    # Resolved once at discovery time by company_logo.py, rather than
    # guessed in every visitor's browser on every page view. logo_source
    # is which tier answered (ats, site, google, none), which is the only
    # way to tell a company that genuinely has no logo from one we simply
    # haven't looked up yet.
    "logo_url": "TEXT",
    "logo_source": "TEXT",
    # When the board entry last applied was polled (probe.py observed_at).
    # No longer written: board_observed keeps it per board. Kept for the
    # one-time copy into that table.
    "observed_at": "TEXT",
}


def _migrate(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
    for name, coltype in _NEW_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {coltype}")
    existing_companies = {row["name"] for row in conn.execute("PRAGMA table_info(companies)")}
    for name, coltype in _NEW_COMPANY_COLUMNS.items():
        if name not in existing_companies:
            conn.execute(f"ALTER TABLE companies ADD COLUMN {name} {coltype}")
    # When each board last applied was polled. Per (domain, ats), not per
    # company: a company on two ATSs is polled by two sweeps, and one
    # board's newer poll must not make the other board's read look stale.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'board_observed'").fetchone():
        conn.execute("CREATE TABLE board_observed (domain TEXT NOT NULL, ats TEXT NOT NULL, observed_at TEXT NOT NULL,"
                     " PRIMARY KEY (domain, ats)) WITHOUT ROWID")
        conn.execute("INSERT INTO board_observed SELECT domain, COALESCE(ats, ''), observed_at FROM companies WHERE observed_at IS NOT NULL")
    # Data, not schema. RedMatch activation times were stored as they
    # came, Israel's clock with no offset, until 2026-09-20; the probe
    # converts them now, but a board whose listings have not changed is
    # never re-read (the change hash covers ids, titles, places and
    # urls, not dates), so the rows it already wrote would have kept
    # sorting three hours ahead of the truth. Cheap on every run: the
    # query matches nothing once they are converted.
    # A one-off repair, recorded as done: probe.py converts RedMatch's
    # local times as it scrapes, so new rows never need it, and the query
    # has no index to use. It scanned the whole table on every open, 40
    # of every apply's seconds on the box (2026-10-02), to find nothing.
    try:
        done = conn.execute("SELECT 1 FROM meta WHERE key = 'redmatch_utc'").fetchone()
    except sqlite3.Error:
        done = None  # a file without a meta table yet
    if done:
        return
    bare = conn.execute(
        "SELECT id, posted_at FROM jobs WHERE ats = 'redmatch' AND posted_at IS NOT NULL"
        " AND posted_at NOT LIKE '%+%' AND posted_at NOT LIKE '%Z'"
    ).fetchall()
    for row in bare:
        fixed = israel_local_to_utc(row["posted_at"])
        if fixed != row["posted_at"]:
            conn.execute("UPDATE jobs SET posted_at = ? WHERE id = ?", (fixed, row["id"]))
    if bare:
        print(f"converted {len(bare)} bare RedMatch activation times to UTC", file=sys.stderr)
    try:
        conn.execute("INSERT INTO meta (key, value) VALUES ('redmatch_utc', '1')"
                     " ON CONFLICT(key) DO UPDATE SET value = '1'")
    except sqlite3.Error:
        pass


def _fts_supports_rowid_delete(conn: sqlite3.Connection) -> bool:
    """Whether jobs_fts can drop a row by rowid alone.

    True on SQLite 3.43+ where the table was created with
    contentless_delete=1. Probed once per connection against a rowid that
    cannot exist, so it costs nothing and changes nothing either way.
    """
    # Read the table's own definition rather than probing behaviour. A
    # DELETE against a rowid that matches nothing succeeds on a plain
    # contentless table too, so probing reports support that isn't there
    # and only fails once a row genuinely needs removing, which is the
    # worst possible moment to find out.
    # In whichever schema holds the index: main, or the attached search
    # file on the box (job_filters.attach_fts). Read from main alone after
    # the split, this answered False, index_description skipped the delete
    # and inserted a rowid that was already there.
    try:
        from job_filters import fts_schema
        row = conn.execute(
            f"SELECT sql FROM {fts_schema(conn)}.sqlite_master WHERE type = 'table' AND name = 'jobs_fts'"
        ).fetchone()
    except sqlite3.Error:
        return False
    return bool(row) and "contentless_delete" in (row[0] or "")


def fts_columns(conn: sqlite3.Connection) -> list[str]:
    try:
        return [r[1] for r in conn.execute("PRAGMA table_info(jobs_fts)")]
    except sqlite3.Error:
        return []


def index_description(conn: sqlite3.Connection, jid: str, new_text: str, old_text: str | None,
                      rowid_delete: bool, columns: list[str] | None = None) -> None:
    """Keep this job's row in the full-text index current.

    Two ways to retire the previous entry, and the first is much better.
    With contentless_delete=1 the row goes by rowid, which works even
    though the snapshot no longer stores the text. Without it, FTS5 needs
    the exact string it originally indexed handed back, so the caller has
    to capture the description BEFORE upsert_job overwrites the column,
    and a snapshot that dropped the column cannot delete at all: the
    stale terms would linger and the job would stay matchable by text it
    no longer contains.

    Passing the wrong text to the text-based delete does not error, it
    corrupts the index and surfaces later as "database disk image is
    malformed".
    """
    row = conn.execute("SELECT rowid FROM jobs WHERE id = ?", (jid,)).fetchone()
    if row is None:
        return
    rowid = row["rowid"]
    if rowid_delete:
        conn.execute("DELETE FROM jobs_fts WHERE rowid = ?", (rowid,))
    elif old_text:
        conn.execute("INSERT INTO jobs_fts(jobs_fts, rowid, description) VALUES('delete', ?, ?)",
                     (rowid, old_text))
    if columns and "title" in columns:
        # The five-column index (loader/fts_full.py): the row's own
        # metadata goes in beside the text, so one MATCH answers the
        # whole search and "rust" stops meaning Trustly.
        meta = conn.execute(
            "SELECT title, company_domain, location, department FROM jobs WHERE rowid = ?", (rowid,)
        ).fetchone()
        conn.execute(
            "INSERT INTO jobs_fts(rowid, title, company_domain, location, department, description)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (rowid, meta["title"], meta["company_domain"], meta["location"], meta["department"], new_text or ""),
        )
        return
    conn.execute("INSERT INTO jobs_fts(rowid, description) VALUES (?, ?)", (rowid, new_text))


def iter_resolved(path: Path):
    """probe.py's results one board at a time, whichever way they were
    written: --out's one JSON object per line, or --json's single array.

    The discovery sweep's array reached 1.5GB (2026-09-30, 24,677 boards,
    357,758 jobs with their descriptions), and json.load of it peaked at
    8.7GB. Three steps loaded it whole, the loader with a database on top,
    and from 2026-10-01 every nightly run finished its four hours of
    probing and then died reading the result. Line by line, the most this
    holds is the largest single board (SpaceX, about 16MB).
    """
    with open(path, encoding="utf-8") as fh:
        head = fh.read(1)
        while head and head.isspace():
            head = fh.read(1)
        if head == "[":
            fh.seek(0)
            yield from json.load(fh)
            return
        fh.seek(0)
        for line in fh:
            if line.strip():
                yield json.loads(line)


# How recently a Comeet board must have been read for a job first seen on
# it to count as just posted (see already_tracked in load_resolved).
TRACKED_WITHIN = timedelta(days=2)


def load_resolved(conn: sqlite3.Connection, resolved_path: Path,
                  drop_description: bool = False, listed: set[str] | None = None) -> set[str]:
    """Upsert probe.py's --json output. Every company in this file was
    re-checked THIS run, so companies/jobs not mentioned for a given
    domain but present in the DB from a prior run are fair game to close
    (see close_missing_jobs below), but only for domains that actually
    appear here with ats set. A domain that flips to MISS this run is left
    alone entirely: we have no fresh evidence either way, so touching its
    existing jobs would manufacture a false "closed" signal from what
    might just be a transient probe failure.

    A third answer, "unchanged", is handled before any of that: see the
    branch at the top of the loop. It means the board was checked and
    provably hasn't moved, so its jobs are deliberately absent from the
    payload rather than genuinely gone.

    Returns every domain this run covered, hit or miss -- --prune-stale's
    "is this domain still tracked at all" check (see prune_stale_companies).
    `listed`, if given, gets only the domains whose jobs were applied.
    """
    data = iter_resolved(resolved_path)
    covered: set[str] = set()
    ts = now_iso()
    seen_ids_by_domain: dict[tuple[str, str], set[str]] = {}  # (domain, ats) -> ids
    # Boards whose read stopped at a cap (probe.py's Resolution.complete):
    # what they did see counts, what they didn't proves nothing.
    incomplete: set[tuple[str, str]] = set()
    # (job_id, description) for descriptions genuinely new or changed
    # this run. Uploaded once after the transaction rather than inline
    # per job: an S3 round trip inside the row loop would dominate the
    # load, and most loads have nothing here at all.
    changed_descriptions: list[tuple[str, str]] = []
    # Probed once here rather than per job: which delete strategy the FTS
    # table supports is a property of the file, not of a row.
    rowid_delete = _fts_supports_rowid_delete(conn)
    fts_cols = fts_columns(conn)
    fts_full = "title" in fts_cols
    # Why rows were re-indexed this run, printed at the end. The first
    # profiled apply on the box spent 130s in 9,069 S3 calls, and this
    # is what says which path asked for them.
    reindex_why = {"text": 0, "new": 0, "meta": 0, "blob_reads": 0}
    meta_before: dict[str, tuple] = {}
    # Unchanged listings whose last_seen is worth moving. See LAST_SEEN_EVERY_S.
    seen_again: list[tuple[str, str]] = []
    last_seen_floor = datetime.fromtimestamp(time.time() - LAST_SEEN_EVERY_S, timezone.utc).isoformat(timespec="seconds")
    # Before the loop, and whether or not this payload mentions them: a
    # duplicate that stopped being polled would otherwise keep its open
    # jobs forever, since only a --batch run ever prunes.
    _demote_same_company(conn, ts)

    for r in data:
        domain = r["domain"]
        covered.add(domain)
        adopted_from: str | None = None
        ats = r.get("ats")
        token = r.get("token")

        # One company already on the board under another domain, on a
        # different ATS (see api/same_company.py). Skipped outright, even
        # when "unchanged": either branch below would write its ats back
        # and put it straight into known.json again.
        if domain in SAME_COMPANY:
            continue

        # Apply order is fragment-key order, which is the time a fragment
        # was written, not when its board was polled. A sweep killed after
        # a hang writes its old poll after a newer one; applied, that old
        # board would close the newer jobs and reopen closed ones, and the
        # 304s that follow would keep it so. Skip anything older than what
        # was applied. Entries without a stamp (older producers) apply as before.
        polled = r.get("observed_at")
        if polled:
            polled_key = (domain, ats or "")
            row = conn.execute("SELECT observed_at FROM board_observed WHERE domain = ? AND ats = ?", polled_key).fetchone()
            if row and row[0] > polled:
                continue  # still covered: the company is tracked, only this entry is stale
            conn.execute("INSERT INTO board_observed VALUES (?, ?, ?)"
                         " ON CONFLICT(domain, ats) DO UPDATE SET observed_at = excluded.observed_at", (*polled_key, polled))

        # "unchanged": probe.py's conditional re-poll got a 304 (or the
        # normalized content hash matched), so it deliberately did NOT
        # fetch this board's jobs. That is NOT the same as a board that
        # came back empty, and conflating the two destroys live data:
        # falling through with jobs == [] puts this domain into
        # seen_ids_by_domain with an empty set, and close_missing_jobs
        # then marks every open listing at this company closed. On a
        # shard where most companies legitimately answer 304 -- which is
        # the normal case, ~88% of tracked companies are on ATSes that
        # support conditional GET -- that closes most of the board every
        # cycle. tests/test_unchanged_state.py fails loudly without this
        # branch; it was written before it and did exactly that.
        #
        # Only tried/error/last_checked move. ats, token, confidence and
        # job_count all keep whatever they already had, job_count
        # especially: this run genuinely doesn't know it, and the normal
        # upsert below would write this payload's 0 over the real number.
        # last_checked still advances, because the board really was
        # checked -- freshness and the merge's own last_checked-based
        # conflict resolution both depend on that being honest.
        if r.get("unchanged"):
            conn.execute(
                """
                INSERT INTO companies (domain, ats, token, confidence, job_count, tried, error, first_seen, last_checked)
                VALUES (?, ?, ?, 'verified', ?, ?, NULL, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    tried = excluded.tried,
                    error = NULL,
                    last_checked = excluded.last_checked
                """,
                (domain, ats, token, r.get("job_count", 0), r.get("tried", 0), ts, ts),
            )
            continue

        # Reported live, repeatedly, and NOT fixed by removing the loser
        # domain from domains.txt alone (Cato: cato.networks and
        # catonetworks.com both resolved to greenhouse:catonetworks --
        # the exact same board, fetched and stored twice under two
        # different company_domain values, so every job on it appeared
        # "duplicated"). That's a company-identity collision, not a job
        # upsert bug -- job_id() is keyed on (domain, ats, external_id),
        # so two domains sharing one real board were always going to
        # produce two distinct ids for what's the same posting. The
        # general, not-hardcoded-to-Cato fix: if some OTHER domain
        # already owns this exact (ats, token) pair, this domain is an
        # alias of it, not a second real company -- demote it to a
        # miss-like state and close out whatever jobs it previously
        # accumulated under its own name, rather than upserting a
        # second copy of the same board every single run. Whichever
        # domain the DB already recognizes as the resolved owner wins
        # (stability across runs); if neither is resolved yet, the
        # alphabetically-first domain wins -- arbitrary, but
        # deterministic, so which one "wins" doesn't flap run to run.
        #
        # One exception, and it outranks both: a domain that is nothing
        # but the board token with a TLD on it loses to one that is not.
        # discover_companies.py guesses "{token}.com" when it cannot read
        # a real domain off the board, and the guess is a legal-entity
        # suffix as often as a company: tenableinc.com, atbayjobs.com,
        # tipaltisolutions.com, wix2.com. Those resolved first, so under
        # the rule above the real domain arriving later (tenable.com, from
        # a companies.yml pin) was the one demoted, and the board kept
        # showing a company nobody could look up. The guess-shaped one
        # yields whenever it meets a real name, whichever came first.
        if ats and token:
            # An exact match only. Tokens that differ in case or spelling may
            # still be one board (wix.com as "Wix2", wix2.com as "wix2"), but
            # that is for scripts/audit_duplicate_boards.py to report and a
            # person to confirm in api/same_company.py, not for this to act on.
            other = conn.execute(
                "SELECT domain FROM companies WHERE ats = ? AND token = ? AND domain != ?",
                (ats, token, domain),
            ).fetchone()
            if other:
                this_guessed = _is_token_domain(domain, token)
                other_guessed = _is_token_domain(other["domain"], token)
                if this_guessed != other_guessed:
                    other_wins = this_guessed
                else:
                    other_wins = bool(
                        conn.execute(
                            "SELECT 1 FROM companies WHERE domain = ? AND ats IS NOT NULL", (other["domain"],)
                        ).fetchone()
                    ) or other["domain"] < domain
                if other_wins:
                    _demote_alias(conn, domain, other["domain"], ats, token, ts)
                    continue
                # This domain is the one to keep, so demote the other one.
                # Its jobs are the same postings this run is about to
                # insert under a new id; adopted_from remembers where to
                # copy their real ages from once they are in.
                _demote_alias(conn, other["domain"], domain, ats, token, ts)
                adopted_from = other["domain"]

        # Snapshot BEFORE this run's own companies upsert below overwrites
        # it -- a company already resolved to COMEET on a prior run vs.
        # one landing on comeet for the very first time this run needs
        # different treatment for Comeet's unreliable time_updated, see
        # upsert_job's own comment. Specifically ats = 'comeet', not just
        # "ats IS NOT NULL" -- reported live (gloat.com): a domain that
        # had been resolving to something else (or nothing) every prior
        # run and only reached its real Comeet board today read as
        # "already tracked" under the old NOT-NULL check, so its 5
        # genuinely different real time_updated values (spread across
        # three separate days, confirmed against Comeet's own API) all
        # got overwritten with this run's own capture time instead --
        # the exact "brand new company's backlog reads as all 1-minute-
        # old" bug this check exists to prevent, just reached a different
        # way than the original Dream Security case.
        #
        # And polled recently. A board nobody read for weeks is as unknown
        # as a new one: on 2026-11-04, 242 Comeet companies that had fallen
        # out of known.json since September came back and 2,629 old jobs
        # all read "posted 6m ago".
        already_tracked = bool(
            conn.execute(
                "SELECT 1 FROM companies WHERE domain = ? AND ats = 'comeet' AND last_checked >= ?",
                (domain, (datetime.fromisoformat(ts) - TRACKED_WITHIN).isoformat(timespec="seconds")),
            ).fetchone()
        )
        # jsonld is probe.py's own best-effort tier (schema.org JobPosting
        # scraped off the company's careers page, no live API to verify
        # against, see f_embed_scrape's docstring), so it carries the
        # same lower confidence here as the separate --deep scraper output
        # does in load_deep() below. Every other ats value, including the
        # newer workday and personio ones, is a live API response and is
        # 'verified' same as always.
        confidence = None if not ats else ("best_effort" if ats == "jsonld" else "verified")

        # ats=None with retryable=True is an inconclusive result (a
        # --known re-poll of an already-resolved board failing, e.g. a
        # timeout), not the same as a confirmed MISS (--batch discovery
        # genuinely finding no valid ATS, ats=None with retryable=False).
        # The class-level docstring above already promises a MISS leaves
        # this domain "alone entirely," but only the jobs-closing skip
        # below actually did that. This upsert ran unconditionally and
        # wiped a previously-confirmed ats/confidence back to NULL on
        # nothing more than a transient failure. Only tried/error update
        # here; ats/token/confidence/job_count keep whatever they already
        # were (NULL if this is a genuinely new, never-resolved domain).
        # last_checked keeps it too: it means the last good read, and the
        # freshness checks and TRACKED_WITHIN need a failing board to
        # keep looking stale (issue #116).
        #
        # Reported live: retryable used to be inferred from error's mere
        # presence, but resolve()'s own genuine "searched everything, no
        # match" result also sets error (to explain the MISS, not to flag
        # it as transient) -- so a real, confident correction (a company
        # wrongly resolved once, correctly returning no match on a later
        # run, e.g. after a false-positive fix) was being silently
        # swallowed here forever instead of ever landing. probe.py now
        # sets this field explicitly instead of leaving it to be inferred.
        inconclusive = ats is None and r.get("retryable")
        if inconclusive:
            conn.execute(
                """
                INSERT INTO companies (domain, ats, token, confidence, job_count, tried, error, first_seen, last_checked)
                VALUES (?, NULL, NULL, NULL, 0, ?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    tried = excluded.tried,
                    error = excluded.error
                """,
                (domain, r.get("tried", 0), r.get("error"), ts, ts),
            )
        else:
            conn.execute(
                """
                INSERT INTO companies (domain, ats, token, confidence, job_count, tried, error,
                                       first_seen, last_checked, logo_url, logo_source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    ats = excluded.ats,
                    token = excluded.token,
                    confidence = excluded.confidence,
                    job_count = excluded.job_count,
                    tried = excluded.tried,
                    error = excluded.error,
                    last_checked = excluded.last_checked,
                    -- Only a run that actually looked keeps its answer.
                    -- The fast poll doesn't resolve logos, so without
                    -- this every five-minute sweep would wipe what the
                    -- nightly discover pass found.
                    logo_url = COALESCE(excluded.logo_url, companies.logo_url),
                    logo_source = COALESCE(excluded.logo_source, companies.logo_source)
                """,
                (domain, ats, r.get("token"), confidence,
                 r.get("job_count", 0), r.get("tried", 0), r.get("error"), ts, ts,
                 r.get("logo_url"), r.get("logo_source")),
            )

        if not ats:
            continue  # MISS (or inconclusive) this run: don't touch this domain's existing jobs
        if listed is not None:
            listed.add(domain)

        ids = set()
        boards = {ats}
        for j in r.get("jobs") or []:
            jid = job_id(domain, j.get("ats") or ats, j.get("external_id"), j.get("url"), j.get("title") or "")
            ids.add(jid)
            boards.add(j.get("ats") or ats)
            job_confidence = "best_effort" if j.get("ats") == "jsonld" else "verified"
            # Compared against the stored hash before the upsert
            # overwrites it. An empty description means "this poll didn't
            # fetch one" rather than "there isn't one" (see upsert_job's
            # own CASE on description), so it never queues an upload and
            # never clears an existing blob.
            desc = j.get("description")
            prior_desc = None
            reindex = False
            row = conn.execute(f"SELECT {_STORED_COLUMNS} FROM jobs WHERE id = ?", (jid,)).fetchone()
            if desc:
                sha = description_sha(desc)
                # Captured before the upsert below overwrites it: the FTS
                # delete needs the exact text that was indexed.
                prior_desc = row["description"] if row else None
                if row is None or row["description_sha"] != sha:
                    changed_descriptions.append((jid, desc))
                    reindex = True
                j["description_sha"] = sha
            if would_not_change(row, j, ts, already_tracked):
                # 96% of the listings a fragment carries (2026-10-21): the
                # sweep sends a whole board when any one listing on it
                # moves. The upsert rewrote each of them anyway, and every
                # index holding a column it sets (closed_at among them, so
                # every partial index on the box) took a delete and an
                # insert per row. last_seen is all that is left to record,
                # and no index holds it.
                if (row["last_seen"] or "") < last_seen_floor:
                    seen_again.append((ts, jid))
                continue
            upsert_job(conn, jid, domain, j, confidence=job_confidence, ts=ts, already_tracked_company=already_tracked)
            if reindex and fts_cols:
                reindex_why["text"] += 1
                index_description(conn, jid, desc, prior_desc, rowid_delete, fts_cols)
            elif fts_full and row is None:
                # First sight of a listing that carried no text: indexed
                # on its metadata alone.
                reindex_why["new"] += 1
                index_description(conn, jid, "", None, rowid_delete, fts_cols)
            elif fts_full and jid not in meta_before:
                # The index carries title, location and department too,
                # so a change to any of them re-indexes the row. Decided
                # once per listing at the end of the run, against what is
                # stored then, not here after each upsert: a Workable
                # posting open in five cities arrives as five entries
                # sharing one id, each overwriting the location, and
                # judged per entry that read as five changes on every
                # single apply (1,347 rows and as many S3 reads, measured
                # on a pass that changed nothing).
                meta_before[jid] = (row["title"], row["location"], row["department"])
        # Per board, not per domain: a read of one ATS says nothing about a
        # company's jobs on another. Keyed by domain alone, every complete
        # read of Accenture's 16-job Pinpoint board ran the clock on its
        # Workday jobs past the 2,000 listing limit, and 976 live ones
        # closed in an hour on 2026-11-05 (28 companies post on two ATSs).
        # Two reads of one board in a run add up rather than replace.
        for board in boards:
            seen_ids_by_domain.setdefault((domain, board), set()).update(ids)
            if r.get("complete") is False:
                incomplete.add((domain, board))
        if adopted_from:
            _adopt_job_ages(conn, domain, adopted_from)

    conn.executemany("UPDATE jobs SET last_seen = ? WHERE id = ?", seen_again)
    close_missing_jobs(conn, seen_ids_by_domain, ts, incomplete)

    if meta_before:
        changed = []
        for jid, before in meta_before.items():
            after = conn.execute(
                "SELECT title, location, department FROM jobs WHERE id = ?", (jid,)
            ).fetchone()
            if after is not None and tuple(after) != before:
                changed.append(jid)
        reindex_why["meta"] = len(changed)
        if changed:
            # The text lives in S3 and only S3 (descriptions.py), so a
            # metadata change on a listing whose text did not change has
            # to read it back to rebuild the row. Concurrently: each read
            # is a round trip and there can be hundreds.
            reindex_why["blob_reads"] = len(changed)
            texts: dict[str, str | None] = {}
            if DESCRIPTIONS_BUCKET:
                from concurrent.futures import ThreadPoolExecutor
                s3 = _s3_reader()
                with ThreadPoolExecutor(max_workers=16) as pool:
                    texts = dict(zip(changed, pool.map(lambda j: get_one(DESCRIPTIONS_BUCKET, j, s3), changed)))
            for jid in changed:
                index_description(conn, jid, texts.get(jid) or "", None, rowid_delete, fts_cols)
    if any(reindex_why.values()):
        print("search index: " + ", ".join(f"{v} {k}" for k, v in reindex_why.items()), file=sys.stderr)

    # After the DB work, never during it. Upload first, then clear: once
    # the column is NULL the blob is the only copy, so clearing before
    # the PUT lands is how text gets lost outright.
    uploaded: set[str] = set()
    if changed_descriptions and DESCRIPTIONS_BUCKET:
        uploaded = put_many(DESCRIPTIONS_BUCKET, changed_descriptions)
        print(f"uploaded {len(uploaded)}/{len(changed_descriptions)} changed descriptions",
              file=sys.stderr)

    if drop_description:
        # Every row, not just the ones that changed this run.
        #
        # The narrow version of this was the whole reason the column came
        # back. upsert_job writes `description` for every job in the
        # payload, but only rows whose text CHANGED were ever cleared, so
        # each poll of a company refilled the column for all of its
        # unchanged listings. Measured 2026-09-10: 60,396 rows holding
        # 337MB, in a file whose entire purpose was to not hold that. All
        # 60,396 had their blob in S3 already, so the column was pure
        # duplication, re-uploaded and re-versioned every 5 minutes.
        #
        # Anything that failed to upload keeps its text and loses its
        # stored hash, which makes the next poll see it as changed and
        # try the upload again. That is what keeps a bad PUT from
        # becoming a permanently missing description.
        failed = [jid for jid, _ in changed_descriptions if jid not in uploaded]
        if failed:
            conn.executemany("UPDATE jobs SET description_sha = NULL WHERE id = ?",
                             [(jid,) for jid in failed])
        placeholders = ",".join("?" * len(failed))
        conn.execute(
            "UPDATE jobs SET description = NULL WHERE description IS NOT NULL"
            + (f" AND id NOT IN ({placeholders})" if failed else ""),
            failed,
        )

    return covered


# How stale last_seen may get on a listing that is still there unchanged.
# It is the job page's "checked N ago", and moving it on every pass of a
# board the sweep resends every few minutes cost a table page for about
# every two listings: 22,000 of a 96MB batch's 51,000 page writes. Boards
# that answer 304 never move it at all, so it was never finer than this.
LAST_SEEN_EVERY_S = 3600

# What load_resolved reads before deciding, per listing, whether
# upsert_job has anything to write.
_STORED_COLUMNS = ("closed_at, title, location, department, url, posted_at, description_chars,"
                   " description, description_sha, skills, country, city, salary_text, salary_is_estimate,"
                   " salary_source, seniority, workplace_type, raw_json, last_seen")


# Workday's list says "3 Locations" for a multi-city job; probe.py swaps in
# the real names from the detail page, and when that fetch fails the
# placeholder comes through. Matches the upsert's GLOB '[0-9]* Location*'.
# An empty location keeps the stored one too: Accenture's list sends none,
# and only a job's detail page (read once, when it is new) has the place.
WORKDAY_PLACEHOLDER_RE = re.compile(r"[0-9].* Location", re.S)


# workday_reposted() in SQL, for the upsert's ON CONFLICT branch, where
# posted_at is the stored date. Wrapped in COALESCE(..., 0) at each use: a
# NULL date makes the whole test NULL.
_WORKDAY_REPOST = """excluded.ats = 'workday' AND posted_at IS NOT NULL
                    AND julianday(excluded.posted_at) - julianday(posted_at) > 3
                    AND julianday(excluded.posted_at) > julianday('now') - 29"""


def workday_reposted(new: str | None, old: str | None) -> bool:
    """A Workday date that moved forward past the drift of its own
    now-minus-N-days buckets: more than three days newer than the stored one,
    and newer than 29 days ago, so the "30+ Days Ago" bucket (always exactly
    30) never counts. JR2017130 was stored at 19 August from "30+", then
    reposted on 22 October and still read two months old. Three days, not
    two: the employer's time zone, the time of day we read the bucket and
    Workday's own rounding each move it up to a day, and together they made
    2.6-day "reposts" of untouched jobs (fielmann R-65863). The upsert's
    posted_at CASE says the same in SQL."""
    try:
        n, o = datetime.fromisoformat(new), datetime.fromisoformat(old)
        return n - o > timedelta(days=3) and n > datetime.now(timezone.utc) - timedelta(days=29)
    except (TypeError, ValueError):
        return False


def would_not_change(row, j: dict, ts: str, already_tracked_company: bool) -> bool:
    """True when upsert_job(j) on this stored row would write nothing but
    last_seen. Mirrors its ON CONFLICT branches, and only says True where
    every branch provably keeps the stored value, so a case it does not
    cover costs one ordinary upsert, never a wrong row. A closed row is
    never unchanged: the upsert reopens it. tests/test_unchanged_skip.py
    replays payloads through both paths to keep the two in step."""
    if row is None or row["closed_at"] is not None or row["raw_json"] is not None:
        return False
    location = j.get("location")
    country, city = j.get("country") or country_string(location), j.get("city") or city_string(location)
    if (j.get("ats") == "workday" and (not location or WORKDAY_PLACEHOLDER_RE.match(location))
            and row["location"] is not None):
        location, country, city = row["location"], row["country"], row["city"]
    if ((j.get("title") or "") != row["title"] or location != row["location"]
            or j.get("department") != row["department"] or http_url(j.get("url")) != row["url"]
            or j.get("seniority") != row["seniority"] or j.get("workplace_type") != row["workplace_type"]
            or country != row["country"] or city != row["city"]):
        return False
    posted = ts if j.get("ats") == "comeet" and already_tracked_company else j.get("posted_at")
    if posted != row["posted_at"] and not (
            j.get("ats") in ("workday", "comeet", "checkpoint") and row["posted_at"] is not None
            and not (j.get("ats") == "workday" and workday_reposted(posted, row["posted_at"]))):
        return False
    chars = j.get("description_chars", 0)
    if chars and chars > 0 and chars != row["description_chars"]:
        return False
    desc = j.get("description")
    if desc and j.get("description_sha") != row["description_sha"]:
        return False
    skills = ",".join(j.get("skills") or [])
    if skills and skills != row["skills"]:
        return False
    text = j.get("salary_text")
    estimate = int(bool(j.get("salary_is_estimate")))
    source = j.get("salary_source") or (None if not text else "table" if estimate else "disclosed")
    if text:
        # A disclosed figure read from the description once outlives the
        # estimate every later poll without the description makes.
        if source == "estimated" and estimate and not desc and row["salary_text"] and row["salary_is_estimate"] == 0:
            return True
        return (text, estimate, source) == (row["salary_text"], row["salary_is_estimate"], row["salary_source"])
    # No figure this poll: every branch keeps the stored one, except an
    # 'estimated' source and the withdrawal of an estimate by a poll that
    # carried the description.
    return source != "estimated" and not (desc and row["salary_is_estimate"] == 1)


def upsert_job(conn: sqlite3.Connection, jid: str, domain: str, j: dict, confidence: str, ts: str, already_tracked_company: bool = True) -> bool:
    """Insert or refresh one listing. True when this call recorded it as
    seen again after a qualifying absence (reopened_at set to this load's ts)."""
    # Whether the row was closed going in. The SQL below decides whether
    # the absence qualifies; this only stops a row that already carries
    # this ts (a second load in the same second, or the same id twice in
    # one payload) from being counted again.
    was_closed = conn.execute("SELECT closed_at IS NOT NULL FROM jobs WHERE id = ?", (jid,)).fetchone()
    row = conn.execute(
        f"""
        INSERT INTO jobs (id, company_domain, ats, external_id, title, location, department,
                           url, posted_at, description_chars, description, description_sha, seniority, workplace_type,
                           skills, country, city, salary_text, salary_is_estimate, salary_source,
                           confidence, first_seen, last_seen, closed_at, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
        ON CONFLICT(id) DO UPDATE SET
            title = excluded.title,
            -- Not Workday's "3 Locations" placeholder over a location an
            -- earlier poll resolved: probe.py keeps it when the detail
            -- fetch fails, and 374 live jobs had it as their city. The
            -- right-hand location/country/city here are the stored ones
            -- (SET reads the row as it was). would_not_change mirrors this.
            -- An empty one is the same: a known job skips the detail page.
            location = CASE WHEN excluded.ats = 'workday' AND (excluded.location GLOB '[0-9]* Location*' OR IFNULL(excluded.location, '') = '') AND location IS NOT NULL THEN location ELSE excluded.location END,
            department = excluded.department,
            url = excluded.url,
            -- Workday's posted_at is a relative-string approximation
            -- (_parse_workday_posted_on: "Posted Yesterday" -> now() minus
            -- 1 day), recomputed fresh from that same string on every
            -- poll -- so a job whose real postedOn text never advances
            -- past "Yesterday" gets a *different* now-minus-1-day value
            -- each time, perpetually creeping forward to stay ~1 day old
            -- forever, regardless of how long it's actually been open.
            -- Reported live: a job sat at the very top of the age sort on
            -- every visit. Frozen at whatever it first resolved to on
            -- initial discovery instead -- ages normally from there, like
            -- every ats with a genuine absolute date already does.
            -- "posted_at IS NOT NULL" matters: a one-time cleanup nulled
            -- every existing workday posted_at (the already-stored values
            -- were themselves inflated by the same bug, no honest baseline
            -- to freeze at), and without this guard the CASE below would
            -- freeze them at that NULL forever instead of ever accepting
            -- this run's first real computed value.
            --
            -- Comeet has the identical failure mode, different cause:
            -- time_updated (see _comeet_job's docstring) is the only
            -- timestamp its API exposes, and it moves on any touch to the
            -- listing, not just a real edit -- reported live, listings
            -- first_seen days ago were reading "15m ago" because
            -- something on Comeet's side keeps bumping time_updated on
            -- basically every poll. Same fix: freeze at whatever posted_at
            -- already resolved to, age normally from there.
            --
            -- Unlike workday's synthetic now-minus-N value, this alone
            -- isn't enough for Comeet: freezing only protects a row
            -- *after* it already has a posted_at. Confirmed live -- a
            -- long-standing Comeet listing's time_updated was freshly
            -- bumped again well after this freeze shipped, so a row
            -- captured for the first time right then would still freeze
            -- at an already-inflated "just now" forever, since Comeet
            -- exposes no real creation-date field to fall back on. See the
            -- ats == 'comeet' substitution below, in the VALUES tuple:
            -- the first-ever insert for a Comeet job uses this run's own
            -- timestamp instead of time_updated, which this CASE then
            -- correctly holds forever after, same as any other ats.
            --
            -- One way through for Workday: a repost. A date more than two
            -- days newer than the stored one and newer than 29 days ago is
            -- not drift (the buckets move a day at a time, and "30+" is
            -- always exactly 30), it is the job posted again. JR2017130
            -- read 19 August two months after NVIDIA reposted it. COALESCE:
            -- a NULL date would make the whole test NULL and fall through
            -- to writing NULL. workday_reposted() is the same rule.
            posted_at = CASE WHEN excluded.ats IN ('workday', 'comeet', 'checkpoint') AND posted_at IS NOT NULL
                AND NOT COALESCE({_WORKDAY_REPOST}, 0)
                THEN posted_at ELSE excluded.posted_at END,
            -- The date a repost replaces, kept once, and the count.
            first_posted_at = CASE WHEN COALESCE({_WORKDAY_REPOST}, 0)
                THEN COALESCE(first_posted_at, posted_at) ELSE first_posted_at END,
            reposts = CASE WHEN COALESCE({_WORKDAY_REPOST}, 0) THEN COALESCE(reposts, 0) + 1 ELSE reposts END,
            -- Keep the existing description/description_chars when this
            -- upsert's own value is empty, rather than blindly overwriting.
            -- Real for two cases today: Comeet and Workday's fast-poll
            -- re-verify never has a description at all (see probe.py's
            -- FETCH_FULL_DESCRIPTIONS), so without this, a description
            -- scrape-discover.yml worked to capture would get nulled back
            -- out on the very next 5-min fast-poll. Every other ats
            -- always sends a real value here, so this is a no-op for them.
            description_chars = CASE WHEN excluded.description_chars > 0 THEN excluded.description_chars ELSE description_chars END,
            -- Only when the text changed. Unchanged text is already in S3,
            -- and writing it here only for --drop-description to clear it
            -- again cost the disk-bound box every page of it twice.
            description = CASE WHEN excluded.description IS NOT NULL AND excluded.description != '' AND excluded.description_sha IS NOT description_sha THEN excluded.description ELSE description END,
            -- Moves with description, never independently: a poll that
            -- carries no description must leave both alone or the hash
            -- would claim a blob that was never written.
            description_sha = CASE WHEN excluded.description IS NOT NULL AND excluded.description != '' THEN excluded.description_sha ELSE description_sha END,
            -- Same "don't null out what a fuller pass already captured"
            -- reasoning as description above -- skills is derived from
            -- it (keyword match), so it goes empty on the exact same
            -- re-verify passes description does.
            skills = CASE WHEN excluded.skills IS NOT NULL AND excluded.skills != '' THEN excluded.skills ELSE skills END,
            -- Follows the location, which every pass carries, so a
            -- re-verify pass can never blank it the way a description-less
            -- pass blanks skills. A moved job should follow its new
            -- location. The one guard is the location's own: Workday's
            -- "3 Locations" placeholder leaves the stored one.
            country = CASE WHEN excluded.ats = 'workday' AND (excluded.location GLOB '[0-9]* Location*' OR IFNULL(excluded.location, '') = '') AND location IS NOT NULL THEN country ELSE excluded.country END,
            -- The same, read from the same location string: a job that
            -- moves across town should show the town it moved to, and a
            -- placeholder leaves the stored one.
            city = CASE WHEN excluded.ats = 'workday' AND (excluded.location GLOB '[0-9]* Location*' OR IFNULL(excluded.location, '') = '') AND location IS NOT NULL THEN city ELSE excluded.city END,
            -- A verdict is about a title and a team; when either moves,
            -- it goes back to NULL and classify_roles reads it again.
            role_class = CASE WHEN title IS NOT excluded.title OR department IS NOT excluded.department THEN NULL ELSE role_class END,
            category = CASE WHEN title IS NOT excluded.title OR department IS NOT excluded.department THEN NULL ELSE category END,
            -- salary_text needed a stricter guard than "not empty":
            -- reported live -- a Comeet job's discover-pass estimate
            -- (title+description, e.g. a specific "Go Developer" figure)
            -- was getting silently downgraded by the very next fast-poll,
            -- because Comeet's fast-poll has no description at all, so
            -- probe.py's estimate falls back to matching the bare title
            -- alone -- still a real, non-empty value (the generic
            -- "backend" catch-all), so the old "not empty" guard let it
            -- overwrite the better one every 5 minutes. A new estimate
            -- now only wins when it's a real disclosed salary (never an
            -- estimate, always the most trustworthy), or this pass had
            -- real description text to estimate from (as good or better
            -- signal than whatever's already stored), or nothing was
            -- stored yet at all (something beats nothing on a first
            -- pass). Otherwise the existing, better-informed value stands.
            --
            -- The fourth branch is the one that lets the estimator get
            -- QUIETER. probe.py now declines to estimate where it would
            -- have produced something useless, but every branch above
            -- requires a new non-empty value to overwrite with, so
            -- without this a row that already carries a bad estimate
            -- keeps it for the life of the listing. A pass carrying real
            -- description text is fully informed by definition, so if
            -- THAT pass produced nothing, the stored estimate is
            -- withdrawn. Only ever an estimate: a disclosed salary is
            -- never cleared by anything.
            salary_text = CASE
                WHEN excluded.salary_text IS NOT NULL AND excluded.salary_text != '' AND excluded.salary_is_estimate = 0 THEN excluded.salary_text
                WHEN excluded.salary_text IS NOT NULL AND excluded.salary_text != '' AND excluded.description IS NOT NULL AND excluded.description != '' THEN excluded.salary_text
                -- The description guard above exists because the Israeli
                -- table reads the listing's body, so a pass without one
                -- produces a worse estimate from the bare title. The
                -- learned model never looks at the body at all: it keys
                -- on company, market, level and department. So its
                -- estimate is never the degraded version of itself, and
                -- holding it behind a guard written for a different
                -- estimator only pins stale figures in place on the
                -- ATSes whose fast poll carries no description.
                -- Refreshing freely also means the daily rebuild of the
                -- cells reaches listings within one poll instead of
                -- whenever their body next happens to be fetched.
                WHEN excluded.salary_source = 'estimated' AND salary_is_estimate = 1 THEN excluded.salary_text
                WHEN salary_text IS NULL AND excluded.salary_text IS NOT NULL AND excluded.salary_text != '' THEN excluded.salary_text
                WHEN (excluded.salary_text IS NULL OR excluded.salary_text = '')
                     AND excluded.description IS NOT NULL AND excluded.description != ''
                     AND salary_is_estimate = 1 THEN NULL
                ELSE salary_text
            END,
            salary_is_estimate = CASE
                WHEN excluded.salary_text IS NOT NULL AND excluded.salary_text != '' AND excluded.salary_is_estimate = 0 THEN excluded.salary_is_estimate
                WHEN excluded.salary_text IS NOT NULL AND excluded.salary_text != '' AND excluded.description IS NOT NULL AND excluded.description != '' THEN excluded.salary_is_estimate
                -- The description guard above exists because the Israeli
                -- table reads the listing's body, so a pass without one
                -- produces a worse estimate from the bare title. The
                -- learned model never looks at the body at all: it keys
                -- on company, market, level and department. So its
                -- estimate is never the degraded version of itself, and
                -- holding it behind a guard written for a different
                -- estimator only pins stale figures in place on the
                -- ATSes whose fast poll carries no description.
                -- Refreshing freely also means the daily rebuild of the
                -- cells reaches listings within one poll instead of
                -- whenever their body next happens to be fetched.
                WHEN excluded.salary_source = 'estimated' AND salary_is_estimate = 1 THEN excluded.salary_is_estimate
                WHEN salary_text IS NULL AND excluded.salary_text IS NOT NULL AND excluded.salary_text != '' THEN excluded.salary_is_estimate
                WHEN (excluded.salary_text IS NULL OR excluded.salary_text = '')
                     AND excluded.description IS NOT NULL AND excluded.description != ''
                     AND salary_is_estimate = 1 THEN 0
                ELSE salary_is_estimate
            END,
            -- Branch for branch identical to salary_text above, because
            -- the two must never disagree. A row claiming a disclosed
            -- salary whose text is actually an estimate is worse than
            -- either alone: the UI would present our guess as the
            -- employer's own figure.
            salary_source = CASE
                WHEN excluded.salary_text IS NOT NULL AND excluded.salary_text != '' AND excluded.salary_is_estimate = 0 THEN excluded.salary_source
                WHEN excluded.salary_text IS NOT NULL AND excluded.salary_text != '' AND excluded.description IS NOT NULL AND excluded.description != '' THEN excluded.salary_source
                -- The description guard above exists because the Israeli
                -- table reads the listing's body, so a pass without one
                -- produces a worse estimate from the bare title. The
                -- learned model never looks at the body at all: it keys
                -- on company, market, level and department. So its
                -- estimate is never the degraded version of itself, and
                -- holding it behind a guard written for a different
                -- estimator only pins stale figures in place on the
                -- ATSes whose fast poll carries no description.
                -- Refreshing freely also means the daily rebuild of the
                -- cells reaches listings within one poll instead of
                -- whenever their body next happens to be fetched.
                WHEN excluded.salary_source = 'estimated' AND salary_is_estimate = 1 THEN excluded.salary_source
                WHEN salary_text IS NULL AND excluded.salary_text IS NOT NULL AND excluded.salary_text != '' THEN excluded.salary_source
                WHEN (excluded.salary_text IS NULL OR excluded.salary_text = '')
                     AND excluded.description IS NOT NULL AND excluded.description != ''
                     AND salary_is_estimate = 1 THEN NULL
                ELSE salary_source
            END,
            seniority = excluded.seniority,
            workplace_type = excluded.workplace_type,
            last_seen = excluded.last_seen,
            -- closed_at here is the row's value before this update (SQLite
            -- reads every SET expression against the old row), so this asks
            -- whether the listing was gone, and for how long.
            reopened_at = CASE
                WHEN closed_at IS NOT NULL AND julianday(excluded.last_seen) - julianday(closed_at) >= 2
                THEN excluded.last_seen ELSE reopened_at END,
            closed_at = NULL,
            -- raw_json is no longer written; see the NULL bound for it
            -- below. Left in the statement so the column keeps existing
            -- for partitions that still carry values from before.
            raw_json = NULL
        RETURNING reopened_at
        """,
        (jid, domain, j.get("ats"), j.get("external_id"), j.get("title") or "",
         j.get("location"), j.get("department"), http_url(j.get("url")),
         # Comeet's own time_updated is not a creation date (see the CASE
         # above) -- on a genuine first insert (posted_at IS NULL, so the
         # CASE takes this branch) use this run's own timestamp instead,
         # not the ATS's unreliable one.
         #
         # Only when the *company* was already tracked before this run,
         # though. Reported live: onboarding Dream Security (30 jobs, all
         # first-ever-inserted in the same run) showed every single one as
         # "1 minute ago" -- true of a job resurfacing on a company we'd
         # already been polling for weeks (time_updated bumped by
         # incidental Comeet-side touches right before we happened to
         # (re-)capture it), but wrong for a brand-new company's entire
         # backlog: flattening 30 genuinely different real ages into one
         # identical synthetic timestamp is a worse, more visibly fake
         # signal than trusting Comeet's real (if individually imperfect)
         # values would have been. A new company's jobs keep their real
         # reported time_updated, same as every other ats.
         ts if j.get("ats") == "comeet" and already_tracked_company else j.get("posted_at"),
         j.get("description_chars", 0), j.get("description"), j.get("description_sha"),
         j.get("seniority"), j.get("workplace_type"),
         ",".join(j.get("skills") or []),
         # Derived here as well as in probe.py, so a payload written by
         # an older probe still lands with a country rather than a hole.
         # It is pure text in, text out, which is also what makes the
         # backfill below possible.
         j.get("country") or country_string(j.get("location")),
         # Same derive-on-both-sides as country above. A payload from a
         # probe that predates this column carries no city key at all,
         # and the location it does carry is the whole input.
         j.get("city") or city_string(j.get("location")),
         j.get("salary_text"), int(bool(j.get("salary_is_estimate"))),
         # Derived rather than required, so a probe.py that predates
         # salary_source still loads: an old payload carrying only
         # salary_is_estimate lands on "table", which is what every
         # estimate was before the learned model existed.
         (j.get("salary_source")
          or (None if not j.get("salary_text")
              else "table" if j.get("salary_is_estimate") else "disclosed")),
         confidence, ts, ts,
         # raw_json: NULL, not the record. Measured on the live
         # snapshot: 583MB across 134,713 rows, 48% of the whole file
         # and larger than every description put together. Nothing reads
         # it anywhere in the codebase, every field inside it except
         # token is already a typed column on the same row, and 70% of
         # rows carried a second full copy of the description in it. The
         # schema calls it "for reprocessing without a re-scrape", but a
         # duplicate of data we already hold is not worth half the file
         # that every reader has to download inside a request.
         None),
    ).fetchone()
    reopened = bool(was_closed and was_closed[0]) and bool(row) and row[0] == ts
    if reopened:
        note_reopened(conn, jid, ts)
    return reopened


def note_reopened(conn: sqlite3.Connection, jid: str, ts: str) -> None:
    """Keep a count and the latest reappearance in meta, so /api/health can
    show the column is being written in production and name a job to read
    back: the latest id and when. Rare, so one small write each."""
    conn.execute(
        """INSERT INTO meta (key, value) VALUES ('reopened_count', '1')
           ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1"""
    )
    conn.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        [("reopened_last_at", ts), ("reopened_last_id", jid)],
    )


def _is_token_domain(domain: str, token: str) -> bool:
    """True when `domain` is the board token with a TLD on it and nothing
    else: wix2.com for the SmartRecruiters token Wix2, tenableinc.com for
    Greenhouse's tenableinc. That is the shape discover_companies.py's
    fallback guess produces, and the shape a real company name almost
    never has. Workday's tenant:wd:site token is guessed from its tenant
    (deloitte6.com), so that is what a compound token is compared on;
    comeet's uid:token starts with a uid like 89.005, which no domain
    stem equals, so those pairs fall through to the ordinary rule.
    """
    stem = domain.lower().split(".", 1)[0]
    return stem == token.split(":", 1)[0].lower()


def _adopt_job_ages(conn: sqlite3.Connection, domain: str, old_domain: str) -> None:
    """`domain` just took a board over from `old_domain`, whose rows were
    closed by _demote_alias. The postings are the same ones, under new
    ids (job_id is keyed on the domain), and inserted fresh they would
    all read as found today: a burst of "new" roles in every alert that
    matches them, and an age that lies. Copy the age across from the old
    row with the same external_id. posted_at goes with it only for the
    ATSes whose first insert is synthetic (see upsert_job's CASE), where
    the old row's frozen value is the honest one.
    """
    conn.execute(
        """
        UPDATE jobs SET
            first_seen = (SELECT MIN(o.first_seen) FROM jobs o
                          WHERE o.company_domain = ? AND o.ats = jobs.ats AND o.external_id = jobs.external_id),
            posted_at = CASE WHEN jobs.ats IN ('workday', 'comeet', 'checkpoint')
                        THEN COALESCE((SELECT MIN(o.posted_at) FROM jobs o
                                       WHERE o.company_domain = ? AND o.ats = jobs.ats AND o.external_id = jobs.external_id),
                                      jobs.posted_at)
                        ELSE jobs.posted_at END
        WHERE company_domain = ? AND external_id IS NOT NULL
          AND EXISTS (SELECT 1 FROM jobs o WHERE o.company_domain = ? AND o.ats = jobs.ats
                      AND o.external_id = jobs.external_id AND o.first_seen < jobs.first_seen)
        """,
        (old_domain, old_domain, domain, old_domain),
    )


def _demote_alias(conn: sqlite3.Connection, domain: str, canonical_domain: str, ats: str | None,
                  token: str | None, ts: str, reason: str | None = None) -> None:
    """`domain` resolves to the exact same (ats, token) board as
    `canonical_domain` -- not a second real company, just a second name
    for the same one (a legacy domain, an alternate TLD, ...). Close out
    whatever jobs it accumulated under its own company_domain (the same
    listings now live under canonical_domain instead) and demote its
    companies row to a miss, same shape as a domain that never resolved
    at all, so it stops being treated as resolved (known.json export,
    the fast-poll's --known list, /api/companies) and stops re-fetching
    a board someone else already owns.
    """
    conn.execute(
        "UPDATE jobs SET closed_at = ? WHERE company_domain = ? AND closed_at IS NULL", (ts, domain)
    )
    conn.execute(
        """
        INSERT INTO companies (domain, ats, token, confidence, job_count, tried, error, first_seen, last_checked)
        VALUES (?, NULL, NULL, NULL, 0, 0, ?, ?, ?)
        ON CONFLICT(domain) DO UPDATE SET
            ats = NULL, token = NULL, confidence = NULL, job_count = 0,
            error = excluded.error, last_checked = excluded.last_checked
        """,
        (domain, reason or f"alias of {canonical_domain} (both resolve to {ats}:{token})", ts, ts),
    )


def _demote_same_company(conn: sqlite3.Connection, ts: str) -> int:
    """Close and demote every api/same_company.py duplicate that is still
    resolved or still has open jobs. A no-op once they are done, so
    last_checked does not move on every load for a domain nobody polls.
    """
    n = 0
    for domain, keep in SAME_COMPANY.items():
        live = conn.execute(
            "SELECT 1 FROM companies WHERE domain = ? AND ats IS NOT NULL "
            "UNION ALL SELECT 1 FROM jobs WHERE company_domain = ? AND closed_at IS NULL LIMIT 1",
            (domain, domain),
        ).fetchone()
        if live:
            _demote_alias(conn, domain, keep, None, None, ts,
                          reason=f"same company as {keep} (see api/same_company.py)")
            n += 1
    return n


def classify_roles(conn: sqlite3.Connection) -> int:
    """Give every row without a verdict one. Two passes: the first reads
    title, team and skills alone; the second, for what the first left
    unknown, adds the company's own mix, the share of its decided open
    roles that are tech. Returns how many rows were read this run. A
    backfill of the whole snapshot is the same call, the first time the
    column exists; measured at 33us a row."""
    # In slices, because the first run over a whole snapshot is 370k
    # rows and the merge Lambda already peaks near its 2 GB with the
    # database in hand; a slice at a time keeps the backfill a few
    # megabytes. Every row leaves the NULL set once read, unknown
    # included, so the loop ends.
    total = 0
    while True:
        rows = conn.execute(
            "SELECT id, company_domain, title, department, skills FROM jobs WHERE role_class IS NULL LIMIT 20000"
        ).fetchall()
        if not rows:
            break
        total += len(rows)
        _classify_slice(conn, rows)
    # Rows decided before the company rule took its current shape, or
    # before their company had enough decided roles: read once more
    # with the company's mix. "company2:" in the evidence marks a row
    # that has had its turn under this shape of the rule, so this is a
    # one-off per row, not every merge. A row promoted by an earlier
    # shape ("company-tech") is read again too, in case it no longer
    # qualifies.
    while True:
        rows = conn.execute(
            "SELECT id, company_domain, title, department, skills FROM jobs"
            " WHERE (role_class IN ('adjacent', 'unknown') OR role_evidence LIKE '%company-tech%')"
            " AND (role_evidence IS NULL OR role_evidence NOT LIKE '%company2:%') LIMIT 20000"
        ).fetchall()
        if not rows:
            break
        total += len(rows)
        _classify_with_company(conn, rows)
    return total


def derive_salary_ranges(conn: sqlite3.Connection, domains=None) -> int:
    """Refill salary_min_ils/salary_max_ils from salary_text.

    Derived here rather than carried through upsert_job: salary_text
    reaches a row through several ON CONFLICT branches that weigh a
    disclosed figure against an estimate, and two more columns would
    mean two more copies of that ladder kept in step by hand. The pair
    is a function of salary_text alone, so it is computed from it after
    the load has settled what it is.

    `domains` narrows it to the companies this load touched, which is
    what every apply passes: the whole table is a million rows and only
    the touched ones can have changed. None walks everything, for a
    backfill.
    """
    from salary_range import monthly_ils

    def scoped(sql: str, extra: list) -> list:
        if domains is None:
            return [(sql, extra)]
        ds = sorted(domains)
        return [(f"{sql} AND company_domain IN ({','.join('?' * len(ds[i:i + 500]))})", extra + ds[i:i + 500])
                for i in range(0, len(ds), 500)]

    touched = 0
    for sql, args in scoped(
        "UPDATE jobs SET salary_min_ils = NULL, salary_max_ils = NULL "
        "WHERE salary_min_ils IS NOT NULL AND (salary_text IS NULL OR salary_text NOT LIKE '%₪%')", []):
        touched += conn.execute(sql, args).rowcount
    rows = []
    for sql, args in scoped("SELECT id, salary_text, salary_min_ils, salary_max_ils FROM jobs "
                            "WHERE salary_text LIKE '%₪%'", []):
        rows.extend(conn.execute(sql, args).fetchall())
    written = []
    for jid, text, old_lo, old_hi in rows:
        parsed = monthly_ils(text) or (None, None)
        if parsed != (old_lo, old_hi):
            written.append((parsed[0], parsed[1], jid))
    conn.executemany("UPDATE jobs SET salary_min_ils = ?, salary_max_ils = ? WHERE id = ?", written)
    return touched + len(written)


def classify_categories(conn: sqlite3.Connection) -> int:
    """Fill the category column for rows that have none yet. A whole
    snapshot the first time, a few hundred rows on every apply after."""
    from job_filters import classify_category

    total = 0
    while True:
        rows = conn.execute(
            "SELECT id, department, title FROM jobs WHERE category IS NULL LIMIT 20000"
        ).fetchall()
        if not rows:
            break
        total += len(rows)
        conn.executemany(
            "UPDATE jobs SET category = ? WHERE id = ?",
            [(classify_category(dept, title) or "", jid) for jid, dept, title in rows],
        )
    return total


# The indexes the board's own queries run on. Partial, over the open
# verified rows every default view starts from, and covering the
# columns those views filter and sort by, so a count or a page is an
# index walk and never touches the table. Measured on a 846k-row file:
# the default board's count went from 0.54s to 0.036s and its page from
# 0.73s to under a millisecond.
#
# Only built where the file lives on a disk (--box). On Lambda the
# snapshot is re-uploaded whole after every apply, and another 100MB of
# index in that file is the wrong trade there.
# The two board indexes carry country AND city, so a place filter is
# answered from the index alone. With country only, a city test read
# the row for every entry in the country, random reads across a table
# bigger than RAM: two cities took 103 seconds (2026-10-01). With both,
# a rare city is a walk of the index, sequential and about 100MB, and
# the temp rowset the API built to get round it is not needed. A
# definition that changes here is rebuilt on the box by
# ensure_box_indexes, which compares the text SQLite kept.
#
# Open rows, whatever their confidence. The predicate used to add
# confidence = 'verified', and the board sends confidence=all on every
# request, so SQLite could not use any of these for the board: a
# country page was a scan of the whole table and a sort, 5s idle and
# 40s under an apply (2026-10-01). Open rows that are not verified
# number 15 of 1.19 million, so the condition bought nothing.
BOX_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_jobs_open_role_posted ON jobs(role_class, posted_at, id, country, city)"
    " WHERE closed_at IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_jobs_open_posted ON jobs(posted_at, id, country, city)"
    " WHERE closed_at IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_jobs_open_category ON jobs(category, role_class, posted_at)"
    " WHERE closed_at IS NULL",
    # Who is hiring: the companies directory and the rail's company list
    # both GROUP BY company_domain over the open rows, and each was a
    # scan of the table, 100 to 118 seconds live (2026-10-02). This
    # covers that grouping, the role and place tests beside it, and the
    # directory's "new this week" (first_seen), so it is a walk of about
    # 70MB of index instead.
    "CREATE INDEX IF NOT EXISTS idx_jobs_open_company ON jobs(company_domain, role_class, country, first_seen)"
    " WHERE closed_at IS NULL",
    # The skills filter (the CV match). skill_hits has to see every open
    # row's skills, and without this that meant reading the whole table:
    # skills=kubernetes answered 503 after 25s live (2026-10-17). This
    # holds just those columns, so the rail's rowset and the result count
    # walk the index. closed_at, confidence and posted_at are here because
    # the planner only picks an index that covers every term the query
    # tests; with skills alone it kept scanning the table.
    "CREATE INDEX IF NOT EXISTS idx_jobs_open_skills ON jobs(skills, closed_at, confidence, posted_at)"
    " WHERE closed_at IS NULL",
    # The count and page for a request that keeps confidence = 'verified',
    # the REST API's default and what the MCP server sends. Since board
    # indexes version 3, idx_jobs_open_posted covers open rows of every
    # confidence and does not carry the column, so those requests read
    # the whole row of every open job just to test it: 16.6s for
    # country=US through the MCP, and the unfiltered count past the 25s
    # guard (2026-10-19). On a copy of the snapshot this took the
    # unfiltered count from 1.68s to 0.08s and US from 1.03s to 0.23s,
    # same totals, no table reads.
    #
    # Verified-only by its WHERE, not by a confidence column, on purpose.
    # SQLite may use an index for any query it fits, and a version that
    # merely carried confidence was picked for requests that never asked
    # for it: department=Security went from 0.10s to 1.75s, and
    # ats=greenhouse with confidence=all from 0.47s to 1.67s (table rows
    # read in posted_at order instead of rowid order). With the predicate,
    # only a query that says confidence = 'verified' can use it, and of 30
    # board requests compared none got slower (count_index_hint names it).
    "CREATE INDEX IF NOT EXISTS idx_jobs_open_verified_posted ON jobs(posted_at, id, country, city)"
    " WHERE closed_at IS NULL AND confidence = 'verified'",
    # The rail's counts (aggregates.compute_facets) and the scoped stats
    # block. Every column those queries group by or that a board filter
    # tests, so each count is a walk of this index and never reads the
    # table. Without it the company, category, country and city counts
    # each read the whole table: /api/facets with no filter read 4GB in
    # 6s on the 2026-10-20 snapshot, and confidence=all took 16s. The API
    # names it with INDEXED BY (job_filters.facet_index_hint) and only
    # where it exists, since the planner keeps preferring an equality
    # index that then reads every row. closed_at is a column as well as
    # the predicate because SQLite only treats an index as covering when
    # every column the query names is in it.
    "CREATE INDEX IF NOT EXISTS idx_jobs_open_facets ON jobs(company_domain, category, country, city, role_class,"
    " confidence, posted_at, seniority, workplace_type, salary_min_ils, salary_max_ils, closed_at)"
    " WHERE closed_at IS NULL",
    # The loader's own to-do lists. Each of these steps asked "which rows
    # still need X" with a scan of the whole table, every run, to find a
    # few dozen rows: roles 222s, categories 107s, meta 86s, and the
    # merge's description null-out inside its 222s (2026-10-02, timed).
    # A partial index holds exactly the rows awaiting each step, so each
    # is a read of a near-empty index. The WHERE text must stay
    # identical to the query's, since SQLite matches them term by term.
    "CREATE INDEX IF NOT EXISTS idx_jobs_role_todo ON jobs(id) WHERE role_class IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_jobs_role_review ON jobs(id)"
    " WHERE (role_class IN ('adjacent', 'unknown') OR role_evidence LIKE '%company-tech%')"
    " AND (role_evidence IS NULL OR role_evidence NOT LIKE '%company2:%')",
    "CREATE INDEX IF NOT EXISTS idx_jobs_category_todo ON jobs(id) WHERE category IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_jobs_description_pending ON jobs(id) WHERE description IS NOT NULL",
    # update_meta's open count per confidence, from the index.
    "CREATE INDEX IF NOT EXISTS idx_jobs_open_confidence ON jobs(confidence) WHERE closed_at IS NULL",
    # A few thousand rows, the only ones with a shekel figure. The salary
    # facet's bounds and median read these and nothing else, so asking
    # "what range does this result set occupy" walks a tiny index rather
    # than the table. See aggregates.compute_facets.
    "CREATE INDEX IF NOT EXISTS idx_jobs_salary_ils ON jobs(salary_min_ils, salary_max_ils)"
    " WHERE salary_min_ils IS NOT NULL",
    # The listings whose employer stated the pay, about 20,000 open. Same
    # reason: the rail counts them per result set, and this keeps that a
    # walk of those rows rather than of the table.
    "CREATE INDEX IF NOT EXISTS idx_jobs_salary_disclosed ON jobs(closed_at)"
    " WHERE salary_source = 'disclosed'",
)


# Indexes the box does without. Single-column indexes on closed_at and
# confidence look selective to the planner (no STAT4 in Ubuntu's
# SQLite, and stat1 averages 288 rows per closed_at value because the
# closed ones carry distinct timestamps) while closed_at IS NULL is 87%
# of the table and confidence = 'verified' nearly all of it. With them
# present the planner chose one for every board query and never
# reached the partial indexes above; measured: a category count at
# 0.45s through idx_jobs_closed_at against 0.007s without it. Retired
# here and recorded in meta, so open_db knows not to create them again
# on the next apply.
RETIRED_INDEXES = ("idx_jobs_closed_at", "idx_jobs_confidence")


# meta board_indexes: '1' the original shape, '2' with city in the two
# board indexes, '3' open rows of any confidence. The API reads it
# (job_filters.SnapshotCaps.place_index, open_index_all).
BOX_INDEXES_VERSION = "3"


def _index_name(sql: str) -> str:
    return re.search(r"INDEX IF NOT EXISTS (\w+)", sql).group(1)


def ensure_box_indexes(conn: sqlite3.Connection, optimize: bool = True) -> None:
    for sql in BOX_INDEXES:
        name = _index_name(sql)
        kept = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)).fetchone()
        # SQLite keeps the CREATE text as written, minus IF NOT EXISTS.
        wanted = sql.replace("IF NOT EXISTS ", "")
        if kept and " ".join(kept[0].split()) != " ".join(wanted.split()):
            print(f"index {name}: definition changed, rebuilding", file=sys.stderr)
            conn.execute(f"DROP INDEX IF EXISTS {name}")
            kept = None
        conn.execute(sql)
        if not kept:
            # Statistics now, not at the next hourly optimize. Until then the
            # planner guesses about the new index and may pick it for queries
            # it does not suit: ats=greenhouse went from 0.47s to 1.31s on a
            # copy of the snapshot with idx_jobs_open_facets unanalyzed.
            conn.execute(f"ANALYZE {name}")
    for name in RETIRED_INDEXES:
        conn.execute(f"DROP INDEX IF EXISTS {name}")
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('retired_indexes', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (",".join(RETIRED_INDEXES),),
    )
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('board_indexes', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (BOX_INDEXES_VERSION,),
    )
    # Statistics for the planner. ANALYZE over the whole file is 20s;
    # optimize re-analyzes only what changed enough to matter, but on the
    # box that was still 26s of every apply (2026-10-02). The statistics
    # barely move between applies, so the box runs it with the hourly sweep.
    if optimize:
        conn.execute("PRAGMA optimize")


def normalize_posted_at(conn: sqlite3.Connection) -> int:
    """Store every posted_at as YYYY-MM-DDTHH:MM:SS+00:00, once.

    probe.py has written that form for a while, but older rows carry
    other offsets and a bare Z, which is why the API sorts on
    datetime(posted_at) instead of the column and cannot use its index
    for the board's default order. With one form throughout, the bare
    column sorts and ranges correctly, and meta posted_at_utc tells the
    API so (see job_filters.fresh_clause). SQLite's own date parser does
    the conversion, offsets included; anything it cannot parse is left
    alone rather than nulled.
    """
    done = conn.execute("SELECT value FROM meta WHERE key = 'posted_at_utc'").fetchone()
    if done and done[0] == "1":
        return 0
    canonical = "strftime('%Y-%m-%dT%H:%M:%S', posted_at) || '+00:00'"
    n = conn.execute(
        f"UPDATE jobs SET posted_at = {canonical}"
        f" WHERE posted_at IS NOT NULL AND strftime('%Y-%m-%dT%H:%M:%S', posted_at) IS NOT NULL"
        f" AND posted_at != {canonical}"
    ).rowcount
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('posted_at_utc', '1')"
        " ON CONFLICT(key) DO UPDATE SET value = '1'"
    )
    return n


def _classify_slice(conn: sqlite3.Connection, rows: list) -> None:
    first = []
    for jid, domain, title, department, skills in rows:
        verdict, score, evidence = classify_role(title, department, skills)
        first.append((verdict, score, evidence, jid))
    conn.executemany("UPDATE jobs SET role_class = ?, role_score = ?, role_evidence = ? WHERE id = ?", first)
    again = [row for row, r in zip(rows, first) if r[0] in ("unknown", "adjacent")]
    if again:
        _classify_with_company(conn, again)


def _company_tech_share(conn: sqlite3.Connection, domains=None) -> dict[str, float]:
    """Per company, the share of its decided open roles that carries a
    software title (role_class.SOFTWARE_TITLE, tagged "software" in the
    evidence), among companies with at least two such roles. What the
    company rule promotes is not a software title, so it never counts.

    `domains` limits it to the companies whose rows are about to be
    read, which is every caller's case. Unscoped, this was a GROUP BY
    over all 960,000 open rows reading each one's evidence from the
    table, 50 to 77 seconds of every apply on the box, and the reason
    the fragment backlog grew on 2026-10-02. Scoped, it walks the open
    company index for those companies only."""
    sql = ("SELECT company_domain, SUM(role_evidence LIKE '%software%'), COUNT(*)"
           " FROM jobs WHERE closed_at IS NULL AND role_class IN ('tech', 'adjacent', 'non-tech')")
    tail = " GROUP BY company_domain HAVING COUNT(*) >= 3 AND SUM(role_evidence LIKE '%software%') >= ?"
    if domains is None:
        chunks = [(sql + tail, [TECH_COMPANY_MIN_SOFTWARE_ROLES])]
    else:
        ds = sorted({d for d in domains if d})
        chunks = [(f"{sql} AND company_domain IN ({','.join('?' * len(ds[i:i + 500]))}){tail}",
                   ds[i:i + 500] + [TECH_COMPANY_MIN_SOFTWARE_ROLES]) for i in range(0, len(ds), 500)]
    return {domain: software / decided
            for q, args in chunks for domain, software, decided in conn.execute(q, args)}


def _classify_with_company(conn: sqlite3.Connection, rows: list) -> None:
    share = _company_tech_share(conn, {domain for _, domain, _, _, _ in rows})
    second = [(*classify_role(title, department, skills, share.get(domain)), jid)
              for jid, domain, title, department, skills in rows]
    conn.executemany("UPDATE jobs SET role_class = ?, role_score = ?, role_evidence = ? WHERE id = ?", second)


def prune_stale_companies(conn: sqlite3.Connection, current_domains: set[str], ts: str) -> list[str]:
    """A `--batch domains.txt` run's resolved.json has one entry per
    domain CURRENTLY in domains.txt/companies.yml -- the full universe
    this project means to track, hit or miss, this run (see main()'s
    --prune-stale flag, set only for that full-batch invocation, never
    for --known's own partial re-poll). A company still marked resolved
    here whose domain ISN'T in that set is a leftover from a domain that
    used to be tracked and no longer is: reported live (Cato, again) --
    removing a domain from domains.txt alone never stopped it being
    re-fetched, because nothing ever told the fast-poll's own known.json
    export (companies WHERE ats IS NOT NULL, every load) to drop it.
    Same close-and-demote treatment as _demote_alias, for the same
    reason: stop it being treated as resolved anywhere downstream
    without losing the historical job rows.
    """
    stale = [
        row["domain"] for row in conn.execute("SELECT domain FROM companies WHERE ats IS NOT NULL")
        if row["domain"] not in current_domains
    ]
    for domain in stale:
        conn.execute(
            "UPDATE jobs SET closed_at = ? WHERE company_domain = ? AND closed_at IS NULL", (ts, domain)
        )
        conn.execute(
            """
            UPDATE companies SET ats = NULL, token = NULL, confidence = NULL, job_count = 0,
                error = ?, last_checked = ?
            WHERE domain = ?
            """,
            (f"no longer in domains.txt/companies.yml as of {ts}", ts, domain),
        )
    return stale


DEMOTED_EMPTY_MARK = "board empty for"


def demote_empty_boards(conn: sqlite3.Connection, ts: str, days: int) -> list[str]:
    """Release a resolved company whose board has shown nothing for `days`.

    Measured 2026-09-18: 446 companies resolved to an ATS with no open
    job, 355 of them on Workable slugs that never held one. Rafael, IAI,
    the Electric Corporation and Israel Railways were all pinned that way,
    and while a company is resolved nothing ever looks at its real
    careers site again. The empty-guess rule in probe.resolve stops new
    ones being recorded; this is the same rule applied to the ones that
    were recorded before it existed, plus the boards that emptied later
    because the company moved ATS (Cellebrite and Rapyd left Workable and
    their widgets have answered zero ever since).

    Demoting means ats/token go to NULL with an error that says why, so
    the company drops out of known.json and the five-minute sweep, and
    the daily batch probes it from scratch. If a real board turns up the
    normal upsert resolves it again; if only the same empty board
    answers, resolve() reports that as inconclusive and the row stays
    released. Nothing is deleted: the job rows keep their history.

    "Empty for `days`" is the last closure at the company, or, for a
    company that never had a job at all, when it was first probed. A
    board that is legitimately between hires is released too, which
    costs nothing but a poll of an empty page until it hires again.
    """
    rows = conn.execute(
        """
        SELECT c.domain, c.ats, c.token, c.first_seen,
               (SELECT COUNT(*) FROM jobs j WHERE j.company_domain = c.domain AND j.closed_at IS NULL) AS open_n,
               (SELECT MAX(closed_at) FROM jobs j WHERE j.company_domain = c.domain) AS last_closed,
               (SELECT COUNT(*) FROM jobs j WHERE j.company_domain = c.domain) AS ever_n
        FROM companies c
        WHERE c.ats IS NOT NULL AND c.job_count = 0
        """
    ).fetchall()
    demoted = []
    for r in rows:
        if r["open_n"]:
            continue
        empty_since = r["last_closed"] if r["ever_n"] else r["first_seen"]
        if not empty_since:
            continue
        age = conn.execute("SELECT julianday(?) - julianday(?)", (ts, empty_since)).fetchone()[0]
        if age is None or age < days:
            continue
        conn.execute(
            """
            UPDATE companies SET ats = NULL, token = NULL, confidence = NULL, job_count = 0,
                error = ?, last_checked = ?
            WHERE domain = ?
            """,
            (f"{DEMOTED_EMPTY_MARK} {int(age)} days ({r['ats']}:{r['token']}), released for re-resolution",
             ts, r["domain"]),
        )
        demoted.append(r["domain"])
    return demoted


# A job closes only once complete reads of its board have gone without it
# for this long AND this many times in a row. One missed read used to close
# it on the spot, and a missed read is common: Workday and SmartRecruiters
# page by offset, a board that posts while being read shifts a job across
# a page boundary, and that read never sees it. Verified 2026-11-03 against
# the sources: 25 of 26 SmartRecruiters jobs and 19 of 29 checkable Workday
# jobs closed in the previous 48 hours were still open. Each one went
# noindex, dropped out of alerts and came back on a later read.
# Time is the rule (a board read every 15 minutes passes 3 reads in 45);
# the count stops a board read once in 6 hours from closing on one miss.
CLOSE_AFTER = timedelta(hours=6)
CLOSE_AFTER_READS = 3


def close_missing_jobs(conn: sqlite3.Connection, seen_ids_by_domain: dict[tuple[str, str], set[str]], ts: str,
                       incomplete: set[tuple[str, str]] = frozenset()) -> dict[str, int]:
    """Close the open jobs that complete reads have stopped returning.

    Only domains this run read successfully are here at all: a failed read
    (ats=None) and an "unchanged" 304 never reach this pass. A seen job's
    missing clock resets. Keys are (domain, ats): a read only speaks for its
    own board's jobs. A board in `incomplete` (the read stopped at a
    cap) resets what it saw and starts no clock for what it didn't. Closing
    sets closed_at once; re-running the same pass changes nothing.
    """
    cutoff = (datetime.fromisoformat(ts) - CLOSE_AFTER).isoformat(timespec="seconds")
    stats = {"closed": 0, "waiting": 0, "reset": 0, "incomplete_domains": 0}
    for (domain, ats), seen_ids in seen_ids_by_domain.items():
        rows = conn.execute(
            "SELECT id, missing_since FROM jobs WHERE company_domain = ? AND ats = ? AND closed_at IS NULL",
            (domain, ats)).fetchall()
        back = [(jid,) for jid, since in rows if since is not None and jid in seen_ids]
        if back:
            conn.executemany("UPDATE jobs SET missing_since = NULL, missing_reads = 0 WHERE id = ?", back)
            stats["reset"] += len(back)
        if (domain, ats) in incomplete:
            stats["incomplete_domains"] += 1
            continue
        missing = [(ts, jid) for jid, _ in rows if jid not in seen_ids]
        if not missing:
            continue
        conn.executemany(
            "UPDATE jobs SET missing_since = COALESCE(missing_since, ?),"
            " missing_reads = COALESCE(missing_reads, 0) + 1 WHERE id = ?", missing)
        # Seen jobs were reset above, so every clock still running here is a missing one.
        closing = conn.execute(
            "SELECT id FROM jobs WHERE company_domain = ? AND ats = ? AND closed_at IS NULL"
            " AND missing_since <= ? AND missing_reads >= ?",
            (domain, ats, cutoff, CLOSE_AFTER_READS)).fetchall()
        conn.executemany("UPDATE jobs SET closed_at = ? WHERE id = ?", [(ts, jid) for (jid,) in closing])
        stats["closed"] += len(closing)
        stats["waiting"] += len(missing) - len(closing)
    if any(stats.values()):
        print("close pass: " + ", ".join(f"{v} {k}" for k, v in stats.items()), file=sys.stderr)
    return stats


def load_deep(conn: sqlite3.Connection, deep_path: Path) -> None:
    """Layer in the best-effort scraper's output:
        [{"domain": ..., "jobs": [{"title":..., "location":..., "url":..., "department":...}, ...]}, ...]
    No posted_at, no company-level upsert (finding job listings doesn't
    verify a real ATS), no close-missing-jobs pass (infrequent and
    best-effort, so a job not reappearing isn't strong evidence of closure).
    """
    if not deep_path.exists():
        return
    data = json.loads(deep_path.read_text(encoding="utf-8"))
    ts = now_iso()
    for r in data:
        domain = r["domain"]
        for j in r.get("jobs") or []:
            jid = job_id(domain, "best_effort", None, j.get("url"), j.get("title") or "")
            upsert_job(conn, jid, domain, dict(j, ats="best_effort"), confidence="best_effort", ts=ts)


# Kept in meta. Everything past this is in the log for the run that
# found it; a thousand of them in a row all say the same thing.
MAX_CLUSTERING_WARNINGS = 40


def check_timestamp_clustering(conn: sqlite3.Connection) -> list[str]:
    """Detects the exact failure signature both of today's real incidents
    shared (gloat.com's Comeet timestamps stamped with the run's own
    capture time; Workday's "Posted Today" bucket stamped with the exact
    instant it happened to be checked): many jobs, across DIFFERENT
    companies, all sharing the identical posted_at value -- the tell
    that something got a shared "now" instead of each job's own real
    date. One company legitimately batch-posting several roles at once
    can share a timestamp; many DIFFERENT companies sharing the exact
    same one, to the microsecond, essentially never happens by real
    coincidence.

    Doesn't fix anything by itself -- both incidents were permanent
    (not self-correcting) because of the freeze-on-update logic in
    upsert_job's own posted_at CASE, which exists on purpose to protect
    a good value from being degraded by a worse later pass, and that
    same protection means ANY future one-time computation bug, for any
    ATS, gets frozen in exactly the same way. This is the safety net
    for that next time: noticed within a day (every load calls this),
    not sitting silently until someone happens to see it on the board.
    """
    rows = conn.execute(
        """
        SELECT posted_at, COUNT(*) AS n, COUNT(DISTINCT company_domain) AS companies
        FROM jobs
        WHERE closed_at IS NULL AND posted_at IS NOT NULL
          -- Exact midnight is excluded, not suspicious: Workday's own
          -- day-precision dates (probe.py's _workday_job_detail, the
          -- real startDate field) are only ever known to the day, not
          -- the instant, so every company that genuinely posted
          -- something on the same real calendar day correctly shares
          -- this same value -- confirmed live, immediately after
          -- today's own Workday fix: 44 jobs across 11 real companies
          -- all legitimately posted today. A real coincidence needs
          -- second/microsecond precision to mean anything.
          AND posted_at NOT LIKE '%T00:00:00%'
        GROUP BY posted_at
        HAVING n >= 5 AND companies >= 2
        ORDER BY n DESC
        """
    ).fetchall()
    return [
        f"{r['posted_at']}: {r['n']} jobs across {r['companies']} different companies share this exact timestamp"
        for r in rows
    ]


# One pass of the backfill, and the most it will do in a single run.
#
# The first version read every matching row with fetchall() and built one
# list of tuples from it. On a partition that is a few thousand rows. On
# the merged snapshot it is the whole board, about 150,000 rows at once,
# inside the merge Lambda that has already been tuned twice for running
# out of memory.
BACKFILL_BATCH = 5_000
BACKFILL_MAX_PER_RUN = 60_000

# Bump when countries.py starts giving different answers.
#
# Without this the backfill only ever visits rows that have no country
# yet, so improving the resolver improves nothing already on the board.
# That bit immediately: the first resolver missed locations like "Hybrid
# Kiryat Ono" that the Israel-only filter matched, country=IL read 662
# against israel_only's 2,464, and fixing the resolver would have left
# every row tagged by the old one exactly as wrong as before.
#
# A version change re-tags the whole table, walked by id with the cursor
# kept in meta so each run picks up where the last stopped rather than
# redoing the same first 60,000 forever.
#
# 4: two tzafon.com rows sat tagged US alone while the resolver read
# "San Francisco / Tel Aviv / Zurich" as US,IL,CH, so israel_only found
# them and country=IL did not. Nothing was wrong with the resolver. A row
# written while the scrape Lambda still carried an older countries.py
# arrives with a stale country already on it, which the insert above
# takes at face value rather than recomputing, and the fill-only-what-is-
# missing pass never revisits a row that holds a wrong answer instead of
# no answer. Only a version bump heals those.
#
# 5: US towns named after a foreign city or country ("Dublin, OH",
# "Lebanon, PA") were tagged with that country (issue #115).
# 6: the same for "TN-Lebanon", "Lebanon NH 03756", "West Lebanon, NH",
# and "London, ON" and "Perth, WA" went to GB and US (issue #130). Cities
# drop buildings, companies, suites and postcodes ("Chicago, Accenture
# Tower, Corp" is Chicago), about 5% of rows on a box sample.
PLACES_VERSION = "6"


def _meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _write_places(conn: sqlite3.Connection, rows) -> None:
    # Only rows whose answer changed: a version bump re-reads ~2M rows to
    # change a fraction of a percent, and the box is disk-bound.
    conn.executemany(
        "UPDATE jobs SET country = ?, city = ? WHERE id = ? AND (country IS NOT ? OR city IS NOT ?)",
        [(c, city, r["id"], c, city)
         for r in rows
         for c, city in [(country_string(r["location"]), city_string(r["location"]))]],
    )


def backfill_places(conn: sqlite3.Connection) -> int:
    """Give a country and a city to every row that needs one.

    Both columns are derived from location text, so unlike skills they
    need no re-scrape: the answer is already sitting in the row. Without
    this a closed job keeps a NULL country forever, since nothing
    re-polls a job that is gone, and the country filter would quietly
    disagree with itself the moment anyone ticked "include closed".

    Two modes. Normally it fills only what is missing, which after the
    first pass is nothing. When PLACES_VERSION has moved it re-tags every
    row instead, walking by id and remembering where it stopped, because
    a better resolver is worth nothing to the rows the old one already
    answered.

    Batched and capped either way. Each batch commits, so memory stays
    flat and a run cut short keeps what it did. The remainder goes next
    cycle, so the whole board catches up within the hour rather than in
    one pass that has to succeed.
    """
    total = 0
    if _meta_get(conn, "places_version") != PLACES_VERSION:
        cursor = _meta_get(conn, "places_cursor") or ""
        while total < BACKFILL_MAX_PER_RUN:
            rows = conn.execute(
                "SELECT id, location FROM jobs WHERE id > ? ORDER BY id LIMIT ?",
                (cursor, BACKFILL_BATCH),
            ).fetchall()
            if not rows:
                _meta_set(conn, "places_version", PLACES_VERSION)
                conn.execute("DELETE FROM meta WHERE key = 'places_cursor'")
                conn.commit()
                break
            _write_places(conn, rows)
            cursor = rows[-1]["id"]
            _meta_set(conn, "places_cursor", cursor)
            conn.commit()
            total += len(rows)
        return total

    while total < BACKFILL_MAX_PER_RUN:
        rows = conn.execute(
            "SELECT id, location FROM jobs WHERE country IS NULL OR city IS NULL LIMIT ?",
            (BACKFILL_BATCH,),
        ).fetchall()
        if not rows:
            break
        _write_places(conn, rows)
        conn.commit()
        total += len(rows)
    return total


def update_meta(conn: sqlite3.Connection, clustering: bool = True) -> None:
    counts = conn.execute(
        "SELECT confidence, COUNT(*) FROM jobs WHERE closed_at IS NULL GROUP BY confidence"
    ).fetchall()
    total_companies = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    hit_companies = conn.execute("SELECT COUNT(*) FROM companies WHERE ats IS NOT NULL").fetchone()[0]
    clustering_warnings = check_timestamp_clustering(conn) if clustering else []
    if clustering_warnings:
        print("TIMESTAMP CLUSTERING WARNING (see check_timestamp_clustering's own docstring):", file=sys.stderr)
        for w in clustering_warnings:
            print(f"  {w}", file=sys.stderr)
    meta = {
        "last_loaded": now_iso(),
        # For /api/health, which used to count the table on every call:
        # a 2GB file on a box whose RAM cannot hold all of it made that
        # a 5 to 14 second scan whenever an apply was also running.
        "jobs_total": conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
        "jobs_open": sum(n for _, n in counts),
        "open_jobs_verified": next((n for c, n in counts if c == "verified"), 0),
        "open_jobs_best_effort": next((n for c, n in counts if c == "best_effort"), 0),
        "companies_total": total_companies,
        "companies_resolved": hit_companies,
        # Empty string, not "0" or omitted: route_health() (api/handler.py)
        # reads this directly and a falsy-but-present value is easier to
        # branch on there than distinguishing "never checked" from "checked,
        # clean."
        # Capped where it is written, not only where it is read. This
        # row reached 767KB and 8,372 entries on the live snapshot, and
        # it rides in every snapshot, every restore and every read of
        # meta. The full set is in this run's own log.
        "timestamp_clustering_warnings": "; ".join(clustering_warnings[:MAX_CLUSTERING_WARNINGS]),
    }
    for k, v in meta.items():
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (k, str(v)),
        )


def _etag_marker(path: Path) -> Path:
    return path.with_name(path.name + ".etag")


def s3_pull(bucket: str, key: str, dest: Path) -> tuple[bool, str | None]:
    """Returns (existed, ETag). The ETag is this function's real point --
    see s3_push_conditional's own docstring for why.

    Skips the download when dest already is the object in S3. The applier
    used to pull the whole 284MB snapshot every five minutes only to push
    it straight back, and a warm Lambda keeps /tmp between runs, so most of
    those downloads fetched the bytes it had just uploaded. That round trip
    was the largest line on the AWS bill.

    Safe because of how the marker beside the file is kept. It holds the
    ETag of the last successful conditional push of that exact file, and
    this function deletes it before handing the file to a caller. A run
    that changes the file and then fails to push leaves no marker, so the
    next run downloads. A file is reused only when its marker survived and
    still matches what S3 holds now.

    Streams to disk rather than reading the object into memory, which is
    what made the applier need 2GB.
    """
    import boto3
    from botocore.exceptions import ClientError

    s3 = boto3.client("s3")
    marker = _etag_marker(dest)
    try:
        remote = s3.head_object(Bucket=bucket, Key=key)["ETag"]
        clean = dest.exists() and marker.exists() and marker.read_text(encoding="utf-8").strip() == remote
        marker.unlink(missing_ok=True)
        if clean:
            print(f"s3://{bucket}/{key}: local copy is current ({remote}), not downloading", file=sys.stderr)
            return True, remote
        resp = s3.get_object(Bucket=bucket, Key=key)
        with open(dest, "wb") as fh:
            for chunk in resp["Body"].iter_chunks(8 * 1024 * 1024):
                fh.write(chunk)
        return True, resp["ETag"]
    except ClientError as e:
        code = e.response["Error"]["Code"]
        # AccessDenied counts as "not there" when the caller can't list
        # the bucket. S3 deliberately hides the difference between a
        # missing object and one you may not read unless you hold
        # s3:ListBucket, so a first write to a brand-new key comes back
        # 403, not 404. These roles are scoped to object ARNs on purpose
        # and have no ListBucket, so every partition's very first write
        # hit this and died.
        #
        # Confirmed live (2026-09-09): the shard count had grown to 70
        # while only partitions 0-39 existed, so every shard above 39
        # scraped its companies, reported the job count, then threw the
        # results away when the loader crashed. Roughly 43% of shards had
        # been failing to persist anything for at least six hours, and
        # nothing above 39 could ever be created because creating it was
        # the thing that failed.
        if code in ("404", "NoSuchKey", "AccessDenied", "403"):
            return False, None
        raise


def s3_push(bucket: str, key: str, src: Path) -> None:
    import boto3

    boto3.client("s3").upload_file(str(src), bucket, key)


# One PUT stops at 5 GiB (jobs-full-discover.db passed it on 2026-11-01:
# EntityTooLarge). Above this size the push goes up in parts instead. Not
# upload_file: its managed transfer refuses IfMatch and IfNoneMatch, and
# the condition is the point of s3_push_conditional.
PART_BYTES = 64 * 1024 * 1024


def _put_multipart(s3, src: Path, kwargs: dict) -> dict:
    """A multipart upload of src, with kwargs' IfMatch or IfNoneMatch on
    the completing request, so a conflict still fails the whole upload.
    Any failure aborts it, and no part is left stored."""
    from concurrent.futures import ThreadPoolExecutor
    from botocore.exceptions import ClientError

    where = {"Bucket": kwargs["Bucket"], "Key": kwargs["Key"]}
    upload_id = s3.create_multipart_upload(**where)["UploadId"]

    def part(n: int) -> dict:
        with open(src, "rb") as fh:
            fh.seek((n - 1) * PART_BYTES)
            body = fh.read(PART_BYTES)
        return {"PartNumber": n, "ETag": s3.upload_part(**where, UploadId=upload_id, PartNumber=n, Body=body)["ETag"]}

    try:
        count = max(1, -(-src.stat().st_size // PART_BYTES))
        # 8 parts in flight: about 512 MB held at once.
        with ThreadPoolExecutor(max_workers=8) as ex:
            parts = list(ex.map(part, range(1, count + 1)))
        return s3.complete_multipart_upload(**kwargs, UploadId=upload_id, MultipartUpload={"Parts": parts})
    except BaseException:
        try:
            s3.abort_multipart_upload(**where, UploadId=upload_id)
        except ClientError:
            pass  # the bucket's abort-incomplete-uploads rule (infra/s3.tf) clears it in 3 days
        raise


def s3_push_conditional(bucket: str, key: str, src: Path, etag: str | None) -> bool:
    """Same upload as s3_push, except it fails cleanly (returns False)
    instead of overwriting anything if `key` has changed in S3 since the
    ETag this call was given was pulled -- If-Match (or If-None-Match,
    when etag is None, meaning the object didn't exist yet) turns S3's
    default "whoever PUTs last wins, silently" into a detected conflict.

    THE actual fix for a whole family of bugs this project kept hitting
    (Cato's duplicate reappearing after being fixed by hand, gloat.com's
    real Comeet timestamps reverting back to a fake capture-time value):
    jobs.db is one shared ~100MB file, read-modify-written whole by two
    genuinely-independent writers (the 5-min fast-poll and the once-daily
    discover run, or two overlapping fast-poll invocations if one runs
    long) with no coordination between them at all. Whichever one
    finished uploading LAST always won outright before this existed --
    manually pausing the fast-poll's EventBridge schedule around a
    one-off hand fix (the approach used earlier this same day) reduces
    that window but doesn't close it: re-enabling the schedule can itself
    trigger a new invocation that starts downloading before the paused
    fix's own upload finishes, still racing it. See main()'s retry loop
    for the other half of this: on a conflict, redo the whole attempt
    against a fresh pull, don't just retry the upload with stale data.
    """
    import boto3
    from botocore.exceptions import ClientError

    s3 = boto3.client("s3")
    kwargs: dict = {"Bucket": bucket, "Key": key}
    if etag is not None:
        kwargs["IfMatch"] = etag
    else:
        kwargs["IfNoneMatch"] = "*"
    # A file handle, not read_bytes(): the SDK streams it, so a 284MB
    # snapshot no longer sits in memory for the length of the upload.
    marker = _etag_marker(src)
    marker.unlink(missing_ok=True)
    try:
        if src.stat().st_size > PART_BYTES:
            resp = _put_multipart(s3, src, kwargs)
        else:
            with open(src, "rb") as fh:
                resp = s3.put_object(Body=fh, **kwargs)
    except ClientError as e:
        # 409 ConditionalRequestConflict: another conditional write to the key finished first.
        if e.response["Error"]["Code"] in ("PreconditionFailed", "412", "ConditionalRequestConflict", "409"):
            return False
        raise
    # What S3 now holds is exactly this file, so the next s3_pull of it
    # can skip the download. See s3_pull.
    if resp.get("ETag"):
        marker.write_text(resp["ETag"], encoding="utf-8")
    return True


def s3_update_json(bucket: str, key: str, path: Path, change, attempts: int = 5) -> bool:
    """Read-modify-write of a JSON object in S3 that loses no one else's
    write. change(rows) gets the current contents (None when the key does
    not exist) and returns the new contents, or None to write nothing.
    The push only lands if the key is unchanged since the pull; on a
    conflict it pulls again and re-applies change to the newer contents.
    Returns whether anything was written. known.json has several writers
    (the batch merge, targeted runs, the full sweep), and a plain
    pull-modify-push let whichever finished last drop the others' adds."""
    for _ in range(attempts):
        existed, etag = s3_pull(bucket, key, path)
        rows = json.loads(path.read_text(encoding="utf-8")) if existed else None
        new = change(rows)
        if new is None:
            return False
        path.write_text(json.dumps(new, ensure_ascii=False), encoding="utf-8")
        if s3_push_conditional(bucket, key, path, etag):
            return True
        print(f"s3://{bucket}/{key} changed since it was read, reading it again", file=sys.stderr)
    raise RuntimeError(f"s3://{bucket}/{key} kept changing, gave up after {attempts} attempts")


def clear_placeholder_logos(conn: sqlite3.Connection) -> int:
    """Swap every placeholder logo for the no-logo marker, whichever
    path wrote it: the logo file, or discovery's own upsert. Twenty
    thousand rows against a short list of LIKEs, so it runs every apply.
    See placeholder_logos.py for the list and why NO_LOGO is not NULL."""
    from placeholder_logos import NO_LOGO, PLACEHOLDER_URL_PARTS

    where = " OR ".join("logo_url LIKE ?" for _ in PLACEHOLDER_URL_PARTS)
    return conn.execute(
        f"UPDATE companies SET logo_url = ? WHERE logo_url IS NOT NULL AND logo_url <> '' AND ({where})",
        [NO_LOGO, *(f"%{p}%" for p in PLACEHOLDER_URL_PARTS)],
    ).rowcount


def apply_company_logos(conn: sqlite3.Connection, path: Path) -> int:
    """Stamp each company's resolved logo onto the snapshot.

    This is the one place jobs-read.db is written, which is why it
    happens here. The first attempt put it in merge_partitions, which
    the applier Lambda never calls: it runs this script directly on each
    delta, so the logos never reached the site and every row went on
    falling back to the browser guessing an icon off a domain that is
    itself often a guess.

    Only a real URL is written. The file records a null for a company
    whose every source came up empty, which is worth keeping so it is
    not retried forever, but it must not overwrite a logo an earlier run
    did find.
    """
    try:
        logos = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"couldn't read logos from {path} ({e!r}), leaving them alone", file=sys.stderr)
        return 0
    rows = [(v["url"], domain) for domain, v in (logos or {}).items()
            if isinstance(v, dict) and v.get("url")]
    # A logo the resolver found and later rejected, a parked domain's
    # registrar icon for one, is named in "cleared". Null it, but only
    # while the board still holds that exact URL, so a newer good logo is
    # never taken down by an old answer.
    cleared = [(domain, v["cleared"]) for domain, v in (logos or {}).items()
               if isinstance(v, dict) and not v.get("url") and v.get("cleared")]
    if not rows and not cleared:
        return 0
    if rows:
        conn.executemany("UPDATE companies SET logo_url = ? WHERE domain = ?", rows)
    if cleared:
        conn.executemany("UPDATE companies SET logo_url = NULL WHERE domain = ? AND logo_url = ?", cleared)
    return conn.execute("SELECT COUNT(*) FROM companies WHERE logo_url IS NOT NULL").fetchone()[0]


def keep_companies_added_meanwhile(bucket: str, key: str, known_out: Path,
                                   baseline: Path, resolved: Path,
                                  exclude: set[str] | None = None) -> tuple[int, str | None]:
    """Add back to known_out every company that reached known.json while a
    long run was going. Returns how many, and the ETag of the live file it
    read, for the conditional push that must follow (main()).

    The daily sweep takes over two hours, and export_known() writes what
    the sweep itself resolved, from domains.txt as it was checked out at
    the start. Meanwhile merge_discovered_batch.py and targeted discovery
    runs add companies to known.json directly. The wholesale replace at
    the end wiped every one of them: 2026-09-17 it took known.json from
    6,900 companies to 6,017, and Atera and Paragon, pinned that morning,
    went with them.

    Kept: in the live file now, not in exclude, and either
      - not probed by this run, whether it was in the baseline or not:
        the batch merge's companies never are, since they were never in
        domains.txt, or
      - probed by this run with an inconclusive answer (retryable): the
        board did not answer, which says nothing about whether the
        company still has one. The same day's sweep dropped 746 working
        boards that way, most of them added by the batch merge, so they
        were never in this run's own database to be kept by the loader.
    A company the run probed and answered for is its answer to give. A
    company leaves on purpose only through exclude: pruned from
    domains.txt (--prune-stale) or released as empty (--demote-empty-days)
    by this run.
    """
    live_path = known_out.with_name(known_out.stem + "-live.json")
    existed, etag = s3_pull(bucket, key, live_path)
    if not existed:
        return 0, None
    live = json.loads(live_path.read_text(encoding="utf-8"))
    try:
        # Only that it is there: without the run's starting point, nothing
        # says the file is the one this run began from.
        json.loads(baseline.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # No baseline to compare against: keep nothing rather than guess.
        return 0, etag
    swept, unanswered = set(), set()
    for r in iter_resolved(resolved):
        swept.add(r.get("domain"))
        if not r.get("ats") and r.get("retryable"):
            unanswered.add(r.get("domain"))
    known = json.loads(known_out.read_text(encoding="utf-8"))
    have = {e["domain"] for e in known}
    # A company this run released (demote_empty_boards) answered the
    # sweep inconclusively too, since the only board it has is the empty
    # one. Without this it would come straight back from the live file.
    exclude = exclude or set()
    # Not "absent from the baseline": a company the batch merge added before
    # this run started was in the baseline, was never in domains.txt, and so
    # was never probed. That rule dropped 1,244 of them on 2026-11-07 (19,204
    # in, 17,960 out) and 1,372 before 2026-11-04, and their boards went
    # unpolled. Leaving known.json takes this run's own answer for the
    # company, or an explicit removal (exclude: pruned or released here).
    added = [e for e in live
             if e.get("domain") and e["domain"] not in have and e["domain"] not in exclude
             and (e["domain"] in unanswered or e["domain"] not in swept)]
    if added:
        known.extend(added)
        known_out.write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
    return len(added), etag


def export_known(conn: sqlite3.Connection, path: Path) -> int:
    """Write every resolved company's (domain, ats, token) as JSON, in the
    shape probe.py's --known expects. Written on every load so a newly
    discovered company is available to the next fast poll immediately.
    """
    rows = conn.execute("SELECT domain, ats, token FROM companies WHERE ats IS NOT NULL").fetchall()
    known = [{"domain": r["domain"], "ats": r["ats"], "token": r["token"]} for r in rows
             if r["domain"] not in SAME_COMPANY]
    path.write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
    return len(known)


# Freed pages are reused by later writes, so a file full of them stops
# growing but never shrinks, and we upload every byte of it every five
# minutes. This is the escape hatch for callers that skip VACUUM on
# principle: they still skip it in the ordinary case, and stop skipping
# it once the file is mostly holes.
#
# It exists because dropping the duplicated description column freed
# about half the snapshot in one pass and nothing on the frequent path
# would ever have reclaimed it.
VACUUM_FREE_RATIO = 0.2


def _mostly_free_pages(conn: sqlite3.Connection) -> bool:
    total = conn.execute("PRAGMA page_count").fetchone()[0]
    if not total:
        return False
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    if free / total <= VACUUM_FREE_RATIO:
        return False
    print(f"{free:,}/{total:,} pages free: vacuuming despite --skip-vacuum", file=sys.stderr)
    return True


# The box applies a few fragments every minute or so, and four of the
# passes after the merge read the whole table regardless of how little
# was merged: the timestamp clustering check (a GROUP BY over every
# job), the logo pass over every company, the placeholder sweep, and
# the places backfill's scan for rows missing a country. The file is
# bigger than the box's RAM, so each of those is a read of the whole
# file from disk. Measured 2026-10-01: 133 applies in eight hours, 40
# to 320 seconds each, a run that merged two companies taking 38 to 190
# seconds, and the API queuing behind the disk for the whole of it.
# They answer nothing that changes minute to minute, so on the box they
# run once an hour. Every other caller still runs them every time.
BOX_SWEEP_SECONDS = 3600

# SQLite's page cache for the box's apply, against its 2MB default. A
# batch dirties tens of thousands of pages, so with the default they
# spilled to the WAL and were rewritten there over and over, and every
# lookup re-read the B-tree's upper levels. Measured over 36 fragments on
# the 2026-10-21 snapshot: read calls 2.15M to 1.05M, writes 1.13M to
# 0.95M, for a loader peaking at about 230MB.
BOX_CACHE_KB = 65536


def _box_sweep_due(conn: sqlite3.Connection) -> bool:
    last = _meta_get(conn, "box_sweep_at")
    try:
        return not last or time.time() - float(last) >= BOX_SWEEP_SECONDS
    except ValueError:
        return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--resolved", required=True, type=Path,
                     help="probe.py --json output (either --batch's full discovery run or --known's fast-poll run, same shape, loaded the same way)")
    ap.add_argument("--last-fragment", help="the newest delta fragment in --resolved; kept in meta.last_fragment_key in the same transaction")
    ap.add_argument("--deep", type=Path, help="best-effort scraper output (optional)")
    ap.add_argument("--out", required=True, type=Path, help="local jobs.db path")
    ap.add_argument("--known-out", type=Path, default=None,
                     help="local path to write known.json (default: alongside --out, named known.json)")
    ap.add_argument("--bucket", help="S3 bucket to pull the existing DB from / push the result to")
    ap.add_argument("--key", default="jobs.db", help="S3 key for jobs.db (default: jobs.db)")
    ap.add_argument("--known-key", default="known.json", help="S3 key for known.json (default: known.json)")
    ap.add_argument("--prune-stale", action="store_true",
                     help="demote any resolved company whose domain isn't in this run's --resolved data "
                          "(see prune_stale_companies) -- only correct for a full --batch domains.txt run, "
                          "never for --known's own partial re-poll, so scrape-fast.yml must never pass this")
    ap.add_argument("--demote-empty-days", type=int, default=0,
                    help="release a resolved company whose board has held no job for this many days "
                         "(see demote_empty_boards); 0 disables. Full-sweep runs only, like --prune-stale")
    ap.add_argument("--archive-closed-days", type=int, default=0,
                     help="Move listings closed longer ago than this out of the snapshot and into "
                          "S3, then delete them. 0 disables it. Nothing ever removed a job, so the "
                          "snapshot only grew: 3,140 close a day while open holds flat near 115k, "
                          "which reaches 1.25M rows and 3.29GB within a year with nine rows in ten "
                          "being listings nobody can apply to. The API downloads this whole file on "
                          "a cold start against a fixed 29s API Gateway ceiling, so that curve ends "
                          "in a wall rather than a slow bill. Needs --bucket; see loader/archive.py.")
    ap.add_argument("--archive-bucket",
                    help="bucket archive.py writes retired rows to, when the run must NOT also pull "
                         "and push the snapshot. --bucket drives the whole pull-modify-push cycle, "
                         "which is right for a Lambda holding a scratch copy and catastrophic for a "
                         "box whose local file is the only authority: passing it there downloaded "
                         "the S3 snapshot over the live database on every apply, took the search "
                         "index with it, and left the file malformed when a reader had it open.")
    ap.add_argument("--box", action="store_true",
                    help="the file lives on local disk and is never re-uploaded: also fill the category "
                         "column, store posted_at in one canonical form, and build the board's indexes "
                         "(see BOX_INDEXES)")
    ap.add_argument("--skip-vacuum", action="store_true",
                     help="scrape_handler.py's sharded re-poll passes this: VACUUM rewrites the WHOLE DB file "
                          "regardless of how few rows this run touched, so paying that cost on every ~5-minute "
                          "shard cycle scales with total jobs.db size, not shard size -- the exact growth this "
                          "sharding exists to avoid. scrape_maintenance_handler.py's own daily, --resolved-less "
                          "run is where VACUUM actually happens now; every other caller (scrape-discover.yml's "
                          "full batch, merge_discovered_batch.py) keeps vacuuming every run, unchanged.")
    ap.add_argument("--drop-description", action="store_true",
                     help="index the description and upload its blob, but store NULL in the "
                          "description column. The applier writes straight into jobs-read.db, "
                          "which must stay small: description text was ~42%% of that file and the "
                          "words remain searchable through jobs_fts either way.")
    ap.add_argument("--logos", type=Path,
                     help="company-logos.json, stamped onto the snapshot before it ships. Logos live in their own file on their own cadence (resolve_company_logos.py): resolving one costs several requests and then never changes, while this snapshot is rewritten every few minutes.")
    ap.add_argument("--gazetteer", type=Path,
                     help="gazetteer.tsv.gz (scripts/geonames_coverage.py --gazetteer-out). With --box, each sweep "
                          "places a batch of location strings in the location_places side table and records how "
                          "(loader/location_places.py). Without it nothing is created.")
    ap.add_argument("--known-baseline", type=Path,
                     help="known.json as it stood when this run started. With it, a company that is in "
                          "the live known.json now, was not in the baseline, and was not in this run's "
                          "--resolved is kept rather than wiped: it was added while the run was going.")
    ap.add_argument("--skip-known", action="store_true",
                     help="a --key pointed at a partition file (jobs-partition-{name}.db, see the Partition & "
                          "Merge design doc) only ever holds ITS OWN shard's companies -- export_known() run "
                          "against a partition would produce a known.json missing every company outside that "
                          "one shard, and pushing it would clobber the real, global known.json that "
                          "_pick_shard() and the fast-poll's own re-check depend on. Partition-writing callers "
                          "pass this; known.json stays the merge step's job instead, once it exists, since "
                          "that's the only place with a full, current view of every company again.")
    args = ap.parse_args()

    # The file --box writes is the one being served, and nothing may
    # overwrite it from S3. --bucket means "pull this, change it, push
    # it back", which is the opposite. Use --archive-bucket instead.
    if args.box and args.bucket:
        ap.error("--box and --bucket are incompatible: --bucket pulls the S3 snapshot over --out "
                 "before applying. Use --archive-bucket for archive.py's own writes.")

    # See s3_push_conditional's own docstring for why this is a retry
    # loop and not a single pull-modify-push. Each attempt re-pulls from
    # scratch (no "reuse the local file if it already exists" shortcut
    # the single-shot version used to have) specifically so the ETag it
    # conditions its push on is never stale -- a warm Lambda container
    # reusing a leftover /tmp/jobs.db from a previous invocation would
    # otherwise condition on an ETag from before ITS OWN last write,
    # guaranteeing every push after the first one fails the check.
    attempts = 5
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            print(f"jobs.db changed in S3 since it was pulled -- retrying (attempt {attempt}/{attempts})",
                  file=sys.stderr)

        etag = None
        if args.bucket:
            # No unlink first any more. s3_pull downloads unless the local
            # file carries a marker from its own successful push and S3
            # still holds that version, and it removes the marker before
            # returning, so the ETag this attempt conditions on is always
            # the one S3 has now. A failed or conflicting attempt leaves no
            # marker, and the retry downloads.
            existed, etag = s3_pull(args.bucket, args.key, args.out)
            print(f"pulled existing jobs.db from s3://{args.bucket}/{args.key}: {existed}", file=sys.stderr)

        demoted: list[str] = []
        pruned: list[str] = []
        opened = time.monotonic()
        conn = open_db(args.out)
        if args.box:
            conn.execute(f"PRAGMA cache_size = -{BOX_CACHE_KB}")
            # The search index in its own file beside jobs.db, read-write,
            # so index_description and the archive reach it as `jobs_fts`
            # (box/STAGE2-FTS.md). Absent before the split: nothing to do.
            from job_filters import attach_fts
            if attach_fts(conn, args.out, readonly=False):
                print("search index: attached jobs-fts.db", file=sys.stderr)
        print(f"step start+imports: {opened - _STARTED:.0f}s, open: {time.monotonic() - opened:.0f}s", file=sys.stderr)
        # Where a run's time goes, one line per step that took a second or
        # more. A box run was 830 to 880 seconds with nothing in its log
        # to say why (2026-10-01).
        laps = [time.monotonic()]

        def lap(label: str) -> None:
            now = time.monotonic()
            took = now - laps[-1]
            laps.append(now)
            if took >= 1:
                print(f"step {label}: {took:.0f}s", file=sys.stderr)

        with conn:
            listed: set[str] = set()
            current_domains = load_resolved(conn, args.resolved, args.drop_description, listed)
            if args.last_fragment:
                # In this transaction, so the key always names exactly what the
                # file holds: a restore replays the retained fragments after it.
                conn.execute("INSERT INTO meta (key, value) VALUES ('last_fragment_key', ?) "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (args.last_fragment,))
            lap("merge")
            sweep_due = (not args.box) or _box_sweep_due(conn)
            n_roles = classify_roles(conn)
            if n_roles:
                print(f"role verdicts for {n_roles} rows", file=sys.stderr)
            lap("roles")
            # listed, not current_domains: sweep fragments name every board
            # read, and an unchanged one has no salary_text to redo.
            n_sal = derive_salary_ranges(conn, listed)
            if n_sal:
                print(f"shekel ranges for {n_sal} rows", file=sys.stderr)
            lap("salary")
            if args.box:
                n_cat = classify_categories(conn)
                if n_cat:
                    print(f"categories for {n_cat} rows", file=sys.stderr)
                n_dates = normalize_posted_at(conn)
                if n_dates:
                    print(f"posted_at normalized on {n_dates} rows", file=sys.stderr)
                lap("categories+posted_at")
                ensure_box_indexes(conn, optimize=sweep_due)
                lap("indexes")
            if args.deep:
                load_deep(conn, args.deep)
            if args.prune_stale:
                ts = now_iso()
                pruned = prune_stale_companies(conn, current_domains, ts)
                if pruned:
                    print(f"pruned {len(pruned)} companies no longer in domains.txt/companies.yml", file=sys.stderr)
            if args.demote_empty_days:
                demoted = demote_empty_boards(conn, now_iso(), args.demote_empty_days)
                if demoted:
                    print(f"released {len(demoted)} companies whose boards have been empty "
                          f"for {args.demote_empty_days}+ days: {', '.join(demoted[:8])}"
                          f"{' ...' if len(demoted) > 8 else ''}", file=sys.stderr)
            archive_bucket = args.archive_bucket or args.bucket
            if args.archive_closed_days and archive_bucket:
                # Before update_meta so the recorded totals describe the
                # snapshot that actually ships, and inside this
                # transaction so a failure anywhere later rolls the
                # deletions back along with everything else.
                import boto3

                import archive
                s3 = boto3.client("s3")
                if archive.due(s3, archive_bucket):
                    result = archive.prune(conn, s3, archive_bucket,
                                           args.archive_closed_days,
                                           _fts_supports_rowid_delete(conn))
                    print(f"archive: {json.dumps(result, default=str)}", file=sys.stderr)
            lap("archive")
            if args.logos and sweep_due:
                n_logos = apply_company_logos(conn, args.logos)
                print(f"logos: {n_logos} companies carry one", file=sys.stderr)
            n_ph = clear_placeholder_logos(conn) if sweep_due else 0
            if n_ph:
                print(f"logos: {n_ph} placeholders cleared", file=sys.stderr)
            # Never fatal. Filling a derived column is a nicety; the
            # merge publishing at all is not, and the first version of
            # this took the merge down with it.
            try:
                n_places = backfill_places(conn) if sweep_due else 0
                if n_places:
                    print(f"places: filled {n_places} rows from their location text", file=sys.stderr)
            except Exception as e:
                print(f"places backfill failed (non-fatal): {e!r}", file=sys.stderr)
            # Box only, and only once a gazetteer has been put beside the
            # database: until then this does nothing, so shipping the code
            # creates no table. Imported here so the scrape Lambdas, which
            # carry this file but never pass --gazetteer, never load it.
            if args.box and sweep_due and args.gazetteer and args.gazetteer.exists():
                try:
                    import location_places
                    done = location_places.backfill(conn, args.gazetteer, now_iso())
                    if done.get("rows"):
                        print(f"location places: {json.dumps(done)}", file=sys.stderr)
                except Exception as e:
                    print(f"location places failed (non-fatal): {e!r}", file=sys.stderr)
            lap("logos+places")
            update_meta(conn, clustering=sweep_due)
            lap("meta")
            if args.box and sweep_due:
                _meta_set(conn, "box_sweep_at", str(time.time()))

        lap("commit")
        known_out = args.known_out or args.out.with_name("known.json")
        n_known = None if args.skip_known else export_known(conn, known_out)
        # Never on the box. A VACUUM of the live file there is minutes of
        # disk with the API running, and since the search index moved to
        # its own file it is also the one event that may renumber jobs'
        # implicit rowids and silently break search (job_filters, the
        # fts_rowid_epoch invariant). The box compacts deliberately, with
        # the epoch bumped and the index rebuilt.
        if not args.box and (not args.skip_vacuum or _mostly_free_pages(conn)):
            conn.execute("VACUUM")
        lap("known+vacuum")
        conn.close()

        print(f"wrote {args.out} ({args.out.stat().st_size} bytes)", file=sys.stderr)

        if not args.bucket:
            return 0

        if not s3_push_conditional(args.bucket, args.key, args.out, etag):
            continue  # someone else won this round -- redo the whole attempt against a fresh pull
        print(f"pushed jobs.db to s3://{args.bucket}/{args.key}", file=sys.stderr)

        if args.skip_known:
            return 0

        if args.known_baseline:
            # Conditional on the live file keep_companies_added_meanwhile
            # read, so a company the batch merge adds between that read and
            # this push is not wiped. On a conflict, start again from this
            # run's own export against the newer live file.
            export = known_out.read_bytes()
            for _ in range(attempts):
                known_out.write_bytes(export)
                kept, live_etag = keep_companies_added_meanwhile(args.bucket, args.known_key, known_out,
                                                                 args.known_baseline, args.resolved,
                                                                 exclude=set(demoted) | set(pruned))
                if s3_push_conditional(args.bucket, args.known_key, known_out, live_etag):
                    break
                print("known.json changed since it was read, reading it again", file=sys.stderr)
            else:
                print(f"known.json kept changing, not pushed after {attempts} attempts", file=sys.stderr)
                return 1
            print(f"known.json: kept {kept} companies added while this run was going", file=sys.stderr)
        else:
            # No baseline means a wholesale replace by design (scrape-fast.yml's manual run).
            s3_push(args.bucket, args.known_key, known_out)
        print(f"pushed known.json ({n_known} companies) to s3://{args.bucket}/{args.known_key}", file=sys.stderr)
        return 0

    print(f"gave up after {attempts} attempts, jobs.db kept changing underneath us", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
