"""Fill in descriptions for open listings whose ATS list endpoint has none.

SmartRecruiters, BambooHR, JazzHR, Breezy and Personio only give a
listing's text one request per job, which the scrape skips on cost
(probe.DESCRIPTION_ATS). On 2026-10-21 that left 287k open listings, a
quarter of the board, with only a title on their page and in the
JobPosting markup Google reads.

Job pages, the API and MCP read the text from descriptions/{job_id}.json
in S3 before the column (api/handler.py _description_from_s3), so this
writes that blob, and puts the text in the search index (jobs_fts) under
the applier's lock, so search and keyword alerts match it. The column
stays empty. Newest listings first, up to --limit a run.

A listing is not asked again once its text is in S3 and the index, or its
source answered for good (gone, or no text). The ids live in DONE, one per line, next to
jobs.db. Timeouts, 429s and 5xx are retried on a later run.

Two timers run it. Every hour, listings posted in the last 3 days, so a
new listing gets its text within the hour. Run once a night only, every
listing first seen after 01:30 UTC stayed title-only until the next
night, and the board shows the newest first (reported 2026-11-24). Once
a night, everything, for the older listings and the retries.

    python box/describe_backfill.py --limit 20000
    python box/describe_backfill.py --days 3 --minutes 45
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "loader"):
    sys.path.insert(0, str(_p))

import probe  # noqa: E402
from descriptions import put_many  # noqa: E402

DB = Path(os.environ.get("DATA_PATH", "/var/lib/otj/jobs.db"))
DONE = DB.with_name("described-ids.txt")
ATS = ("smartrecruiters", "bamboohr", "jazzhr", "breezy", "personio")
MIN_CHARS = 200  # the same line the audit drew: under it the page is title-only
WORKERS = 4
LD_RE = re.compile(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', re.S)


class Gone(Exception):
    """The source answered for good: the listing is gone or has no text."""


def ld_description(html: str) -> str | None:
    """The description from a page's schema.org JobPosting markup."""
    for block in LD_RE.findall(html):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        if isinstance(data, dict):
            data = data.get("@graph", [data])
        for item in data if isinstance(data, list) else []:
            if isinstance(item, dict) and item.get("@type") == "JobPosting" and item.get("description"):
                return item["description"]
    return None


def source(ats: str, url: str, external_id: str) -> tuple[str, str]:
    """(url to fetch, kind) for one listing."""
    if ats == "smartrecruiters":
        token = url.split("/")[3]
        return f"https://api.smartrecruiters.com/v1/companies/{token}/postings/{external_id}", "smartrecruiters"
    if ats == "bamboohr":
        return url.rstrip("/") + "/detail", "bamboohr"
    return url, "page"


def parse(kind: str, body: str) -> str | None:
    """Plain text for the site from one response body, or None."""
    if kind == "smartrecruiters":
        return probe.smartrecruiters_description(json.loads(body))
    if kind == "bamboohr":
        raw = ((json.loads(body).get("result") or {}).get("jobOpening") or {}).get("description")
    else:
        raw = ld_description(body)
    return probe._clean_text(raw) if raw else None


def fetch(sess, row) -> tuple[str, str | None]:
    """(job_id, text). Raises Gone for an answer that will not change;
    any other exception means try again another night."""
    job_id, ats, url, external_id = row
    target, kind = source(ats, url, external_id)
    r = sess.get(target, timeout=20, headers={"Accept": "text/html" if kind == "page" else "application/json"})
    if r.status_code in (404, 410):
        raise Gone(job_id)
    r.raise_for_status()
    text = parse(kind, r.text)
    if not text or len(text) < MIN_CHARS:
        raise Gone(job_id)
    return job_id, text


# Texts are indexed this many at a time, each under the applier's lock.
INDEX_EVERY = 2000


def index(texts: list[tuple[str, str]]) -> set[str]:
    """Put fetched text into the search index, as the loader does when a
    poll carries a description. Returns the ids indexed; none when the
    lock stays busy or the index can't drop a row by rowid, and those are
    fetched again next run. Before 2026-12-08 the text went to S3 only,
    and a keyword alert never matched a third of Israel's listings."""
    if not texts:
        return set()
    from lock import exclusive
    # load_to_sqlite first: it puts api/ on the path job_filters lives on.
    from load_to_sqlite import _fts_supports_rowid_delete, fts_columns, index_description
    from job_filters import attach_fts

    with exclusive("describe", wait=600) as got:
        if not got:
            return set()
        conn = sqlite3.connect(DB, timeout=60)
        conn.row_factory = sqlite3.Row
        try:
            attach_fts(conn, DB, readonly=False)
            # A text-based delete needs the exact text indexed before,
            # and the wrong one corrupts the index.
            if not _fts_supports_rowid_delete(conn):
                print("search index can't delete by rowid, not indexing", file=sys.stderr)
                return set()
            cols = fts_columns(conn)
            with conn:
                for jid, text in texts:
                    index_description(conn, jid, text, None, True, cols)
        finally:
            conn.close()
    return {jid for jid, _ in texts}


def todo(limit: int, done: set[str], since: str = "") -> list[tuple]:
    """Open listings still without text, newest first. since (an ISO date)
    keeps those posted from then on: idx_jobs_open_posted answers that in
    0.35s, against 12.7s to 8 minutes for the whole board (2026-11-24)."""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    try:
        rows = conn.execute(
            f"SELECT id, ats, url, external_id FROM jobs WHERE closed_at IS NULL AND ats IN ({','.join('?' * len(ATS))}) "
            f"AND COALESCE(description_chars, 0) < ? {'AND posted_at >= ?' if since else ''} ORDER BY first_seen DESC",
            (*ATS, MIN_CHARS, *([since] if since else [])),
        ).fetchall()
    finally:
        conn.close()
    return [r for r in rows if r[0] not in done][:limit]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=20000)
    ap.add_argument("--minutes", type=float, default=150, help="stop starting new work after this long")
    ap.add_argument("--days", type=float, help="only listings posted in the last N days")
    args = ap.parse_args()
    bucket = os.environ["DATA_BUCKET"]
    done = set(DONE.read_text().split()) if DONE.exists() else set()
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - args.days * 86400)) if args.days else ""
    rows = todo(args.limit, done, since)
    print(f"{len(rows)} listings to describe ({len(done)} done before)")
    deadline = time.monotonic() + args.minutes * 60
    sess = probe.session()
    counts = {"written": 0, "gone": 0, "retry": 0}

    def one(row):
        if time.monotonic() > deadline:
            return None
        try:
            return fetch(sess, row)
        except Gone:
            counts["gone"] += 1
            return (row[0], None)
        except Exception:  # noqa: BLE001 -- transient, the next run asks again
            counts["retry"] += 1
            return None

    def record(ids):
        if ids:
            with DONE.open("a") as f:
                f.write("".join(f"{i}\n" for i in ids))

    # Uploaded and recorded in batches, so a run stopped halfway keeps
    # what it already fetched. A text is recorded as done only once it
    # is in the index too.
    pending: list[tuple[str, str]] = []
    counts["indexed"] = 0
    for start in range(0, len(rows), 500):
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            results = [r for r in pool.map(one, rows[start:start + 500]) if r]
        texts = {i: t for i, t in results if t}
        landed = put_many(bucket, list(texts.items()))
        counts["written"] += len(landed)
        pending += [(i, texts[i]) for i in landed]
        record({i for i, t in results if t is None})
        stop = time.monotonic() > deadline
        if len(pending) >= INDEX_EVERY or stop or start + 500 >= len(rows):
            indexed = index(pending)
            counts["indexed"] += len(indexed)
            record(indexed)
            pending = []
        if stop:
            break
    print(f"described: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
