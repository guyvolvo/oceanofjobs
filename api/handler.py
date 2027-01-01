"""
Ocean of Jobs API. One Lambda behind CloudFront (/api/* routes here, see
infra/cloudfront.tf).

No framework: a handful of routes over a small SQLite file plus a
DynamoDB table, and an if/elif router is as clear as a micro-framework
without the extra weight.

Job data itself stays read-only, from the batch loader
(loader/load_to_sqlite.py) alone. The write surfaces are all under
/me/: alerts, the profile, and saved jobs. Each is Cognito-authenticated
(see infra/apigateway.tf's JWT authorizer, attached only to those
routes), DynamoDB-backed, and scoped to the caller's own sub claim.
Every other route stays fully public, no auth required, matching this
project's original "no accounts" framing minus the few features that
genuinely needed one -- see PRODUCT.md.
"""

import base64
import hashlib
import hmac
import json
from collections import Counter
from decimal import Decimal
import sqlite3
import traceback

import events
import expensive
import math
import os
import re
from pathlib import Path
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote

import boto3
from boto3.dynamodb.conditions import Key

from aggregates import (scoped_variant_key, company_directory, company_directory_daily, company_profile, compute_facets,
                        compute_scoped_stats, compute_stats, has_board_filters, place_rows, search_companies, search_places,
                        skill_counts, skills_history)
from db import get_connection, status as db_status
from help_page import HELP_HTML
from openapi import spec as openapi_spec
import company_page
import job_page
from listing_text import automation_opt_out
import page_chrome
import account
import ai_answers
import apply
import agent
import attempts
import consent
import unsubscribe_token
import user_files
import dodo
import tokens
import oauth
from profile import (CADENCE, DASHBOARD_ID, HIDDEN_PREFIX, MATCHES_SEEN_ID, PROFILE_ID, SENIORITY, SKILLS,
                     WORKPLACE, clean_profile, empty_profile, not_hidden)
import dashboard
from saved import is_saved_id, job_id_of, saved_id
from skills import extract_labels as extract_skill_labels, spec as skill_spec
from job_filters import (FRESH_CLAUSE, IL_KEYWORDS, MAX_SEARCH_TERMS, bool_param, category_sql,
                         count_index_hint, facet_index_hint, STAFFING_DOMAINS,
                         build_jobs_where, has_fts_index, has_places, has_role_class,
                         is_job_id, relevance_score_sql, salary_source_select, search_mode, search_query,
                         search_terms, skills_score_sql, wanted_city_pairs, wanted_skills)

_alerts_table = boto3.resource("dynamodb").Table(os.environ["ALERTS_TABLE"])

# What build_jobs_where() actually reads -- rejecting anything else at
# creation time catches a typo'd filter key immediately instead of it
# silently matching nothing forever, since the evaluator (alerts.py)
# just feeds this same dict straight into that same function.
_ALLOWED_FILTER_KEYS = {
    "search", "q", "keywords", "ats", "company", "department", "seniority", "location", "country",
    "city", "workplace", "confidence", "israel_only", "include_closed", "include_outdated",
    "min_age_days", "max_age_days", "skills", "ids", "search_mode", "search_exact", "roles",
    "salary_min", "salary_max", "salary_known", "salary_disclosed", "exclude_staffing",
}

# Joining a paid plan's waitlist (POST /me/waitlist). Off until paid plans open.
WAITLIST_OPEN = False

# Best matches: how many days since posting cost one matched skill in the
# ranking. See the sort_key == "match" branch in route_jobs.
MATCH_RECENCY_DAYS = 14

# Relevance: how many days since posting cost RELEVANCE_AGE_PENALTY
# points of search score. Five is the weight of one field match
# (department), so a fortnight of age is worth about one field.
RELEVANCE_RECENCY_DAYS = 14
RELEVANCE_AGE_PENALTY = 5

# The link a Greenhouse listing's Apply button opens. Not the stored url,
# which is the absolute_url Greenhouse reports: for most companies that
# is their own careers site with a ?gh_jid= on it, and whether that page
# can find the job is up to the site. Taboola's cannot. Every one of its
# job links, with or without gh_jid, redirects to its generic jobs list.
# Reported live. Greenhouse's own embedded application page answers for
# every board, checked against Taboola, Navan, JFrog, Lightricks and
# Similarweb, and always shows the job.
#
# Built here rather than only in probe.py, so rows stored before the change
# get the working link as well. Falls back to the stored url when the
# company row has no Greenhouse token (a demoted alias).
GREENHOUSE_APPLY_URL_SQL = """CASE
    WHEN jobs.ats = 'greenhouse' AND jobs.external_id IS NOT NULL AND (
        SELECT c.token FROM companies c WHERE c.domain = jobs.company_domain AND c.ats = 'greenhouse'
    ) IS NOT NULL
    THEN 'https://job-boards.greenhouse.io/embed/job_app?for=' || (
        SELECT c.token FROM companies c WHERE c.domain = jobs.company_domain AND c.ats = 'greenhouse'
    ) || '&token=' || jobs.external_id
    ELSE jobs.url END AS url"""


def _job_column(conn, name: str) -> str:
    """A loader-added jobs column (load_to_sqlite._NEW_COLUMNS), NULL until
    it exists. Code ships before the next apply migrates the file."""
    try:
        has = any(r[1] == name for r in conn.execute("PRAGMA table_info(jobs)"))
    except Exception:
        has = False
    return name if has else f"NULL AS {name}"


def _reopened_select(conn) -> str:
    """reopened_at, and NULL already means what the column says before it
    has seen a listing come back."""
    return _job_column(conn, "reopened_at")


def _repost_select(conn) -> str:
    """Workday re-datings the loader counted (_WORKDAY_REPOST), and the
    date the first one replaced."""
    return f"{_job_column(conn, 'reposts')}, {_job_column(conn, 'first_posted_at')}"


def _confirmed_open_select(conn) -> str:
    """When a read of an open listing's board last succeeded. last_seen
    stays put on a 304 and companies.last_checked does not. Not
    board_observed.observed_at, which is stamped on failed reads too.
    A failed read leaves it at the last good read; board_error and the
    stale confidence say the read failed (#131). NULL when closed or when
    the company row is on another board. One primary-key lookup per row,
    like logo_url."""
    if not all(_has_company_column(conn, c) for c in ("ats", "last_checked")):
        return "NULL AS confirmed_open_at"
    return ("(SELECT c.last_checked FROM companies c WHERE c.domain = jobs.company_domain AND c.ats = jobs.ats"
            " AND jobs.closed_at IS NULL) AS confirmed_open_at")


def _board_error_select(conn) -> str:
    """Why the last read of the company's board failed, for the job page.
    NULL when the company row is on another board: a Workday job at
    pwc.com must not show the niloosoft board's error."""
    if not all(_has_company_column(conn, c) for c in ("ats", "error")):
        return "NULL AS board_error"
    return "(SELECT error FROM companies WHERE domain = jobs.company_domain AND ats = jobs.ats) AS board_error"


# An open listing whose board has not been read successfully for longer
# than this is not called verified (#134: Check Point's 312 listings said
# verified for 67 days after its site moved).
STALE_BOARD_DAYS = 3


def _confidence_select(conn) -> str:
    """confidence, as 'stale' for an open verified listing whose board's
    last good read is over STALE_BOARD_DAYS old, and that read's time as
    board_checked_at. companies.last_checked moves only on good reads,
    unchanged ones included (#116, #123). NULL, and confidence as stored,
    when the company row is on another board. One primary-key lookup per
    row, like confirmed_open_at. board_error rides along, so the REST
    routes say when the latest read failed."""
    if not all(_has_company_column(conn, c) for c in ("ats", "last_checked")):
        return f"confidence, NULL AS board_checked_at, {_board_error_select(conn)}"
    board = ("(SELECT c.last_checked FROM companies c"
             " WHERE c.domain = jobs.company_domain AND c.ats = jobs.ats)")
    return (f"CASE WHEN confidence = 'verified' AND closed_at IS NULL"
            f" AND julianday('now') - julianday({board}) > {STALE_BOARD_DAYS}"
            f" THEN 'stale' ELSE confidence END AS confidence, {board} AS board_checked_at, {_board_error_select(conn)}")


def _apply_url_select(conn) -> str:
    # Same deploy-skew guard as company_name and logo_url: a snapshot or a
    # test database without the companies columns gets the stored url.
    try:
        has_external_id = any(r[1] == "external_id" for r in conn.execute("PRAGMA table_info(jobs)"))
    except Exception:
        has_external_id = False
    if has_external_id and _has_company_column(conn, "token") and _has_company_column(conn, "ats"):
        return GREENHOUSE_APPLY_URL_SQL
    return "url"

# How long CloudFront may serve a cached answer, as distinct from how
# long a browser may. Kept below the interval at which the underlying
# snapshot can change, so a reader never sees an answer older than the
# data could be.
EDGE_CACHE_SECONDS = 180
# Listing and company pages at the edge: six hours. A crawler walking the
# sitemap asked for 70 to 95 of them a minute, each a miss at ten
# minutes, and the box answered every one (2026-10-02). Nothing clears a
# page when its listing closes, since CloudFront charges per path and
# thousands close a day, so a closed listing can look open on its own
# page for up to six hours. The board, search and alerts stay
# authoritative; these pages are eventually consistent within that.
# infra/cloudfront.tf's job_page policy allows up to this.
PAGE_EDGE_SECONDS = 6 * 3600

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "content-type",
}

MAX_OFFSET = 10_000

SORT_COLUMNS = {
    "age": "posted_at",
    "company": "company_domain",
    "title": "title",
    "location": "location",
    "ats": "ats",
}

# IL_KEYWORDS/FRESH_CLAUSE/BOARD_MAX_AGE_DAYS now live in job_filters.py --
# shared with the alert evaluator, which needs the exact same matching
# logic, not a second copy that quietly drifts from this one.


def route_company_page(domain: str):
    """GET /company/{domain}: the employer's own HTML page (api/company_page.py)."""
    domain = domain.lower().strip("/")
    if not company_page.is_domain(domain):
        return _html_response(404, company_page.render_missing(domain), cache_seconds=60,
                              extra_headers={"X-Robots-Tag": "noindex"})
    conn = get_connection()
    ccols = {r[1] for r in conn.execute("PRAGMA table_info(companies)")}
    pick = ", ".join(c for c in ("domain", "ats", "error", "first_seen", "company_name", "logo_url") if c in ccols)
    # NOCASE: a handful of domains are stored with capitals
    # (ServiceNow.com, 642 open jobs), and the URL is lowercased above,
    # so an exact match 404'd every one of them.
    row = conn.execute(f"SELECT {pick} FROM companies WHERE domain = ? COLLATE NOCASE", (domain,)).fetchone()
    company = dict(row) if row else None
    if company:
        domain = company["domain"]
    status = company_page.status_for(company)
    if status == 404:
        return _html_response(404, company_page.render_missing(domain), cache_seconds=60,
                              extra_headers={"X-Robots-Tag": "noindex"})
    if status == 301:
        target = company_page.redirect_target(company)
        return _html_response(301, company_page.render_redirect(target), cache_seconds=3600,
                              extra_headers={"Location": company_page.canonical_url(target)})
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    place_select = "country, city" if {"country", "city"} <= cols else "NULL AS country, NULL AS city"
    jobs = [dict(r) for r in conn.execute(
        f"""
        SELECT id, title, location, department, seniority, workplace_type, posted_at, first_seen, {place_select}
        FROM jobs
        WHERE company_domain = ? AND closed_at IS NULL AND {FRESH_CLAUSE}
        ORDER BY posted_at IS NULL, datetime(posted_at) DESC, datetime(first_seen) DESC, id
        LIMIT ?
        """, (domain, company_page.MAX_LISTED + 1)).fetchall()]
    # The rows stop at MAX_LISTED + 1, so past that the page needs the
    # real number (Domino's has 26,000). idx_jobs_open_facets carries
    # company_domain, posted_at and closed_at, so the count walks it and
    # reads no table rows. Named, so the planner cannot take an index
    # without posted_at (idx_jobs_open_company) and read every row.
    n_open = len(jobs)
    if n_open > company_page.MAX_LISTED:
        hint = " INDEXED BY idx_jobs_open_facets" if has_fts_index(conn).facets_index else ""
        n_open = conn.execute(
            f"SELECT COUNT(*) FROM jobs{hint} WHERE company_domain = ? AND closed_at IS NULL AND {FRESH_CLAUSE}",
            (domain,)).fetchone()[0]
    total, since, closed = conn.execute(
        "SELECT COUNT(*), MIN(first_seen), SUM(closed_at IS NOT NULL) FROM jobs WHERE company_domain = ?", (domain,)).fetchone()
    last_open = None
    if not jobs:
        last_open = conn.execute(
            "SELECT MAX(closed_at) FROM jobs WHERE company_domain = ?", (domain,)).fetchone()[0]
    # The last four weeks of arrivals, open or since closed, for the
    # tiles and the chart; one read of the company's rows by index.
    now = datetime.now(timezone.utc)
    arrivals = conn.execute(
        "SELECT first_seen, posted_at FROM jobs WHERE company_domain = ? AND first_seen >= ?",
        (domain, (now - timedelta(days=35)).isoformat())).fetchall()
    recent = [r[0] for r in arrivals]
    # New by the earliest date a row has, so a board read for the first
    # time is not all new this week (#140). Day precision is enough here.
    earliest = [min(t for t in r if t) for r in arrivals]
    week_ago, two_weeks = (now - timedelta(days=7)).isoformat(), (now - timedelta(days=14)).isoformat()
    # The most common category among the open rows already fetched: a
    # GROUP BY over the company's rows would read each one from the
    # table (Domino's has 26,000), for a line under the name.
    cats = Counter(j.get("category") for j in jobs if j.get("category"))
    facts = {"open": n_open, "total": total or 0, "since":(since or company.get("first_seen") or "")[:10], "last_open": last_open,
             "closed": closed or 0, "new_7d": sum(1 for t in earliest if t >= week_ago),
             "new_prev_7d": sum(1 for t in earliest if two_weeks <= t < week_ago),
             "weeks": company_page.week_buckets(recent, now),
             "category": cats.most_common(1)[0][0] if cats else None}
    extra = None if jobs else {"X-Robots-Tag": "noindex"}
    # Same ten minutes at the edge as a listing's page: the page changes
    # as roles open and close, and the sitemap carries the lastmod.
    return _html_response(200, company_page.render(company, jobs, facts), cache_seconds=600, edge_seconds=PAGE_EDGE_SECONDS,
                          extra_headers=extra)


def route_job_page(job_id: str):
    """GET /job/{id}: the listing as its own HTML page (api/job_page.py).

    Its own query rather than route_job_detail's, because the page shows
    salary and the derived place columns that the JSON route leaves out,
    and because the JSON route's shape is a public surface that should
    not grow to serve a page.
    """
    if not is_job_id(job_id):
        return _html_response(404, job_page.render_missing(404, job_id), cache_seconds=60,
                              extra_headers={"X-Robots-Tag": "noindex"})
    conn = get_connection()
    company_name_select = (
        "(SELECT company_name FROM companies WHERE domain = jobs.company_domain) AS company_name"
        if _has_company_name(conn) else "NULL AS company_name"
    )
    logo_select = (
        "(SELECT logo_url FROM companies WHERE domain = jobs.company_domain) AS logo_url"
        if _has_company_column(conn, "logo_url") else "NULL AS logo_url"
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    place_select = "country, city" if {"country", "city"} <= cols else "NULL AS country, NULL AS city"
    row = conn.execute(
        f"""
        SELECT id, company_domain, ats, external_id, title, location, department,
               {category_sql(conn)} AS category, seniority, workplace_type,
               {_apply_url_select(conn)}, posted_at, description, first_seen, last_seen, closed_at,
               salary_text, salary_is_estimate, {salary_source_select(conn)}, {place_select},
               {company_name_select}, {logo_select}, {"role_class" if has_role_class(conn) else "NULL AS role_class"},
               {_confirmed_open_select(conn)}, {_board_error_select(conn)}, {_repost_select(conn)}
        FROM jobs WHERE id = ?
        """,
        (job_id,),
    ).fetchone()
    job = dict(row) if row else None
    status = job_page.status_for(job)
    if status != 200:
        return _html_response(status, job_page.render_missing(status, job_id), cache_seconds=60,
                              extra_headers={"X-Robots-Tag": "noindex"})
    blob = _description_from_s3(job_id)
    if blob:
        job["description"] = blob
    extra = {"X-Robots-Tag": "noindex"} if job.get("closed_at") else None
    sidebar = _job_page_sidebar(conn, job) if not job.get("closed_at") else None
    if sidebar is not None:
        sidebar["role_links"] = _role_links(job)
    # Ten minutes at the edge: a listing's page changes when it closes,
    # and the sitemap tells crawlers about new ones, so nothing here
    # needs the API's three-minute window.
    return _html_response(200, job_page.render(job, extra=sidebar), cache_seconds=600, edge_seconds=PAGE_EDGE_SECONDS, extra_headers=extra)


_role_pages = {"mtime": None, "paths": frozenset()}


def _role_links(job) -> list[tuple[str, str]]:
    """Up to four role pages for a listing: its role in its country,
    remote if it is, then worldwide. Only pages the last sitemap build
    made indexable (role-pages.json beside the database), so a job page
    never links to a thin or missing one."""
    path = Path(os.environ.get("DATA_PATH") or "/var/lib/otj/jobs.db").with_name("role-pages.json")
    try:
        mtime = path.stat().st_mtime
        if mtime != _role_pages["mtime"]:
            _role_pages.update(mtime=mtime, paths=frozenset(json.loads(path.read_text())))
    except (OSError, ValueError):
        return []
    import role_pages
    code = (job.get("country") or "").split(",")[0]
    country = next((p[0] for p in role_pages.PLACES[2:] if p[1] == code), None)
    out = []
    for role in role_pages.roles_for(job.get("title") or "")[:2]:
        for place in [country, "remote" if job.get("workplace_type") == "remote" else None, ""]:
            href = role_pages.path_for(role, place) if place is not None else None
            if href and href in _role_pages["paths"] and len(out) < 4 and href not in (h for h, _ in out):
                out.append((href, role_pages.heading(role, place) + ("" if place else " worldwide")))
    return out


def _job_page_sidebar(conn, job) -> dict:
    """What the listing page shows beside the text: how many roles the
    company has open and three of them, and three roles like this one.

    Every query here is bounded, because a job page is served to
    crawlers at any id, cached or not, while the applier may be writing.
    The company count and its three newest rows are walks of the open
    company index (first_seen is in it; posted_at is not). The similar
    roles come from the newest 300 index entries of the same category
    and role verdict in the last two weeks, then filtered by country and
    company in Python-sized numbers: the unbounded form read every open
    row of the category from the table (134,000 for Software
    Engineering) and sorted them, 0.4s warm and seconds cold."""
    domain = job.get("company_domain") or ""
    pick = "id, title, company_domain, city, location, posted_at, first_seen"
    name_sel = ("(SELECT company_name FROM companies WHERE domain = jobs.company_domain) AS company_name"
                if _has_company_name(conn) else "NULL AS company_name")
    logo_sel = ("(SELECT logo_url FROM companies WHERE domain = jobs.company_domain) AS logo_url"
                if _has_company_column(conn, "logo_url") else "NULL AS logo_url")
    out = {"company_open": 0, "company_jobs": [], "similar": [], "company_category": job.get("category")}
    try:
        # Per company: the open count, how many arrived this week, its
        # seven newest rows (the current listing left out, six remain),
        # and where its open jobs are, in which fields, how many remote.
        # Index walks and seven row reads, once per company per ten minutes.
        def company_part():
            n = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE company_domain = ? AND closed_at IS NULL", (domain,)).fetchone()[0]
            week = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
            new_7d = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE company_domain = ? AND closed_at IS NULL AND first_seen >= ?", (domain, week)).fetchone()[0]
            rows = [dict(r) for r in conn.execute(
                f"SELECT {pick}, {name_sel}, {logo_sel} FROM jobs WHERE company_domain = ? AND closed_at IS NULL "
                "ORDER BY first_seen DESC LIMIT 7", (domain,)).fetchall()]
            # Counted from idx_jobs_open_facets alone (company, city,
            # category and workplace are all in it): no row reads.
            hint = ("INDEXED BY idx_jobs_open_facets" if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_jobs_open_facets'").fetchone() else "")
            def top(col):
                c = Counter()
                for v, k in conn.execute(f"SELECT {col}, COUNT(*) FROM jobs {hint} WHERE company_domain = ? AND closed_at IS NULL "
                                         f"AND {col} IS NOT NULL AND {col} != '' GROUP BY {col} ORDER BY 2 DESC LIMIT 12", (domain,)):
                    c[v.split(",")[0].strip()] += k
                return [x for x in c.most_common(3) if x[0]]
            remote = conn.execute(f"SELECT COUNT(*) FROM jobs {hint} WHERE company_domain = ? AND closed_at IS NULL "
                                  "AND workplace_type = 'remote'", (domain,)).fetchone()[0]
            snapshot = {"open": n, "new_7d": new_7d, "cities": top("city"), "teams": top("category"), "remote": remote}
            return n, rows, snapshot
        n, rows, snapshot = _sidebar_cached(("company", domain), company_part)
        out["company_open"] = n
        out["company_jobs"] = [r for r in rows if r["id"] != job["id"]][:6]
        out["company_snapshot"] = snapshot

        category = job.get("category")
        country = (job.get("country") or "").split(",")[0]
        caps = has_fts_index(conn)
        if category and country and caps.category_col and caps.board_indexes:
            role = job.get("role_class")

            # Per category, role verdict and country: the newest dozen,
            # from which this company's own are left out per page. A
            # crawler walks thousands of listings that share a few dozen
            # of these, and each miss reads up to 300 rows from disk.
            def similar_part():
                since = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat(timespec="seconds")
                return [dict(r) for r in conn.execute(
                    f"SELECT {pick}, {name_sel}, {logo_sel} FROM jobs WHERE id IN ("
                    "  SELECT id FROM jobs INDEXED BY idx_jobs_open_category WHERE closed_at IS NULL AND category = ? "
                    "  AND role_class IS ? AND posted_at >= ? ORDER BY posted_at DESC LIMIT 300) "
                    "AND (',' || COALESCE(country, '') || ',') LIKE ? "
                    "ORDER BY posted_at DESC LIMIT 12",
                    (category, role, since, f"%,{country},%")).fetchall()]
            pool = _sidebar_cached(("similar", category, role, country), similar_part)
            out["similar"] = [r for r in pool if r["company_domain"] != domain][:6]
    except Exception as e:  # noqa: BLE001 - the sidebar is a nicety; the page is not
        print(f"job page sidebar: {e!r}")
    return out


# The job page sidebar's queries, kept per worker for ten minutes. Since
# the redesign, a crawler walking the sitemap has asked for 70 to 95
# listing pages a minute, every one a miss at the edge because each URL
# is different, and their sidebar reads were competing with the applier
# for the disk (2026-10-02). The pages share their companies and their
# category, role and country far more than they share URLs.
_SIDEBAR_CACHE: dict = {}
_SIDEBAR_TTL_S = 600
_SIDEBAR_MAX = 5000
_sidebar_lock = threading.Lock()


def _sidebar_cached(key, compute):
    now = time.monotonic()
    with _sidebar_lock:
        hit = _SIDEBAR_CACHE.get(key)
        if hit and now - hit[0] < _SIDEBAR_TTL_S:
            return hit[1]
    value = compute()
    with _sidebar_lock:
        if len(_SIDEBAR_CACHE) >= _SIDEBAR_MAX:
            _SIDEBAR_CACHE.clear()
        _SIDEBAR_CACHE[key] = (now, value)
    return value


def lambda_handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    if method == "OPTIONS":
        return _response(204, "")

    path = event.get("rawPath") or "/"
    expensive.start_request()
    # The one route this Lambda serves outside /api: a listing's own HTML
    # page. Before the prefix strip, since it has no prefix.
    if path.startswith("/job/") and len(path) > len("/job/"):
        try:
            return route_job_page(path[len("/job/"):].split("?")[0])
        except Exception as e:  # noqa: BLE001 -- a page must answer, not 502
            print(f"job page failed: {e!r}")
            return _html_response(500, job_page.render_missing(404, ""), extra_headers={"X-Robots-Tag": "noindex"})
    if path.startswith("/company/") and len(path) > len("/company/"):
        try:
            with expensive.guard("company_page"):
                return route_company_page(path[len("/company/"):].split("?")[0])
        except expensive.Busy:
            return _busy_response("text/html; charset=utf-8")
        except Exception as e:  # noqa: BLE001
            print(f"company page failed: {e!r}")
            return _html_response(500, company_page.render_missing(""), extra_headers={"X-Robots-Tag": "noindex"})
    # A company's logo, at its own path rather than under /api/, because
    # Cloudflare rate-limits /api/* per address and a page shows fifty
    # of these. /api/logo/ below still answers, for mail already sent.
    if path.startswith("/logo/") and len(path) > len("/logo/"):
        return route_company_logo(path[len("/logo/"):])
    if path.startswith("/api"):
        path = path[4:] or "/"
    params = _query_params(event)
    if "roles" in params and not has_role_class(get_connection()):
        params.pop("roles")  # a snapshot from before the verdict column: every role, not an error

    try:
        if path == "/help":
            # The one non-JSON route this Lambda serves -- see
            # help_page.py's own docstring for why it lives here instead
            # of as a static frontend page.
            #
            # 300s, down from 3600. The old value came with the reasoning
            # that this content "only changes on a deploy, not with the
            # data underneath it", which was fair while the page changed
            # once in months. It changed three times in one session on
            # 2026-09-16, and every time the edge went on serving the
            # previous copy while the origin was already correct:
            # measured at Age 1140 on a page two versions behind, with
            # max_ttl on the /api/* behavior at 3600 to match. An hour of
            # showing people the wrong documentation is a bad trade for
            # the few Lambda invocations it saves on a page almost nobody
            # loads twice.
            return _html_response(200, HELP_HTML, cache_seconds=300)
        if path == "/openapi.json":
            # The document /help renders, and a fetchable description in
            # its own right: a client generator wants this, not the page.
            # Same 300s as the page, and for the same reason -- both
            # change on a deploy and an hour of serving the previous
            # copy is an hour of documenting an API that has moved.
            return _response(200, json.dumps(openapi_spec()), cache_seconds=300)
        if path == "/jobs":
            # A sort on a column with no index is a full pass, like a search;
            # so are q (LIKE '%x%') and location (no index).
            if ((params.get("search") or "").strip() or (params.get("keywords") or "").strip()
                    or (params.get("q") or "").strip() or params.get("location")
                    or params.get("sort") in ("company", "title", "location", "ats")):
                with expensive.guard("search"):
                    return _response(200, json.dumps(route_jobs(params), default=str), cache_seconds=60)
            return _response(200, json.dumps(route_jobs(params), default=str), cache_seconds=60)
        if path == "/jobs/skill_counts":
            try:
                return _response(200, json.dumps(skill_counts(get_connection(), params)), cache_seconds=600)
            except ValueError as e:
                return _response(400, json.dumps({"error": str(e)}))
        if path == "/jobs/history":
            # Before /jobs/<id>, which would read "history" as an id.
            try:
                return _response(200, json.dumps(skills_history(get_connection(), params)), cache_seconds=600)
            except ValueError as e:
                return _response(400, json.dumps({"error": str(e)}))
        if path.startswith("/jobs/") and len(path) > len("/jobs/"):
            job = route_job_detail(path[len("/jobs/"):])
            if job is None:
                return _response(404, json.dumps({"error": "no job with that id"}))
            return _response(200, json.dumps(job, default=str), cache_seconds=60)
        if path == "/places/search":
            # The Location box past the 40 countries the facet carries.
            with expensive.guard("directory"):
                return _response(200, json.dumps(search_places(get_connection(), params), default=str),
                                 cache_seconds=60)
        if path == "/companies/search":
            # Before /companies. Cached at the edge like the facets: the
            # same question from the next visitor gets the same answer.
            with expensive.guard("directory"):
                return _response(200, json.dumps(search_companies(get_connection(), params), default=str),
                                 cache_seconds=60)
        if path == "/companies/directory":
            # The /companies page's list: cached at the edge like the
            # facets, since every visitor's first question is the same.
            # The page's first request, everywhere, reads the daily
            # per-company counts (company_directory_daily); a country is
            # counted live.
            # Only what the page sends. Anything else used to drop the
            # request off the daily path onto the live count of 1.2M rows:
            # a junk parameter was a 25 s 503 for anyone (2026-10-20).
            params = {k: v for k, v in params.items() if k in ("confidence", "country", "name")}
            if "name" in params and params.get("confidence") == "all":
                # The page's search past its top 500. Names are matched in
                # the daily table (20,000 rows); in a country, only those
                # matches are then counted live. Two characters at least,
                # as search_companies asks.
                name = str(params["name"]).strip().lower()[:60]
                found = company_directory_daily(get_connection(), limit=50 if not params.get("country") else 200,
                                                name=name) if len(name) >= 2 else None
                if found and params.get("country"):
                    found = company_directory(get_connection(), {"confidence": "all", "country": params["country"]},
                                              limit=50, domains=[c["domain"] for c in found["companies"]])
                return _response(200, json.dumps(found or {"companies": []}, default=str), cache_seconds=300,
                                 edge="s-maxage=3600, stale-while-revalidate=86400")
            if set(params) <= {"confidence"} and params.get("confidence") == "all":
                daily = company_directory_daily(get_connection())
                if daily is not None:
                    # The daily counts move once a day, so the edge keeps
                    # them an hour and serves the old copy while it fetches
                    # a new one: a miss here was 20s on a busy box
                    # (2026-10-16), the whole of the page's first paint.
                    return _response(200, json.dumps(daily, default=str), cache_seconds=300,
                                     edge="s-maxage=3600, stale-while-revalidate=86400")
            return _response(200, json.dumps(company_directory(get_connection(), params), default=str),
                             cache_seconds=300)
        if path == "/companies":
            return _response(200, json.dumps(route_companies(params), default=str), cache_seconds=60)
        if path.startswith("/companies/") and len(path) > len("/companies/"):
            profile = company_profile(get_connection(), path[len("/companies/"):].strip("/").lower())
            if profile is None:
                return _response(404, json.dumps({"error": "no company with that domain"}))
            return _response(200, json.dumps(profile, default=str), cache_seconds=300)
        if path == "/stats":
            return _response(200, json.dumps(route_stats(params), default=str), cache_seconds=60)
        if path == "/facets":
            return _response(200, json.dumps(route_facets(params), default=str), cache_seconds=60)
        if path == "/health":
            return _response(200, json.dumps(route_health(), default=str), cache_seconds=60)
        if path == "/contact":
            if method != "POST":
                return _response(405, json.dumps({"error": "method not allowed"}))
            status, body = route_contact(json.loads(event.get("body") or "{}"))
            return _response(status, json.dumps(body))
        if path.startswith("/logo/") and len(path) > len("/logo/"):
            # A company's logo, served from this domain: what the alert
            # mail's tiles point at (alerts.hosted_logo), since a mail that
            # loads images from thirty companies' own servers is a mail
            # that leaks who opened it, and half of them refuse hot-links.
            return route_company_logo(path[len("/logo/"):])
        if path == "/alerts/unsubscribe":
            # The List-Unsubscribe target in every alert mail (alerts.py's
            # _mail_headers): a POST turns the one alert off, no session
            # needed, on the strength of the signature in the URL. A GET
            # is a person who followed the link: a page with the button.
            # That button's POST comes from a browser, which asks for
            # HTML and gets a page; a mail client's one-click POST and a
            # script get the JSON.
            q = _query_params(event)
            if method == "POST":
                status, body = route_unsubscribe(q.get("u"), q.get("a"), q.get("t"))
                accept = {k.lower(): v for k, v in (event.get("headers") or {}).items()}.get("accept") or ""
                if "text/html" in accept:
                    return _html_response(status, unsubscribed_page(status, body),
                                          extra_headers={"X-Robots-Tag": "noindex"})
                return _response(status, json.dumps(body))
            if method == "GET":
                return _html_response(200, unsubscribe_page(q.get("u"), q.get("a"), q.get("t")),
                                      extra_headers={"X-Robots-Tag": "noindex"})
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path == "/event":
            # An anonymous count for the growth dashboard (api/events.py).
            # Nothing is stored about the caller; the answer has no body.
            if method != "POST":
                return _response(405, json.dumps({"error": "method not allowed"}))
            q = _query_params(event)
            if not events.record(q.get("e") or "", term=q.get("q")):
                return _response(400, json.dumps({"error": "unknown event"}))
            resp = _response(204, "")
            resp["headers"]["Cache-Control"] = "no-store"
            return resp
        if path == "/waitlist":
            # Places left on the capped waitlists: numbers only, for the pricing counter.
            return _response(200, json.dumps(consent.counts(_alerts_table)), cache_seconds=30)
        if path == "/pipeline-status":
            return _response(200, json.dumps(route_pipeline_status(), default=str))
        if path == "/geo":
            # Per-viewer, so never cached. CloudFront's /api/geo behavior
            # does not cache it, but the Cloudflare Worker caches any GET
            # with no Authorization header unless the origin says no-store.
            resp = _response(200, json.dumps(route_geo(event)))
            resp["headers"]["Cache-Control"] = "no-store"
            return resp
        if path in ("/me/storage", "/me/storage/secrets", "/me/cv"):
            # The extension's settings on the account (user_files.py). The
            # secrets go back only to the extension's own token; the website
            # learns that they exist, never what they are.
            claims = _authenticated_claims(event)
            uid = claims["sub"]
            extension = claims.get("token_use") == "ooj" and claims.get("scope") == "extension"
            body = json.loads(event.get("body") or "{}") if method in ("PUT", "POST") else {}
            try:
                if path == "/me/storage":
                    if method == "GET":
                        # user: the extension checks whose token it holds before
                        # it uploads this browser's CV and secrets (syncStorage).
                        return _response(200, json.dumps({**user_files.view(_alerts_table, uid), "user": uid}))
                    if method == "PUT":
                        return _response(200, json.dumps(user_files.set_mode(_alerts_table, uid, str(body.get("mode") or ""),
                                                                             consent=body.get("consent") is True)))
                    if method == "DELETE":
                        user_files.forget(_alerts_table, uid)  # deleting the account
                        return _response(204, "")
                elif path == "/me/storage/secrets":
                    if not extension:
                        return _response(403, json.dumps({"error": "Only the extension can read or change these."}))
                    if method == "GET":
                        resp = _response(200, json.dumps(user_files.get_secrets(_alerts_table, uid)))
                        resp["headers"]["Cache-Control"] = "no-store"
                        return resp
                    if method == "PUT":
                        return _response(200, json.dumps(user_files.put_secrets(_alerts_table, uid, body)))
                else:
                    if method == "GET":
                        cv = user_files.get_cv(_alerts_table, uid)
                        if not cv:
                            return _response(404, json.dumps({"error": "No resume on your account."}))
                        resp = _response(200, json.dumps(cv))
                        resp["headers"]["Cache-Control"] = "no-store"
                        return resp
                    if method == "PUT":
                        return _response(200, json.dumps(user_files.put_cv(_alerts_table, uid, body)))
                    if method == "DELETE":
                        return _response(200, json.dumps(user_files.delete_cv(_alerts_table, uid)))
            except user_files.NotReady as e:
                return _response(503, json.dumps({"error": str(e), "code": "not_ready", "retryable": False}))
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path == "/me/billing" and method == "GET":
            # The Billing tab on /account: what the account pays for, from our rows.
            return _response(200, json.dumps(dodo.state(_alerts_table, _authenticated_claims(event)["sub"])))
        if path in ("/me/checkout", "/me/billing"):
            # Buying a plan and managing it (dodo.py): links to Dodo's
            # hosted checkout and customer portal, for the signed-in account.
            if method != "POST":
                return _response(405, json.dumps({"error": "method not allowed"}))
            claims = _authenticated_claims(event)
            try:
                if path == "/me/checkout":
                    plan = str(json.loads(event.get("body") or "{}").get("plan") or "")
                    out = dodo.checkout(_alerts_table, claims["sub"], claims.get("email") if email_is_verified(claims) else None, plan)
                else:
                    out = dodo.portal(_alerts_table, claims["sub"])
            except dodo.DodoError as e:
                print(f"dodo: {e}")
                return _response(503, json.dumps({"error": "Couldn't reach the payment provider. Try again in a minute.", "retryable": True}))
            resp = _response(400 if "error" in out else 200, json.dumps(out))
            resp["headers"]["Cache-Control"] = "no-store"
            return resp
        if path == "/me/consent":
            # Agreeing to the terms (the sign-in window or the prompt), and
            # what the website needs to know about it.
            claims = _authenticated_claims(event)
            if method == "GET":
                return _response(200, json.dumps(consent.state(_alerts_table, claims["sub"])))
            if method == "POST":
                body = json.loads(event.get("body") or "{}")
                out = consent.agree(_alerts_table, claims["sub"], newsletter=body.get("newsletter") is True,
                                    via=str(body.get("via") or "signin"),
                                    email=claims.get("email") if email_is_verified(claims) else None)
                return _response(200, json.dumps(out))
            if method == "DELETE":
                consent.forget(_alerts_table, claims["sub"])  # deleting the account
                return _response(204, "")
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path == "/me/account":
            # Deleting the account (account.py): all of it, here, in one request.
            claims = _authenticated_claims(event)
            if method != "DELETE":
                return _response(405, json.dumps({"error": "method not allowed"}))
            if _token_origin(event):
                return _response(403, json.dumps({"error": "this personal access token cannot use this route"}))
            account.request(_alerts_table, claims["sub"], claims.get("cognito:username") or claims["sub"])
            try:
                done = account.run(_alerts_table, claims["sub"])
            except Exception:  # noqa: BLE001 -- recorded above, so the sweep finishes it
                traceback.print_exc()
                return _response(503, json.dumps({"deleted": False, "retryable": True,
                                                  "error": "Couldn't finish deleting your account. Try again."}))
            if not done:
                return _response(202, json.dumps({"deleted": False, "pending": True, "minutes": account.SWEEP_MINUTES}))
            return _response(200, json.dumps({"deleted": True}))
        if path == "/me/email":
            # The newsletter switch in account settings.
            claims = _authenticated_claims(event)
            if method == "PUT":
                body = json.loads(event.get("body") or "{}")
                if not isinstance(body.get("newsletter"), bool):
                    return _response(400, json.dumps({"error": "newsletter must be true or false"}))
                consent.set_newsletter(_alerts_table, claims["sub"], body["newsletter"], source="settings",
                                       email=claims.get("email") if email_is_verified(claims) else None)
                return _response(200, json.dumps(consent.state(_alerts_table, claims["sub"])))
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path == "/admin/waitlist" and method == "POST":
            # The CRM's waitlist changes, signed with a key only it and
            # this server can make (_admin_signed); everything else 404s.
            if not _admin_signed(event):
                return _response(404, json.dumps({"error": "not found"}))
            body = json.loads(event.get("body") or "{}")
            op, uid, plan = body.get("op"), str(body.get("user_id") or ""), str(body.get("plan") or "")
            try:
                if op == "remove":
                    consent.remove_from_waitlist(_alerts_table, uid, plan)
                elif op == "move":
                    consent.move_waitlist(_alerts_table, uid, plan)
                elif op == "mark":
                    consent.mark_waitlist(_alerts_table, uid, plan, str(body.get("status") or ""))
                elif op == "cap":
                    consent.set_cap(_alerts_table, body.get("cap"))
                else:
                    return _response(400, json.dumps({"error": "unknown op"}))
            except consent.WaitlistFull as e:
                return _response(409, json.dumps({"error": str(e), "code": "waitlist_full"}))
            except ValueError as e:
                return _response(400, json.dumps({"error": str(e)}))
            resp = _response(200, json.dumps({"ok": True, "counts": consent.counts(_alerts_table)}))
            resp["headers"]["Cache-Control"] = "no-store"
            return resp
        if path == "/me/waitlist":
            # A paid plan's waitlist. Closed: the site offers no sign-up
            # until paid plans open (WAITLIST_OPEN).
            claims = _authenticated_claims(event)
            if method == "POST" and not WAITLIST_OPEN:
                return _response(403, json.dumps({"error": "The waitlist is closed.", "code": "waitlist_closed"}))
            if method == "POST":
                body = json.loads(event.get("body") or "{}")
                try:
                    out = consent.join_waitlist(_alerts_table, claims["sub"], str(body.get("plan") or ""),
                                                email=claims.get("email") if email_is_verified(claims) else None)
                except consent.WaitlistFull as e:
                    return _response(409, json.dumps({"error": str(e), "code": "waitlist_full"}))
                return _response(200, json.dumps(out))
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path == "/me/profile":
            claims = _authenticated_claims(event)
            if method == "GET":
                return _response(200, json.dumps(route_get_profile(claims["sub"]), default=str))
            if method == "PUT":
                body = json.loads(event.get("body") or "{}")
                return _response(200, json.dumps(route_put_profile(claims["sub"], body), default=str))
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path == "/me/dashboard":
            claims = _authenticated_claims(event)
            if method != "GET":
                return _response(405, json.dumps({"error": "method not allowed"}))
            return _response(200, json.dumps(route_dashboard(claims["sub"], bool_param(params, "refresh")), default=str))
        if path == "/me/alerts":
            claims = _authenticated_claims(event)
            if method == "GET":
                return _response(200, json.dumps(route_list_alerts(claims["sub"]), default=str))
            if method == "POST":
                body = json.loads(event.get("body") or "{}")
                return _response(201, json.dumps(route_create_alert(claims, body), default=str))
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path == "/me/saved":
            user_id = _authenticated_claims(event)["sub"]
            if method == "GET":
                return _response(200, json.dumps(route_list_saved(user_id), default=str))
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path.startswith("/me/saved/") and len(path) > len("/me/saved/"):
            user_id = _authenticated_claims(event)["sub"]
            job_id = path[len("/me/saved/"):]
            # No unquoting: a job id is hex (see job_filters.is_job_id),
            # so anything percent-encoded is not one and gets a 400 from
            # the validation below rather than being decoded into a row.
            if method == "PUT":
                route_save_job(user_id, job_id)
                return _response(204, "")
            if method == "DELETE":
                route_unsave_job(user_id, job_id)
                return _response(204, "")
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path.startswith("/me/hidden/"):
            # /me/hidden/job/<job_id> or /me/hidden/company/<domain>: "Not for me".
            user_id = _authenticated_claims(event)["sub"]
            kind, _, value = path[len("/me/hidden/"):].partition("/")
            if method in ("PUT", "DELETE"):
                route_hide(user_id, kind, value, method == "PUT")
                return _response(204, "")
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path.startswith("/me/alerts/") and len(path) > len("/me/alerts/"):
            user_id = _authenticated_claims(event)["sub"]
            alert_id = path[len("/me/alerts/"):]
            # The path arrives decoded, so %23 is "#": only an alert's own row,
            # never the profile, a token, the agent or a saved job beside it.
            if alert_id.startswith("#") or is_saved_id(alert_id):
                return _response(404, json.dumps({"error": "This alert doesn't exist anymore."}))
            if method == "PATCH":
                body = json.loads(event.get("body") or "{}")
                updated = route_update_alert(user_id, alert_id, body)
                if updated is None:
                    return _response(404, json.dumps({"error": "This alert doesn't exist anymore."}))
                return _response(200, json.dumps(updated, default=str))
            if method == "DELETE":
                route_delete_alert(user_id, alert_id)
                return _response(204, "")
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path == "/dodo/webhook":
            # Dodo's notifications (dodo.py): signed, and the only writer
            # of a user's paid plan.
            if method != "POST":
                return _response(405, json.dumps({"error": "method not allowed"}))
            status, out = dodo.handle(_alerts_table, event.get("headers") or {}, event.get("body") or "")
            return _response(status, json.dumps(out))
        if path.startswith("/me/apply/") or path == "/me/apply":
            try:
                return route_apply(_authenticated_claims(event)["sub"], method, path[len("/me/apply"):].strip("/"),
                                   event, params)
            except (TypeError, AttributeError):
                if method not in ("POST", "PUT"):
                    raise
                # A field of the wrong type ({"facts": ["x"]}); logged in case it's ours.
                traceback.print_exc()
                return _response(400, json.dumps({"error": "a field in the request has the wrong type", "code": "invalid"}))
        if path.startswith("/oauth/") or path == "/me/oauth/authorize":
            return route_oauth(path, method, event, params)
        if path == "/me/tokens":
            # Personal access tokens (tokens.py). Only a signed-in session
            # gets here: serve.py keeps a token to the routes its scope lists.
            claims = _authenticated_claims(event)
            user_id = claims["sub"]
            if method == "GET":
                return _response(200, json.dumps({"tokens": tokens.list_tokens(_alerts_table, user_id)}))
            if method == "POST":
                body = json.loads(event.get("body") or "{}")
                # An extension token never expires and reads the stored secrets,
                # so it needs a sign-in from the last 10 minutes. auth_time survives
                # refresh, so an old or stolen session can't mint one.
                if body.get("scope") == "extension" and time.time() - int(claims.get("auth_time") or 0) > 600:
                    return _response(403, json.dumps({"error": "Sign in again to connect the extension.",
                                                      "code": "reauth_required"}))
                made = tokens.create(_alerts_table, user_id, body.get("name"), body.get("expires_in_days"),
                                     scope=body.get("scope") or "mcp",
                                     email=claims.get("email") if email_is_verified(claims) else None,
                                     permissions=body.get("permissions"))
                resp = _response(201, json.dumps(made))
                resp["headers"]["Cache-Control"] = "no-store"  # the one answer that carries the token
                return resp
            return _response(405, json.dumps({"error": "method not allowed"}))
        if path.startswith("/me/tokens/") and len(path) > len("/me/tokens/"):
            user_id = _authenticated_claims(event)["sub"]
            if method == "DELETE":
                tokens.revoke(_alerts_table, user_id, path[len("/me/tokens/"):])
                return _response(204, "")
            if method == "PATCH":
                body = json.loads(event.get("body") or "{}")
                return _response(200, json.dumps(tokens.update(_alerts_table, user_id, path[len("/me/tokens/"):],
                                                               body.get("name"), body.get("permissions"))))
            return _response(405, json.dumps({"error": "method not allowed"}))
        return _response(404, json.dumps({"error": f"no route for {path}"}))
    except ValueError as e:
        return _response(400, json.dumps({"error": str(e)}))
    except expensive.Busy:
        return _busy_response("application/json")
    except sqlite3.OperationalError as e:
        if "interrupted" not in str(e):
            traceback.print_exc()
            return _response(500, json.dumps({"error": "internal error", "detail": str(e)}))
        # expensive.STATEMENT_DEADLINE_S passed: the server did fail to
        # answer this one, so 503, and the client may try again.
        print(f"statement interrupted at the deadline: {path}")
        resp = _response(503, json.dumps({"error": "took too long, try again"}))
        resp["headers"]["Retry-After"] = str(expensive.RETRY_AFTER_S)
        resp["headers"]["Cache-Control"] = "no-store"
        return resp
    except Exception as e:  # last resort: never leak a raw traceback to callers
        traceback.print_exc()  # the log gets it; the caller gets one line
        return _response(500, json.dumps({"error": "internal error", "detail": str(e)}))


def _history_view(rows: list[dict]) -> list[dict]:
    """History rows matched to board listings by id: the board's title and
    company name and a link to its page, old reason codes in today's words,
    and "unconfirmed" where the extension never saw a confirmation (it may
    well have been sent). Rows from pages not on the board keep what the
    extension recorded and link to that page."""
    ids = [r["job_id"] for r in rows if r.get("job_id")]
    board = {}
    if ids:
        try:
            q = ("SELECT id, title, COALESCE((SELECT company_name FROM companies WHERE domain = jobs.company_domain), company_domain), "
                 f"company_domain FROM jobs WHERE id IN ({','.join('?' * len(ids))})")
            board = {i: (title, company, domain) for i, title, company, domain in get_connection().execute(q, ids)}
        except Exception as e:  # noqa: BLE001 -- the history still shows, just unmatched
            print(f"history match failed: {e!r}")
    out = []
    for r in rows:
        r = dict(r)
        hit = board.get(r.get("job_id"))
        if hit:
            r["title"], r["company"] = hit[0] or r.get("title"), hit[1] or r.get("company")
            # The extension's one-per-company guardrail compares domains, not names.
            if hit[2]:
                r["company_domain"] = hit[2]
            r["link"] = f"/job/{r['job_id']}"
        else:
            r["link"] = r.get("url") or None
        if r.get("status") == "failed" and (r.get("reason") or "").strip().lower() in apply.UNCONFIRMED:
            r["status"] = "unconfirmed"
        # A claim an extension before 1.9 never reported back on.
        if r.get("status") == "claimed":
            r["status"] = "in_progress"
        r["reason"] = apply.reason_text(r.get("reason") or "")
        out.append(r)
    return out


# Refusals from api/attempts.py: (status, code, retryable). The extension
# reads the code. "expired" (410) means the reservation is gone and it must
# not submit; any other failure to reach the server, or a 5xx, is transient
# and the same request may be repeated, since every call is idempotent.
_ATTEMPT_REFUSALS = [
    (attempts.NotFound, 404, "not_found"), (attempts.Expired, 410, "expired"), (attempts.NotEligible, 409, "not_eligible"),
    (attempts.LimitReached, 402, "limit_reached"), (attempts.JobTaken, 409, "job_taken"),
    (attempts.CompanyRecent, 409, "company_recent"),
    (attempts.NotDisputable, 409, "not_disputable"), (attempts.Conflict, 409, "conflict"), (attempts.NeedsReview, 409, "needs_review"),
    (ValueError, 400, "invalid"),
]


def _route_attempts(user_id: str, method: str, sub: str, body: dict, ok) -> dict:
    """/api/me/apply/attempts: api/AUTO_APPLY_CONTRACT.md as routes. Every
    operation is under the caller's own user id, so another user's attempt
    is simply not found. Extension 1.9 and later use these; older ones
    use /claim and /result."""
    A = attempts.Attempts(_alerts_table)
    parts = sub.split("/")
    attempt_id = parts[1] if len(parts) > 1 else ""
    action = parts[2] if len(parts) > 2 else ""
    op = action or ("reserve" if method == "POST" else "get")
    try:
        if len(parts) == 1 and method == "POST":
            return ok(200, {"attempt": A.reserve(user_id, str(body.get("attempt_id") or ""), body, tz=attempts.account_tz(_alerts_table, user_id, body.get("tz")))})
        if len(parts) == 2 and method == "GET":
            row = A._get(user_id, attempts.ATTEMPT + attempt_id)
            if not row:
                raise attempts.NotFound("no such attempt")
            return ok(200, {"attempt": A.view(row)})
        if len(parts) == 3 and method == "POST":
            if action == "submission-started":
                answers = body.get("answers") if isinstance(body.get("answers"), list) else None
                mode = body.get("mode") if body.get("mode") in ("auto", "card") else None
                return ok(200, {"attempt": A.submission_started(user_id, attempt_id, answers=answers, mode=mode), "submit": True})
            if action == "settle":
                questions = body.get("questions") if isinstance(body.get("questions"), list) else None
                return ok(200, {"attempt": A.settle(user_id, attempt_id, str(body.get("outcome") or ""), str(body.get("reason") or ""),
                                                    questions=questions)})
            if action == "dispute":
                return ok(200, {"attempt": A.dispute(user_id, attempt_id, tz=attempts.account_tz(_alerts_table, user_id, body.get("tz")))})
            if action == "sent":
                how = body.get("how") if body.get("how") in ("request", "page") else "page"
                return ok(200, {"attempt": A.sent(user_id, attempt_id, how)})
        return ok(404, {"error": "no such route", "code": "not_found", "retryable": False})
    except tuple(e for e, _, _ in _ATTEMPT_REFUSALS) as e:
        status, code = next((s, c) for cls, s, c in _ATTEMPT_REFUSALS if isinstance(e, cls))
        attempts.log("refused", user_id, attempt_id, f"op={op} code={code}")
        return ok(status, {"error": str(e), "code": code, "retryable": False,
                           **({"questions": e.questions} if isinstance(e, attempts.NeedsReview) else {})})
    except Exception as e:  # noqa: BLE001
        attempts.log("error", user_id, attempt_id, f"op={op} {type(e).__name__}")
        return ok(503, {"error": "Couldn't record that. Try the same request again.", "code": "unavailable", "retryable": True})


def route_apply(user_id: str, method: str, sub: str, event: dict, params: dict) -> dict:
    """/api/me/apply/*: automatic applications (apply.py). Used by the
    account page with the user's session, by the browser extension
    with an "extension" token, and by the MCP server with an "mcp" token
    on the queue and history only (serve.py)."""
    body = json.loads(event.get("body") or "{}") if method in ("POST", "PUT", "PATCH") else {}
    if not isinstance(body, dict):
        raise ValueError("the request body must be a JSON object")
    no_store = {"Cache-Control": "no-store"}

    def ok(status, data=None):
        resp = _response(status, "" if data is None else json.dumps(data, default=str))
        resp["headers"].update(no_store)
        return resp

    if sub == "" and method == "DELETE":
        # Account deletion: the profile, the applied history and the queue.
        # Usage counts (ledgers, AI meters, the period's time zone) and job
        # locks stay: they hold no personal data, and deleting them gave a
        # fresh allowance on the same plan. An attempt still in progress
        # stays until it settles, so its held credit is released.
        if _token_origin(event):
            return ok(403, {"error": "this personal access token cannot use this route"})
        for r in apply.query_all(_alerts_table, user_id):
            if r["alert_id"].startswith(attempts.ATTEMPT) and r.get("state") in attempts.OPEN:
                continue
            if r["alert_id"] in (apply.PROFILE_ROW, apply.ONBOARDED_ROW) or r["alert_id"].startswith(
                    (apply.APPLIED, apply.QUEUE, apply.OUTCOME, apply.ORIGIN, attempts.ATTEMPT, agent.AGENT, agent.RESUME)):
                _alerts_table.delete_item(Key={"user_id": user_id, "alert_id": r["alert_id"]})
        return ok(204)
    origin = _token_origin(event)
    if sub in ("attempts", "filled") and method == "POST" and origin and apply.JOB_ID.match(str(body.get("job_id") or "")):
        # A job the extension starts itself, not from the queue: from the extension.
        apply.note_origin(_alerts_table, user_id, body["job_id"], origin, first_only=True)
    if sub == "attempts" or sub.startswith("attempts/"):
        return _route_attempts(user_id, method, sub, body, ok)
    if sub == "profile":
        if method == "GET":
            prefs = route_get_profile(user_id).get("profile") or {}
            profile = apply.get_profile(_alerts_table, user_id)
            # A LinkedIn or GitHub left blank comes from the resume, so the
            # extension can fill it (and Settings shows it, to keep or change).
            profile = apply.with_resume_links(profile, (agent.get_resume(_alerts_table, user_id) or {}).get("text"))
            # The extension fills forms from these; /apply's settings (a
            # signed-in session) shows them all so they can be removed.
            claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
            if claims.get("token_use") == "ooj":
                profile["answers"] = apply.reusable_answers(profile["answers"])
            onboarded = bool(_alerts_table.get_item(Key={"user_id": user_id, "alert_id": apply.ONBOARDED_ROW}).get("Item"))
            return ok(200, {"profile": profile, "onboarded": onboarded,
                            "preferences": {k: prefs.get(k) for k in ("skills", "seniority", "workplace", "country", "city")}})
        if method == "PUT":
            new = body.get("profile") or {}
            claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
            if claims.get("token_use") == "ooj" and claims.get("scope") == "mcp":
                # An assistant changes details, limits and saved answers. Full
                # automatic, Auto-apply mode and letting it queue jobs stay on the
                # website. What it leaves out stays as it was, and the answers it
                # was never shown (GET above) are kept.
                full = apply.get_profile(_alerts_table, user_id)
                hidden = [a for a in full["answers"] if a not in apply.reusable_answers(full["answers"])]
                new = {**full, **new,
                       "settings": {**full["settings"], **(new.get("settings") or {}),
                                    **{k: full["settings"][k] for k in ("mode", "fill", "sources")}},
                       "answers": list(new["answers"]) + hidden if isinstance(new.get("answers"), list) else full["answers"]}
            want, had = new.get("settings") or {}, apply.get_profile(_alerts_table, user_id)["settings"]
            turning_on = (want.get("mode") == "auto" and had["mode"] != "auto") or (want.get("fill") == "full" and had["fill"] != "full")
            if turning_on and not agent.get_resume(_alerts_table, user_id):
                return ok(400, {"error": agent.NEEDS_RESUME, "code": "needs_resume"})
            return ok(200, {"profile": apply.put_profile(_alerts_table, user_id, new)})
    if sub == "onboarded" and method in ("POST", "DELETE"):
        # The setup guide on /apply: done or skipped (POST), or asked for again (DELETE).
        key = {"user_id": user_id, "alert_id": apply.ONBOARDED_ROW}
        if method == "DELETE":
            _alerts_table.delete_item(Key=key)
        else:
            choice = str(body.get("choice") or "")
            _alerts_table.put_item(Item={**key, "at": datetime.now(timezone.utc).isoformat(),
                                         "choice": choice if choice in ("control", "balance", "automation") else "skipped"})
        return ok(204)
    if sub == "agent/resume" and method in ("PUT", "DELETE"):
        # Added or removed only from /apply with a signed-in session.
        if event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {}).get("token_use") == "ooj":
            return ok(403, {"error": "Your resume is added on your Auto apply page", "code": "forbidden"})
        if method == "DELETE":
            agent.delete_resume(_alerts_table, user_id)
            return ok(204)
        try:
            saved = agent.put_resume(_alerts_table, user_id, body)
        except ValueError as e:
            return ok(400, {"error": str(e), "code": "invalid"})
        return ok(200, {"resume": saved, "skills_added": _skills_from_resume(user_id, str(body.get("text") or "")[:agent.MAX_RESUME])})
    if sub == "agent":
        token_use = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {}).get("token_use")
        if method == "GET":
            return ok(200, {"agent": agent.get(_alerts_table, user_id)})
        if method == "PUT":
            # From /apply, or an assistant's token with the AI agent permission
            # (serve.py checks it). Never the extension's token.
            scope = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {}).get("scope")
            if token_use == "ooj" and scope != "mcp":
                return ok(403, {"error": "The agent is changed on your Auto apply page", "code": "forbidden"})
            try:
                return ok(200, {"agent": agent.put(_alerts_table, user_id, body)})
            except agent.NotIncluded as e:
                return ok(402, {"error": str(e), "code": "not_included"})
            except agent.Conflict as e:
                return ok(409, {"error": str(e), "code": "conflict"})
            except ValueError as e:
                return ok(400, {"error": str(e), "code": "invalid"})
    if sub == "answers/approve" and method == "POST":
        try:
            return ok(200, {"answer": apply.approve(_alerts_table, user_id, body.get("question"), body.get("job_id"),
                                                    body.get("answer"), body.get("decision"))})
        except LookupError as e:
            return ok(404, {"error": str(e), "code": "not_found"})
        except ValueError as e:
            return ok(400, {"error": str(e), "code": "invalid"})
    if sub == "answers" and method == "POST":
        apply.add_answer(_alerts_table, user_id, body.get("question"), body.get("answer"), body.get("job_id"),
                         source="ai" if body.get("source") == "ai" else "user")
        return ok(204)
    if sub == "usage" and method == "GET":
        # The summary's numbers in the old shape, for clients that still ask here.
        s = attempts.Attempts(_alerts_table).summary(user_id, tz=attempts.account_tz(_alerts_table, user_id, params.get("tz"), save=False))
        return ok(200, {"plan": s["plan"], "period": s["period"], "limit": s["limit"],
                        "used": s["used"] + s["in_progress"], "remaining": s["remaining"]})
    if sub == "summary" and method == "GET":
        q = apply.queue(_alerts_table, user_id)
        return ok(200, attempts.Attempts(_alerts_table).summary(user_id, tz=attempts.account_tz(_alerts_table, user_id, params.get("tz"), save=False), queued=len(q),
                                                                 queued_ids={r["job_id"] for r in q}))
    if sub == "needs" and method == "GET":
        q = {r["job_id"] for r in apply.queue(_alerts_table, user_id)}
        needs = attempts.Attempts(_alerts_table).needs(user_id, q)
        shown = {r["job_id"]: r for r in _history_view([dict(n, status="needs_input") for n in needs])}
        saved = {apply.answer_key(a): a for a in apply.get_profile(_alerts_table, user_id)["answers"]}

        def answer(n, question):
            return saved.get((apply.normalise_question(question), n["job_id"] if apply.job_specific(question) else "")) or {}

        def drafts(n):
            return {q: a["answer"] for q in n["questions"] if (a := answer(n, q)).get("source") == "ai" and a["approval"] == "pending"}
        # unanswered: no approved answer yet, so the job can't go back in the queue (MCP approve_answers).
        return ok(200, {"needs": [{**n, "title": shown[n["job_id"]]["title"], "company": shown[n["job_id"]]["company"],
                                   "link": shown[n["job_id"]]["link"], "drafts": drafts(n),
                                   "unanswered": [q for q in n["questions"] if answer(n, q).get("approval") != "approved"]} for n in needs]})
    if sub == "filled" and method == "POST":
        try:
            return ok(200, {"attempt": attempts.Attempts(_alerts_table).filled(user_id, str(body.get("attempt_id") or ""), body)})
        except (ValueError, attempts.Conflict) as e:
            conflict = isinstance(e, attempts.Conflict)
            # The code tells the extension's outbox this is final, not a passing failure.
            return ok(409 if conflict else 400, {"error": str(e), "code": "conflict" if conflict else "invalid", "retryable": False})
    if sub == "queue-order" and method == "POST":
        try:
            apply.set_order(_alerts_table, user_id, body.get("job_ids") or [])
        except ValueError as e:
            return ok(400, {"error": str(e)})
        return ok(204)
    if sub in ("draft", "agent/preview") and method == "POST":
        prefs = route_get_profile(user_id).get("profile") or {}
        job_id = str((body.get("job") or {}).get("id") or "")
        posting = None
        if agent.is_motivation(body.get("question")) and apply.JOB_ID.match(job_id):
            try:
                posting = route_job_detail(job_id)
            except Exception as e:  # noqa: BLE001 -- no posting means no draft, not an error
                print(f"posting for a draft failed: {e!r}")
        try:
            return ok(200, ai_answers.draft(_alerts_table, user_id, body, prefs, save=sub == "draft", posting=posting))
        except (ai_answers.NotIncluded, ai_answers.CapReached) as e:
            return ok(402, {"error": str(e)})
        except ai_answers.CantAnswer as e:
            return ok(422, {"error": str(e)})
        except ai_answers.RateLimited as e:
            # This user, for a minute. Not the same as the service's day below.
            resp = ok(429, {"error": str(e), "code": "rate_limited", "retryable": True, "retry_after": e.retry_after})
            resp["headers"]["Retry-After"] = str(e.retry_after)
            return resp
        except ai_answers.BudgetExhausted as e:
            resp = ok(503, {"error": str(e), "code": "daily_budget", "retryable": True, "retry_after": e.retry_after})
            resp["headers"]["Retry-After"] = str(e.retry_after)
            return resp
        except ai_answers.NotConfigured as e:
            return ok(503, {"error": str(e), "code": "unavailable", "retryable": True})
    if sub == "result" and method == "POST":
        apply.result(_alerts_table, user_id, body)
        return ok(204)
    if sub == "history" and method == "GET":
        try:
            limit = int(params.get("limit") or 50)
        except ValueError:
            limit = 50
        # One History across the old claim and result rows and the new attempts.
        limit = max(1, min(limit, 500))
        rows = apply.history(_alerts_table, user_id, limit) + attempts.Attempts(_alerts_table).history(user_id)
        rows = sorted(rows, key=lambda r: r.get("at") or "", reverse=True)[:limit]
        marked, found = apply.outcomes(_alerts_table, user_id), apply.origins(_alerts_table, user_id)
        return ok(200, {"applied": [{**r, **found.get(r["job_id"], apply.NO_ORIGIN),
                                     **((r["status"] in SENT_STATUSES and marked.get(r["job_id"])) or NO_OUTCOME)}
                                    for r in _history_view(rows)]})
    if sub.startswith("history/") and method == "PATCH":
        # An outcome the user reports, on a job that was sent. Nothing else changes.
        job_id = sub[len("history/"):]
        sent = _history_view([r for r in apply.history(_alerts_table, user_id, 500) + attempts.Attempts(_alerts_table).history(user_id)
                              if r.get("job_id") == job_id])
        if not any(r["status"] in SENT_STATUSES for r in sent):
            return ok(404, {"error": "No submitted application for this job."})
        try:
            return ok(200, apply.set_outcome(_alerts_table, user_id, job_id, body.get("outcome")))
        except ValueError as e:
            return ok(400, {"error": str(e)})
    if sub == "queue" and method == "GET":
        q = apply.queue(_alerts_table, user_id)
        info = {}
        if q:
            try:
                conn = get_connection()
                ids = [r["job_id"] for r in q]
                name = ("(SELECT company_name FROM companies WHERE domain = jobs.company_domain)"
                        if _has_company_name(conn) else "NULL")
                for jid, title, ats, domain, cname in conn.execute(
                        f"SELECT id, title, ats, company_domain, {name} FROM jobs WHERE id IN ({','.join('?' * len(ids))})", ids):
                    info[jid] = {"title": title, "ats": ats, "company": cname or domain, "link": f"/job/{jid}"}
            except Exception as e:  # noqa: BLE001 -- the queue still shows, just without titles
                print(f"queue titles failed: {e!r}")
        return ok(200, {"queue": [{**r, **info.get(r["job_id"], {"title": "", "ats": "", "company": "", "link": f"/job/{r['job_id']}"})}
                                  for r in q]})
    if sub.startswith("queue/"):
        job_id = sub[len("queue/"):]
        if method == "PUT":
            # An AI assistant queues only for users who opted in on the account page.
            claims = _authenticated_claims(event)
            if (claims.get("token_use") == "ooj" and claims.get("scope") == "mcp"
                    and "mcp" not in apply.get_profile(_alerts_table, user_id)["settings"]["sources"]):
                return ok(403, {"error": 'Turn on "Jobs queued by my AI assistant through MCP" in your auto apply '
                                         "settings at https://oceanofjobs.com/account#aa-settings"})
            # Only sites the extension can fill (extension/ats/). Anything
            # else would sit in the queue and be skipped on the next check,
            # after an assistant had told the user it was applying.
            conn = get_connection()
            url_sel = "url" if any(c[1] == "url" for c in conn.execute("PRAGMA table_info(jobs)")) else "NULL"
            row = conn.execute(f"SELECT ats, {url_sel} FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return ok(404, {"error": "no job with that id"})
            if row[0] not in apply.FILLABLE_ATS:
                return ok(422, {"error": f"Auto apply can't apply through {page_chrome.ats_name(row[0])} yet. "
                                         "Open the job and use Fill application in the extension instead."})
            # The source comes from the token where there is one; only the
            # website says which of its own surfaces it was.
            source = origin or body.get("source") or "board"
            if not origin and source not in ("board", "alert"):
                return ok(400, {"error": "source must be board or alert"})
            # Putting a job back (Undo, questions answered) isn't finding it
            # again. The extension's only queue PUT is that re-queue.
            requeue = origin == "extension" or body.get("requeue") is True
            # The MCP server's confirmation of the user's yes works once.
            if "confirm" in body:
                try:
                    if not apply.use_confirmation(_alerts_table, user_id, body["confirm"]):
                        return ok(409, {"error": "That confirmation was already used. Ask the user again"})
                except ValueError as e:
                    return ok(400, {"error": str(e)})
            # One queue entry per job across every surface, and none for a job
            # in progress or already sent, matched by the job itself, not only its id.
            try:
                apply.enqueue(_alerts_table, user_id, job_id, source, row[1], requeue=requeue)
            except (apply.AlreadyApplied, apply.InProgress) as e:
                return ok(409, {"error": str(e)})
            return ok(204)
        if method == "DELETE":
            apply.dequeue(_alerts_table, user_id, job_id)
            return ok(204)
    return _response(404, json.dumps({"error": f"no route for /me/apply/{sub}"}))


def _busy_response(content_type: str) -> dict:
    """429 for a request that found every expensive permit taken (see
    expensive.py). Never cached: the next try may well get through."""
    body = (json.dumps({"error": "busy, try again in a moment"}) if content_type.startswith("application/json")
            else "<!doctype html><title>Busy</title><p>Busy for a moment. Reload the page.</p>")
    return {"statusCode": 429, "body": body,
            "headers": {"Content-Type": content_type, "Retry-After": str(expensive.RETRY_AFTER_S),
                        "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"}}


# History statuses that mean the application went out, the only ones an
# outcome can be set on. "unconfirmed" and "sent" (by the user, with the
# site's own button) stay apart from "submitted".
SENT_STATUSES = ("submitted", "unconfirmed", "sent")
NO_OUTCOME = {"outcome": None, "outcome_at": None}


def route_oauth(path: str, method: str, event, params: dict) -> dict:
    """Sign-in for MCP apps (oauth.py). Errors are OAuth's own JSON."""
    def answer(status, body):
        resp = _response(status, json.dumps(body))
        resp["headers"]["Cache-Control"] = "no-store"
        return resp
    try:
        if path == "/oauth/register" and method == "POST":
            return answer(201, oauth.register(json.loads(event.get("body") or "{}")))
        if path == "/oauth/client" and method == "GET":
            return answer(200, oauth.client(params.get("client_id"), params.get("redirect_uri")))
        if path == "/oauth/token" and method == "POST":
            raw = event.get("body") or ""
            if event.get("isBase64Encoded"):
                raw = base64.b64decode(raw).decode("utf-8", "replace")
            ctype = {k.lower(): v for k, v in (event.get("headers") or {}).items()}.get("content-type", "")
            form = json.loads(raw or "{}") if "json" in ctype else {k: v[0] for k, v in parse_qs(raw).items()}
            if not isinstance(form, dict):
                raise oauth.OAuthError("invalid_request", "send the token request as a form")
            return answer(200, oauth.token(_alerts_table, form))
        if path == "/me/oauth/authorize" and method == "POST":
            claims = _authenticated_claims(event)
            if claims.get("token_use") == "ooj":
                return answer(403, {"error": "access_denied", "error_description": "sign in on the website to connect an app"})
            email = claims.get("email") if email_is_verified(claims) else None
            return answer(200, oauth.authorize(claims["sub"], email, json.loads(event.get("body") or "{}")))
        return answer(405 if path in ("/oauth/register", "/oauth/client", "/oauth/token", "/me/oauth/authorize") else 404,
                      {"error": "invalid_request", "error_description": "no such route or method"})
    except oauth.OAuthError as e:
        return answer(e.status, {"error": e.error, "error_description": e.description})
    except oauth.NotConfigured:
        return answer(503, {"error": "temporarily_unavailable", "error_description": "sign-in for apps is not set up on this server"})
    except json.JSONDecodeError:
        return answer(400, {"error": "invalid_request", "error_description": "the body is not valid JSON"})


def _token_origin(event) -> str | None:
    """The source a personal access token stands for, or None for a
    signed-in website session."""
    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    if claims.get("token_use") != "ooj":
        return None
    return "mcp" if claims.get("scope") == "mcp" else "extension"


def _authenticated_claims(event) -> dict:
    """API Gateway's JWT authorizer (infra/apigateway.tf) already
    validated the token's signature and expiry before this Lambda ever
    ran -- these routes are only reachable at all with a genuine Cognito
    JWT. This just reads the claims it already checked. sub (not
    username) is the stable per-user id used everywhere below: identical
    whether the caller signed in with Google, GitHub, or email, unlike
    username (which for GitHub is "github_<id>", for email is the
    address itself).
    """
    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    if not claims.get("sub"):
        raise ValueError("missing authenticated user")
    return claims


def _query_params(event) -> dict:
    # Parse rawQueryString directly rather than trust the event's own
    # flattened queryStringParameters: more predictable for repeated keys.
    raw = event.get("rawQueryString") or ""
    parsed = parse_qs(raw, keep_blank_values=True)
    return {k: v[-1] for k, v in parsed.items()}


def _admin_signed(event) -> bool:
    """A request from the CRM (crm/lib/admin.mjs): X-OOJ-Sig is an HMAC of
    "<X-OOJ-Time>\n<body>" under a key derived from the unsubscribe secret
    both already hold, and the time is within five minutes."""
    if not unsubscribe_token.SECRET:
        return False
    h = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    try:
        ts = int(h.get("x-ooj-time") or "")
    except ValueError:
        return False
    if abs(time.time() - ts) > 300:
        return False
    key = hmac.new(unsubscribe_token.SECRET.encode(), b"ooj-crm-admin-v1", hashlib.sha256).digest()
    want = hmac.new(key, f"{ts}\n{event.get('body') or ''}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, str(h.get("x-ooj-sig") or ""))


def _response(status: int, body: str, cache_seconds: int | None = None, edge: str | None = None):
    # cache_seconds reaches the actual BROWSER's own HTTP cache -- CloudFront
    # already caches these paths for 120s at the edge (infra/cloudfront.tf's
    # own cache policy) regardless of this header, but confirmed live
    # (2026-09-08) that policy never forwarded a Cache-Control to the
    # client, so every page load meant a fresh network round-trip even
    # within CloudFront's own freshness window. 60s (matching db.py's own
    # S3_RECHECK_SECONDS, so the browser's cache window tracks how fresh
    # the underlying data actually could be) turns a revisit inside that
    # window into an instant from-disk response, no network at all.
    # Explicitly opt-in, not a blanket default: /pipeline-status exists
    # specifically to show whether a sync is happening RIGHT NOW, and the
    # /me/* alert routes are per-user and must never be shared/cached.
    #
    # s-maxage is the edge's own window and browsers ignore it, so the two
    # can differ. The comment above was written believing CloudFront
    # cached for 120s whatever this header said; it does not, it honours
    # the origin, so max-age=60 was also pinning the edge at 60 and every
    # minute meant a fresh Lambda invocation per edge per URL. The API was
    # the largest line on the bill at roughly 20,000 GB-seconds a day.
    #
    # 180s costs nothing real: the snapshot behind these answers changes
    # when the applier runs, which after batching is every five to nine
    # minutes, so a three-minute edge window is still well inside how
    # often the data itself can move.
    headers = {"Content-Type": "application/json", **CORS_HEADERS}
    if cache_seconds is not None:
        headers["Cache-Control"] = f"public, max-age={cache_seconds}, {edge or f's-maxage={EDGE_CACHE_SECONDS}'}"
    return {
        "statusCode": status,
        "headers": headers,
        "body": body,
    }


def _html_response(status: int, body: str, cache_seconds: int | None = None,
                   edge_seconds: int | None = None, extra_headers: dict | None = None):
    """Same shape as _response, just text/html: /help and the job pages.

    edge_seconds sets s-maxage separately from the browser's max-age,
    the same split _response makes. extra_headers is for X-Robots-Tag on
    the pages that must not be indexed.
    """
    headers = {"Content-Type": "text/html; charset=utf-8", **CORS_HEADERS, **(extra_headers or {})}
    if cache_seconds is not None:
        headers["Cache-Control"] = f"public, max-age={cache_seconds}" + (
            f", s-maxage={edge_seconds}" if edge_seconds is not None else "")
    return {
        "statusCode": status,
        "headers": headers,
        "body": body,
    }


def _int_param(params: dict, name: str, default: int, lo: int, hi: int) -> int:
    raw = params.get(name)
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer")
    return max(lo, min(hi, v))


# /jobs

def _has_company_name(conn) -> bool:
    """Whether the snapshot in hand carries companies.company_name.

    Never assume it does. This Lambda's code and the database it reads
    are deployed on completely separate clocks: code ships in seconds via
    deploy-api.yml, while jobs-read.db only gains a new column when the
    merge next rebuilds it, up to an hour later. Referencing the column
    unconditionally took /api/jobs down with "no such column:
    company_name" for exactly that window, confirmed live. Degrading to
    NULL instead means the board shows domains for one merge cycle rather
    than 500ing, and a rollback of the loader can't break the API either.
    """
    return _has_company_column(conn, "company_name")


def _has_company_column(conn, name: str) -> bool:
    """Generalised from the above, for logo_url, which arrives the same
    way and would take the API down the same way if assumed.
    """
    try:
        return any(r[1] == name for r in conn.execute("PRAGMA table_info(companies)"))
    except Exception:
        return False


def route_jobs(params: dict) -> dict:
    conn = get_connection()
    # A place filter is found once, into a temp table of row ids, and
    # the count and the page both read it (aggregates.place_rows, the
    # same thing the facets do). Without it the page query walked the
    # posted_at index testing two LIKEs on every row until it had fifty
    # hits, and two cities in Argentina took 103 seconds (2026-10-01).
    #
    # Only for a request naming cities, though. For a country alone the
    # page query walks the posted_at index and stops at fifty hits, which
    # for any common country is milliseconds; building the rowset first
    # is a scan of every open row on every call, and it made the US page
    # five seconds idle and twenty under an apply (2026-10-01, the
    # regression of the morning's city fix). A rare country still walks
    # the whole index, as it always did; the side table in the plan is
    # what fixes that.
    # (And place_rows itself stands down once the box's indexes carry
    # city, see aggregates.place_rows.)
    if wanted_city_pairs(params):
        with place_rows(conn, params):
            return _route_jobs(conn, params)
    return _route_jobs(conn, params)


def _route_jobs(conn, params: dict) -> dict:
    company_name_select = (
        "(SELECT company_name FROM companies WHERE domain = jobs.company_domain) AS company_name"
        if _has_company_name(conn) else "NULL AS company_name"
    )
    # Same deploy-skew guard as company_name above: the column only
    # exists once the merge has rebuilt jobs-read.db with it.
    logo_select = (
        "(SELECT logo_url FROM companies WHERE domain = jobs.company_domain) AS logo_url"
        if _has_company_column(conn, "logo_url") else "NULL AS logo_url"
    )

    caps = has_fts_index(conn)
    where_sql, args = build_jobs_where(params, caps, has_places(conn))

    # The CV match. build_jobs_where has already narrowed the list to
    # rows carrying at least one of these; this counts how many, so the
    # board can lead with the closest fit rather than the newest one.
    wanted = wanted_skills(params)
    score_sql, score_args = skills_score_sql(wanted)

    sort_key = params.get("sort", "age")
    # "match" is a real sort key, not a default that applies when nobody
    # asked for one. The board always sends an explicit sort, so a
    # server-side default could never reach it, and ranked results came
    # back in date order with the ranking silently discarded.
    if sort_key == "match" and not wanted:
        sort_key = "age"
    # Same rule for relevance: nothing to rank against without a search,
    # so it reads as the default order rather than erroring a shared link.
    rank_sql, rank_args = relevance_score_sql(params, caps)
    if sort_key == "relevance" and rank_sql == "0":
        sort_key = "age"
    if sort_key not in SORT_COLUMNS and sort_key not in ("match", "relevance"):
        raise ValueError(f"sort must be one of: {', '.join(SORT_COLUMNS)}, match, relevance")
    sort_col = SORT_COLUMNS.get(sort_key, SORT_COLUMNS["age"])
    sort_dir = "DESC" if params.get("dir", "asc").lower() == "desc" else "ASC"
    # age and posted_at run in opposite directions: a lower age means a
    # more recent posted_at, so "age ASC" (default, newest first) needs
    # posted_at DESC. Flip only for this column.
    # "match" shares this: inside a band of equally-good matches the
    # rows are read newest first, same as everywhere else on the board.
    if sort_key in ("age", "match", "relevance"):
        sort_dir = "ASC" if sort_dir == "DESC" else "DESC"
    # NULLS LAST regardless of direction: SQLite treats NULL as smaller
    # than everything else, which would put it first on an ASC sort. The
    # non-age branch needs a genuine no-op constant, not a bare "0":
    # SQLite reads a bare integer literal in ORDER BY as a 1-indexed
    # column-position reference, and "0" is out of range there.
    null_order = "posted_at IS NULL" if sort_key in ("age", "match", "relevance") else "NULL"
    # datetime() belongs to the date column alone. It used to wrap every
    # sort column, and datetime('Senior Backend Engineer') is NULL, so
    # every row tied and the board came back in scan order. Sorting by
    # title silently did nothing on the live site until a test asked it
    # to put three rows in alphabetical order and it refused.
    #
    # datetime() on posted_at is not decoration: the column is TEXT, and
    # rows written before _normalize_date() started forcing UTC (see
    # probe.py) carry other offsets, which a lexicographic sort gets
    # wrong even though each row's own age is right. NOCASE on the text
    # columns so "adobe" and "Adobe" are not two separate alphabets.
    # TRIM because a handful of ATSes serve titles with a leading space,
    # which otherwise sorts them above the letter A.
    sort_expr = (f"datetime({sort_col})" if sort_key in ("age", "match", "relevance")
                 else f"TRIM({sort_col}) COLLATE NOCASE")
    order_sql = f"{null_order}, {sort_expr} {sort_dir}"
    if caps.posted_at_utc and sort_key in ("age", "match", "relevance"):
        # Every posted_at is stored in one canonical UTC form (see
        # fresh_clause), so the bare column sorts correctly and the
        # posted_at index can hand back the page in order. Newest first
        # needs no NULL guard: NULL is the smallest value SQLite knows,
        # so DESC already puts it last. Oldest first keeps the guard,
        # and pays for a sort, which nobody asks for by default.
        order_sql = (f"{sort_col} DESC" if sort_dir == "DESC"
                     else f"{null_order}, {sort_col} ASC")
    order_args: list = []
    # Overlap first, date second. The ten closest fits are the whole
    # point of asking for a match, and any other order scatters them
    # through two thousand rows.
    # Recency counts too. Ranked on overlap alone, the top of an Israeli
    # DevOps match was postings 29 to 42 days old, with a three-day-old
    # role sharing one skill fewer below all of them. Reported live, asking
    # for Best matches to sort by age as well. So every
    # MATCH_RECENCY_DAYS since posting costs one matched skill: a fresh
    # 4-of-7 now ranks above a six-week-old 5-of-7, and a fresh 1-of-7
    # still cannot jump a strong match. Ties go newest first, as before.
    # match_score in the response stays the plain count, which is what the
    # row's "4 of your 7 skills" says.
    if sort_key == "relevance":
        # Score first, then newest inside a band of equally relevant rows.
        #
        # Freshness used to be the tiebreaker and nothing more, on the
        # argument that a good older listing should not lose to a barely
        # matching new one. Measured live on "machine learning engineer":
        # five listings aged 7 to 62 days scored 115 and sat above two
        # posted that morning scoring 110, and the whole gap was a
        # department reading "Machine Learning Engineering" rather than
        # "Machine Learning", worth five points for the word engineer.
        # Exact ties are rare enough at this granularity that the
        # tiebreaker almost never got to act.
        #
        # So age costs points, the way it already costs a matched skill
        # in the match sort above. At these weights a fresh listing
        # overtakes an equal one about two months older, and a title
        # holding the whole phrase (+40) still cannot be jumped by a
        # weaker fresh match for about four months.
        age_steps = (f"CAST(MAX(0, julianday('now') - julianday(COALESCE(posted_at, first_seen)))"
                     f" / {RELEVANCE_RECENCY_DAYS} AS INTEGER)")
        order_sql = f"({rank_sql} - {RELEVANCE_AGE_PENALTY} * {age_steps}) DESC, {order_sql}"
        order_args = list(rank_args)

    if sort_key == "match":
        age_steps = (f"CAST(MAX(0, julianday('now') - julianday(COALESCE(posted_at, first_seen)))"
                     f" / {MATCH_RECENCY_DAYS} AS INTEGER)")
        order_sql = f"({score_sql} - {age_steps}) DESC, {order_sql}"
        order_args = list(score_args)

    # The last word goes to id. Many listings share a posted_at to the
    # second (Workday and Amazon often post a date with no time), and
    # SQLite is free to order tied rows differently from one query to the
    # next, so with LIMIT/OFFSET a listing could land on two pages and
    # another on none. A unique last key makes every page a clean slice of
    # one fixed order. loader/bootstrap.py ends its first page the same way.
    #
    # The page hint is decided here because it picks that key. See the
    # comment where page_index_hint is used.
    page_index_hint = count_index_hint(params, caps) if sort_key in ("age", "relevance") else ""
    if not page_index_hint and sort_key in ("age", "relevance") and (params.get("search") or params.get("q")):
        # A search with a filter of its own (department, roles=tech,
        # seniority) got no hint, and the planner read the row of every
        # match: past the 25s guard for search=manager&roles=tech, newest
        # first as well as ranked. On the facets index either order is
        # about 1 to 1.7s on the box (2027-01-01).
        page_index_hint = facet_index_hint(params, caps)
    # id is not in that index and breaking ties on it read the row of
    # every match again (12.5s). rowid is as unique and in every index.
    tiebreak = "jobs.rowid" if "open_facets" in page_index_hint else "id"
    order_sql = f"{order_sql}, {tiebreak} DESC"

    limit = _int_param(params, "limit", default=100, lo=1, hi=500)
    offset = _int_param(params, "offset", default=0, lo=0, hi=10_000_000)
    # Past this a page is empty rather than a walk over every row before it.
    # Clamping instead handed back the same page for every deeper offset,
    # so infinite scroll repeated it forever.
    if offset > MAX_OFFSET:
        limit = 0

    # The count runs the whole WHERE a second time, and for a search that
    # WHERE is the expensive part: four substring scans over every row.
    # Paying it twice put a typed search at three seconds. The board now
    # asks for the rows without it and asks again for the count while the
    # reader is already reading, so "count=skip" answers with total null
    # and "count=only" answers with nothing but the number.
    #
    # Anything else, including every caller that does not know this
    # parameter, gets both in one response exactly as before.
    count_mode = (params.get("count") or "").strip().lower()
    if count_mode == "skip":
        total = None
    else:
        # The facets index first: it carries closed_at and every column a
        # covered filter reads, so the count reads no row. The posted index
        # has no salary columns, and country=US&salary_min read the row of
        # every open listing, past the 25s guard; 0.9s on this index. A
        # search with a country went from 6.2s to 1.4s (2027-01-01).
        # exclude_staffing reads company_domain, also only in this index.
        count_hint = facet_index_hint(params, caps) or count_index_hint(params, caps)
        total = conn.execute(
            f"SELECT COUNT(*) FROM jobs{count_hint} WHERE {where_sql}", args
        ).fetchone()[0]
        if count_mode == "only":
            return {"jobs": [], "total": total, "limit": 0, "offset": 0,
                    "matched_skills": [], "count_only": True}

    # page_index_hint (set above) names the open-rows index: with no
    # selective filter and a place, the planner scanned the table and
    # sorted it (All roles in Israel, 33s under an apply, 2026-10-01)
    # rather than walk the open-rows index newest-first and stop at
    # fifty hits. Only on the newest-first orders the index provides;
    # another sort would be a sort either way. Relevance too: it is only
    # ever a search, and the walk tests the MATCH from the index rather
    # than reading the row of every match (see _SELECTIVE_PARAMS).
    # See sort_expr above for why the date column is wrapped and the text
    # ones are not.
    page_sql = f"FROM jobs{page_index_hint} WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?"
    page_args = [*args, *order_args, limit, offset]
    page_ids = None
    if page_index_hint and (sort_key == "relevance" or tiebreak == "jobs.rowid"):
        # Ranked on the index alone, then only this page's rows read. In
        # one query SQLite read the full row of every match that entered
        # its running top fifty: 9 to 19s for "manager", 400k matches,
        # against 2.7s for the ranking alone (2026-12-27).
        page_ids = conn.execute(f"SELECT jobs.rowid, id {page_sql}", page_args).fetchall()
        page_sql = f"FROM jobs WHERE jobs.rowid IN ({','.join('?' * len(page_ids))})"
        page_args = [r[0] for r in page_ids]
    rows = conn.execute(
        f"""
        SELECT id, company_domain, ats, title, location, department,
               {category_sql(conn)} AS category, seniority, workplace_type,
               {_apply_url_select(conn)},
               posted_at, {_confidence_select(conn)}, first_seen, last_seen, {_confirmed_open_select(conn)}, closed_at,
               {_reopened_select(conn)}, {_repost_select(conn)},
               skills, salary_text, salary_is_estimate, {salary_source_select(conn)},
               -- So a reader can fold a template's copies into one result (#114).
               {_job_column(conn, "description_sha")},
               -- The company's own name as its ATS reports it.
               -- company_domain is often a hostname discovery guessed and
               -- never verified (see resolve_company_names.py), so this is
               -- what belongs anywhere a human reads it. NULL for ATSes
               -- that expose no name (Lever, Workday), and the UI falls
               -- back to the domain.
               --
               -- A scalar subquery rather than a LEFT JOIN, deliberately:
               -- jobs and companies share ats, confidence and first_seen,
               -- and build_jobs_where emits bare unqualified column names
               -- because it is shared with the alert evaluator, which
               -- queries jobs on its own. Joining would make every one of
               -- those filters ambiguous and error the whole route out.
               {company_name_select},
               {logo_select},
               {score_sql} AS match_score
        {page_sql}
        """,
        # In the order SQLite binds them: the SELECT's score expression,
        # then WHERE, then the same expression again in ORDER BY.
        [*score_args, *page_args],
    ).fetchall()
    if page_ids is not None:
        at = {r[1]: i for i, r in enumerate(page_ids)}
        rows = sorted(rows, key=lambda r: at[r["id"]])

    return {
        "jobs": [{**dict(r), "staffing": r["company_domain"] in STAFFING_DOMAINS} for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        # Echoed back so the board can mark which chips on a row are the
        # ones that put it there, and can say what it is matching on
        # without re-parsing the URL it was handed.
        "matched_skills": wanted,
        # What the search actually asked, so the board can say so rather
        # than leave a reader guessing: the terms used, any past the
        # limit that were not, and whether every term had to appear.
        "search": _search_reply(params),
    }


def _search_reply(params: dict) -> dict:
    """What the search actually asked, so the board can say so: the terms
    used, any past the limit, whether every term had to appear, and the
    related phrases it also matched ("Also matching ...") unless the
    reader asked to search exactly."""
    q = search_query(params)
    return {"terms": list(q.terms), "ignored": list(q.ignored), "mode": q.combine,
            "exact": not q.expand, "expanded": list(q.expanded)}


# /jobs/{id}: a stable permalink, separate from job.url (which the ATS
# can 404 once a role closes). Always resolves, answering with closed_at
# set if the job has closed, so a saved link never just dead-ends.

def _description_from_s3(job_id: str) -> str | None:
    """The job's description blob, or None for anything unusable.

    Silent on failure on purpose: this is one of two places the text can
    live, and the caller still has the column. A missing blob is the
    normal state for every job written before this shipped.
    """
    bucket = os.environ.get("DATA_BUCKET")
    if not bucket:
        return None
    try:
        body = _status_s3.get_object(Bucket=bucket, Key=f"descriptions/{job_id}.json")["Body"].read()
        return json.loads(body).get("description") or None
    except Exception:
        return None


def route_job_detail(job_id: str) -> dict | None:
    """One listing, including its full description.

    The description is read from its own S3 object first and falls back
    to the column. Descriptions are ~94% of jobs-read.db's 1.2GB, and
    every reader of that file has to fit it in Lambda's 10GB /tmp, so
    they are moving out to make the snapshot small enough to rebuild
    often and cheap enough to pull inside a request. This route's own
    response shape does not change: /api/jobs/{id} is a public surface
    (see PRODUCT.md) and callers should never have to know where the
    text is stored.

    S3 is tried first deliberately, even while the column is still
    populated, so the new path is exercised in production now rather
    than the first time the column goes away.
    """
    conn = get_connection()
    # Same two company columns the list route selects, and guarded the
    # same way. Without logo_url here the detail drawer had nothing to
    # render and fell back to the browser guessing an icon, so the same
    # company could show a resolved logo in one place and a lettered
    # square in the other. Reported live from a screenshot showing
    # exactly that, in reverse: the list had the resolved URL and it was
    # the resolved URL that was failing.
    company_name_select = (
        "(SELECT company_name FROM companies WHERE domain = jobs.company_domain) AS company_name"
        if _has_company_name(conn) else "NULL AS company_name"
    )
    logo_select = (
        "(SELECT logo_url FROM companies WHERE domain = jobs.company_domain) AS logo_url"
        if _has_company_column(conn, "logo_url") else "NULL AS logo_url"
    )
    row = conn.execute(
        f"""
        SELECT id, company_domain, ats, external_id, title, location, department,
               {category_sql(conn)} AS category, seniority,
               workplace_type, {_apply_url_select(conn)},
               posted_at, description, {_confidence_select(conn)}, first_seen, last_seen, {_confirmed_open_select(conn)}, closed_at,
               {_reopened_select(conn)}, {_repost_select(conn)},
               {company_name_select},
               {logo_select}
        FROM jobs WHERE id = ?
        """,
        (job_id,),
    ).fetchone()
    if not row:
        return None
    job = dict(row)
    job["staffing"] = job["company_domain"] in STAFFING_DOMAINS
    blob = _description_from_s3(job_id)
    if blob:
        job["description"] = blob
    # Read from the text, not stored: every listing has it at once, and no
    # column or backfill touches the live jobs.db.
    job["automation_opt_out"] = automation_opt_out(job.get("description") or "")
    return job


# /health

_status_s3 = boto3.client("s3")


def _read_status(bucket: str, key: str, stale_minutes: float) -> dict:
    """Shared logic for reading a status.json-shaped file (phase/detail/at,
    written by _write_status in scrape_handler.py, scrape_workday_handler.py,
    or scrape_maintenance_handler.py) and flagging a stuck/orphaned
    non-idle write as stale rather than trusting it forever.
    """
    try:
        obj = _status_s3.get_object(Bucket=bucket, Key=key)
        status = json.loads(obj["Body"].read())
    except Exception:
        # No such file yet (first deploy of this feature), or S3
        # hiccuped -- "unknown" is honest here, not a fabricated phase.
        return {"phase": "unknown", "detail": "", "at": None}

    # A non-idle, non-error phase that's been sitting for a long time is
    # an orphaned write from a crashed/killed run, not one still actually
    # in progress.
    stale = False
    try:
        age_minutes = (datetime.now(timezone.utc) - datetime.fromisoformat(status["at"])).total_seconds() / 60
        stale = status.get("phase") not in ("idle", "error") and age_minutes > stale_minutes
    except (KeyError, ValueError, TypeError):
        pass
    if stale:
        return {**status, "phase": "unknown", "detail": "last status update is stale"}
    return status


def route_pipeline_status() -> dict:
    """What the scrape pipeline is actually doing right now -- both the
    scrape side (scraping/loading/sending alerts/idle/error, status.json,
    written by scrape_handler.py and scrape_workday_handler.py) and the
    merge side (merging/idle/error, merge-status.json, written by
    scrape_maintenance_handler.py) -- not just "when was jobs-read.db
    last updated," which says nothing about whether a run is even in
    progress. Reported live: "syncing..." with a countdown reads as
    "something might be happening" regardless of whether anything
    actually is.

    Two separate keys/staleness thresholds, not one shared file: the
    scrape side runs every 5-10 minutes; the merge side runs hourly.
    Sharing one file would mean the merge's own "merging" phase gets
    overwritten by the very next fast-poll write within seconds -- the
    exact scenario the staleness check below exists to catch for a
    genuinely crashed run, just happening on nearly every real merge
    instead of only on a crash.
    """
    bucket = os.environ.get("DATA_BUCKET")
    if not bucket:
        empty = {"phase": "unknown", "detail": "", "at": None}
        return {"scrape": {**empty, "run": None}, "merge": empty, "upstream": upstream_status()}
    return {
        "upstream": upstream_status(),
        # Both pipelines finish well under this in practice (the
        # fast-poll in under a minute, discover in ~20).
        "scrape": _read_status(bucket, "status.json", stale_minutes=30),
        # A real merge finishes in well under 2 minutes -- 15 is generous
        # headroom, not a guess at the actual duration.
        "merge": _read_status(bucket, "merge-status.json", stale_minutes=15),
    }


# The services this site runs on, read off their public status pages and
# kept only while something is wrong, each with what that means here.
# frontend/upstream.js shows them as a warning badge; nothing otherwise.
STATUSPAGES = [
    ("https://www.githubstatus.com/api/v2/summary.json", "GitHub", {
        "Actions": "site updates are delayed, this version may be outdated",
    }),
    ("https://www.cloudflarestatus.com/api/v2/summary.json", "Cloudflare", {
        "CDN/Cache": "pages may load slowly or not at all",
        "Network": "pages may load slowly or not at all",
        "Authoritative DNS": "the site may be unreachable",
        "Tunnel": "job search and the board may not load",
        "Workers": "the MCP server isn't responding",
    }),
]
# A Workers incident on Cloudflare's page is often their API or dashboard
# only: on 2026-11-23 "Workers API - Delayed or Inconsistent Responses"
# kept the badge up for a day while /mcp answered in 0.2s. So the badge
# shows a Workers problem only while the MCP Worker itself fails.
MCP_URL = "https://oceanofjobs.com/mcp"
AWS_HEALTH = "https://health.aws.amazon.com/public/currentevents"
UPSTREAM_TTL_S = 300
_upstream = {"at": 0.0, "items": [], "busy": False}


def statuspage_problems(summary: dict, vendor: str, effects: dict) -> list:
    out = []
    for c in summary.get("components") or []:
        status = c.get("status")
        if c.get("name") in effects and status != "operational":
            # The vendor's own incident title, shown on hover.
            detail = next((i.get("name") for i in summary.get("incidents") or []
                           if c["name"] in [x.get("name") for x in i.get("components") or []]), None)
            out.append({"service": f"{vendor} {c['name']}",
                         "level": "outage" if status in ("partial_outage", "major_outage") else "degraded",
                         "effect": effects[c["name"]], **({"detail": detail} if detail else {})})
    return out


def mcp_answers() -> bool:
    import urllib.request
    req = urllib.request.Request(MCP_URL, data=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}', headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream", "User-Agent": "oceanofjobs-status"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def aws_problems(events: list) -> list:
    # Everything but CloudFront runs in il-central-1: the box, the
    # scrapers, S3 and the alert emails.
    out = []
    for e in events or []:
        svc = e.get("service") or ""
        if svc.endswith("-il-central-1"):
            effect = "new listings and alert emails may be delayed"
        elif svc.startswith("cloudfront"):
            effect = "pages may load slowly or not at all"
        else:
            continue
        out.append({"service": f"AWS {e.get('service_name') or svc}", "level": "degraded", "effect": effect})
    return out


def _fetch_json(url: str):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "oceanofjobs-status"})
    with urllib.request.urlopen(req, timeout=5) as r:
        body = r.read()
    # AWS answers in UTF-16 with a byte order mark.
    return json.loads(body.decode("utf-16") if body[:2] in (b"\xff\xfe", b"\xfe\xff") else body)


def _refresh_upstream():
    items = []
    for url, vendor, effects in STATUSPAGES:
        try:
            items += statuspage_problems(_fetch_json(url), vendor, effects)
        except Exception:
            pass  # a status page we cannot read reports nothing, not an outage
    try:
        items += aws_problems(_fetch_json(AWS_HEALTH))
    except Exception:
        pass
    if any(i["service"] == "Cloudflare Workers" for i in items) and mcp_answers():
        items = [i for i in items if i["service"] != "Cloudflare Workers"]
    _upstream.update(items=items, at=time.time(), busy=False)


def upstream_status() -> list:
    """The last answer, refreshed in the background once it is older
    than UPSTREAM_TTL_S, so no request waits on three outside sites."""
    if time.time() - _upstream["at"] > UPSTREAM_TTL_S and not _upstream["busy"]:
        _upstream["busy"] = True
        threading.Thread(target=_refresh_upstream, daemon=True).start()
    return _upstream["items"]


def route_geo(event: dict) -> dict:
    """The viewer's own country, for the frontend to offer a local
    default without imposing one. X-Viewer-Country first: the viewer's
    CF-IPCountry as CloudFront's request function saved it, because the
    box sits behind Cloudflare too and CF-IPCountry arrives here
    re-stamped with the CloudFront edge's country. CF-IPCountry second,
    right whenever nothing sits between Cloudflare and this code.
    CloudFront-Viewer-Country last: while the zone is proxied through
    Cloudflare, CloudFront only ever sees Cloudflare's own IP, so ITS
    header reports whichever Cloudflare PoP took the request, not where
    the person actually is. None of them reaches this code unless
    /api/geo's own cache behavior forwards it -- /api/* strips every
    header (see infra/cloudfront.tf).

    Answers null rather than guessing. An absent or unusable value
    means the frontend shows no prompt at all, which is the right
    failure: a wrong country guess is worse than none, and this is
    only ever a suggestion the visitor can ignore.
    """
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    for key in ("x-viewer-country", "cf-ipcountry", "cloudfront-viewer-country"):
        raw = (headers.get(key) or "").strip().upper()
        # XX is Cloudflare's own "couldn't tell", T1 is Tor. Both are
        # real values it sends, neither is a country.
        if len(raw) == 2 and raw.isalpha() and raw not in ("XX", "T1"):
            return {"country": raw, "source": key}
    return {"country": None, "source": None}


# How many clustering warnings /api/health hands back. See route_health.
HEALTH_WARNING_SAMPLE = 20


def route_health() -> dict:
    """Confirms the DB is actually reachable and reports pipeline
    freshness, not just "the Lambda is running." A 200 with ok=True here
    only means the process started; the real liveness signal is whether
    the query below succeeds and how old last_checked is.
    """
    conn = get_connection()
    # The job counts come from meta when the loader has written them
    # (update_meta, since the box), and are counted here otherwise. The
    # two table scans were the whole cost of this route on a file too
    # big for the page cache.
    meta_counts = dict(conn.execute(
        "SELECT key, value FROM meta WHERE key IN ('jobs_total', 'jobs_open')"
    ).fetchall())
    if "jobs_total" in meta_counts and "jobs_open" in meta_counts:
        counts_sql = f"{int(meta_counts['jobs_total'])} AS jobs_total, {int(meta_counts['jobs_open'])} AS jobs_open,"
    else:
        counts_sql = ("(SELECT COUNT(*) FROM jobs) AS jobs_total, "
                      "(SELECT COUNT(*) FROM jobs WHERE closed_at IS NULL) AS jobs_open,")
    row = conn.execute(
        f"""
        SELECT
          {counts_sql}
          (SELECT COUNT(*) FROM companies WHERE ats IS NOT NULL) AS companies_resolved,
          (SELECT MAX(last_checked) FROM companies) AS last_checked
        """
    ).fetchone()
    minutes_since_check = None
    if row["last_checked"] is not None:
        mins = conn.execute(
            "SELECT (julianday('now') - julianday(?)) * 1440.0 AS mins", (row["last_checked"],)
        ).fetchone()["mins"]
        if mins is not None:
            minutes_since_check = round(mins, 1)
    # Set by load_to_sqlite.py's check_timestamp_clustering (every load,
    # any source) -- the real signature both the gloat.com Comeet bug and
    # the Workday "Posted Today" bug shared: many jobs across DIFFERENT
    # companies stamped with the exact identical posted_at. Empty string
    # (not missing) once any load has run -- "" is a real, checked-and-
    # clean result, not "never checked."
    clustering_row = conn.execute(
        "SELECT value FROM meta WHERE key = 'timestamp_clustering_warnings'"
    ).fetchone()
    all_warnings = clustering_row["value"].split("; ") if clustering_row and clustering_row["value"] else []
    # Capped, hard. This is a liveness ping every open tab polls every
    # two minutes, and the warnings had grown to 8,372 of them, 767KB in
    # one meta row, which this route was returning in full: measured on
    # the box at 784,848 bytes and 24.4 seconds per call. A board with a
    # handful of tabs open was spending the whole machine on it.
    #
    # Twenty is enough to see what is happening and the count says how
    # much more there is. The full list is in the loader's own log,
    # which is where somebody debugging this actually reads it.
    clustering_warnings = all_warnings[:HEALTH_WARNING_SAMPLE]
    # The proof that reopened_at works in production, which a null in a
    # job cannot give: whether the live table has the column, and, from
    # the loader's meta notes (note_reopened), how many reappearances it
    # has written and the latest job and time. Reading that job back from
    # /api/jobs/{id} closes the round trip.
    reopened_meta = dict(conn.execute(
        "SELECT key, value FROM meta WHERE key IN ('reopened_count', 'reopened_last_at', 'reopened_last_id')"
    ).fetchall())
    return {
        "ok": True,
        "db_reachable": True,
        # This container's own snapshot and background refresh (api/db.py).
        # Each Lambda container has its own, so two calls can differ.
        "snapshot": db_status(),
        "jobs_total": row["jobs_total"],
        "jobs_open": row["jobs_open"],
        "companies_resolved": row["companies_resolved"],
        "last_checked": row["last_checked"],
        "minutes_since_check": minutes_since_check,
        # Measured by loader/precompute.py listing_delay, never live.
        "listing_delay": (_precomputed_json("stats.json") or {}).get("listing_delay"),
        "timestamp_clustering_warnings": clustering_warnings,
        "timestamp_clustering_warning_count": len(all_warnings),
        "reappeared": {
            "column": _reopened_select(conn) == "reopened_at",
            "recorded": int(reopened_meta.get("reopened_count") or 0),
            "last_at": reopened_meta.get("reopened_last_at"),
            "last_job_id": reopened_meta.get("reopened_last_id"),
        },
    }


# /companies

def route_companies(params: dict) -> dict:
    conn = get_connection()
    where = ["1=1"]
    args: list = []

    if bool_param(params, "resolved_only"):
        where.append("ats IS NOT NULL")

    if params.get("ats"):
        ats_list = [a.strip() for a in params["ats"].split(",") if a.strip()]
        where.append("ats IN (%s)" % ",".join("?" * len(ats_list)))
        args.extend(ats_list)

    where_sql = " AND ".join(where)
    rows = conn.execute(
        f"""
        SELECT domain, ats, token, confidence, job_count, tried, error, first_seen, last_checked
        FROM companies
        WHERE {where_sql}
        ORDER BY domain ASC
        """,
        args,
    ).fetchall()
    return {"companies": [dict(r) for r in rows], "total": len(rows)}


# /stats

# /contact: the contact page's form, sent on as one email. No account
# needed, so it is throttled by shape rather than identity: a hidden
# field a person never fills, hard length caps, and a message that has
# to say something. The reply address is the sender's, so answering is
# one click; the mail itself comes from the alerts sender, the one
# address SES is verified for.
# info@ goes to the CRM's inbox, which also forwards a copy to the owner.
CONTACT_TO = os.environ.get("CONTACT_TO", "info@oceanofjobs.com")
CONTACT_FROM = os.environ.get("ALERTS_FROM_EMAIL", "alerts@oceanofjobs.com")
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[a-z]{2,}$", re.I)
_ses_client = None


def route_contact(body: dict) -> tuple[int, dict]:
    if body.get("website"):  # the honeypot; a browser never fills it
        return 200, {"ok": True}
    name = str(body.get("name") or "").strip()[:120]
    email = str(body.get("email") or "").strip()[:254]
    message = str(body.get("message") or "").strip()
    if not _EMAIL_RE.match(email):
        return 400, {"error": "Enter a valid email so we can reply."}
    if len(message) < 10:
        return 400, {"error": "Write at least 10 characters."}
    if len(message) > 5000:
        return 400, {"error": "Keep the message to 5,000 characters or fewer."}
    global _ses_client
    if _ses_client is None:
        _ses_client = boto3.client("sesv2")
    text = f"From: {name or '(no name)'} <{email}>\n\n{message}\n"
    try:
        _ses_client.send_email(
            FromEmailAddress=CONTACT_FROM,
            Destination={"ToAddresses": [CONTACT_TO]},
            ReplyToAddresses=[email],
            Content={"Simple": {"Subject": {"Data": f"oceanofjobs.com contact: {name or email}"[:200]},
                                "Body": {"Text": {"Data": text}}}},
        )
    except Exception as e:
        print(f"contact mail failed: {e!r}")
        return 502, {"error": "Couldn't send your message. Try again in a few minutes."}
    return 200, {"ok": True}


# /facets: per-option counts for the board's own filter dropdowns
# (Category, Location, Company), scoped to whatever ELSE is currently
# selected. Reported live: picking "Security" showed 369 (every open
# Security role anywhere), and picking Israel-only on top of it still
# showed 369 in the dropdown even though the board itself dropped to 98
# -- the dropdown counts came from /stats' top_departments/top_locations,
# which are deliberately global (that endpoint's own docstring: "every
# other field stays global," true for the Market Stats dashboard, wrong
# for a filter option's own count). Standard faceted-search convention:
# an option's count answers "how many would I see if I ALSO picked
# this," so it's computed with every OTHER currently active filter
# applied but that option's OWN filter key excluded -- picking Security
# doesn't need to already be selected to see its current count, and
# selecting it shouldn't make its own count self-referential.
# Precomputed aggregates, written by the applier right after it pushes a
# snapshot (loader/precompute.py). Cached per container on the same 60s
# clock db.py uses for the snapshot itself, so a request pays at most one
# S3 read a minute and usually none.
_PRECOMPUTED_TTL = 60.0
# Same variable loader/precompute.py publishes under; see its PREFIX.
PRECOMPUTED_PREFIX = os.environ.get("PRECOMPUTED_PREFIX", "precomputed/")
_precomputed: dict[str, tuple[float, dict | None]] = {}


def _precomputed_json(name: str) -> dict | None:
    """The applier's answer, or None meaning compute it here instead.

    None is not an error. It is the normal state for the window between
    this code deploying and the next merge producing the file, and for
    any run where writing it failed. Code ships in seconds and the
    snapshot only changes when the merge next runs: assuming the new
    thing is already there has taken this API down before, so the live
    path stays reachable rather than becoming dead code.
    """
    now = time.monotonic()
    cached = _precomputed.get(name)
    if cached is not None and now - cached[0] < _PRECOMPUTED_TTL:
        return cached[1]
    bucket = os.environ.get("DATA_BUCKET")
    value = None
    if bucket:
        try:
            body = _status_s3.get_object(Bucket=bucket, Key=f"{PRECOMPUTED_PREFIX}{name}")["Body"].read()
            value = json.loads(body)
        except Exception as e:
            print(f"precomputed/{name} unavailable, computing live: {e!r}")
    _precomputed[name] = (now, value)
    return value


def _live_freshness() -> tuple[dict, dict]:
    """The two clock-shaped fields of a stats response, read now.

    Cheap on purpose: MAX over an indexed column and a six-row table.
    The expensive part of /api/stats is the aggregates, which stay
    precomputed.
    """
    conn = get_connection()
    meta = {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM meta")}
    last_checked = conn.execute("SELECT MAX(last_checked) AS latest FROM companies").fetchone()["latest"]
    minutes = None
    if last_checked is not None:
        mins = conn.execute(
            "SELECT (julianday('now') - julianday(?)) * 1440.0 AS mins", (last_checked,)
        ).fetchone()["mins"]
        if mins is not None:
            minutes = round(mins, 1)
    return {"last_checked": last_checked, "minutes_since_update": minutes}, meta


def _unfiltered_confidence(params: dict) -> str | None:
    """The confidence variant this request wants, or None if it carries
    any other filter and so has no precomputed answer.

    Compares the generated WHERE rather than listing parameter names, so
    a filter added to build_jobs_where later cannot quietly start being
    served a precomputed answer that ignores it. Confidence is held
    constant on both sides and returned separately, because it is the
    one filter the board always sends: it defaults to "all" where the
    API defaults to "verified", and treating that as "filtered" meant
    the precomputed facets were never once used by the page they were
    built for.

    The comparison itself now lives in aggregates.has_board_filters,
    which /api/stats needs to ask the same question of. This adds the
    variant name on top of it, which is the only part facets needs and
    stats does not.
    """
    if has_board_filters(params):
        return None
    return params.get("confidence") or "verified"


def route_facets(params: dict) -> dict:
    # Facets are filter-dependent by design: each one is counted with
    # every OTHER active filter applied, so only the unfiltered case can
    # be precomputed. That is also the one every page load asks for.
    variant = _unfiltered_confidence(params)
    place = ""
    if variant is None and (params.get("country") or "").strip().upper() == "IL" and not params.get("city"):
        # Israel alone is precomputed too (see precompute.py for why).
        # Asked the same way: is the board unfiltered once the country
        # is set aside? Anything else narrowing it means a live answer.
        rest = {k: v for k, v in params.items() if k != "country"}
        variant = _unfiltered_confidence(rest)
        place = ":IL"
    if variant is not None:
        ready = _precomputed_json("facets.json")
        # The tech view is its own variant ("all:tech"), written beside
        # the plain one since 2026-09-21. A snapshot from before has no
        # such key and falls through to a live count, which is correct
        # and stops being needed one merge after this ships.
        if (params.get("roles") or "").lower() == "tech":
            variant = f"{variant}:tech"
        variant += place
        if isinstance(ready, dict) and variant in ready:
            return ready[variant]
    # Live facets, kept per worker for ten minutes like scoped stats: a
    # Best matches view carries the reader's own skills, so no artifact
    # can hold it, and its first answer costs seconds.
    import time as _t
    ck = "facets?" + "&".join(f"{k}={params[k]}" for k in sorted(params) if params.get(k) not in (None, "", False))
    hit = _scoped_cache.get(ck)
    if hit and hit[0] > _t.monotonic():
        return hit[1]
    # The location tree is counted with country and city set aside, so
    # it is the same for every place under the same other filters. From
    # the artifact when those filters are a precomputed variant (tech
    # roles alone, say), else from this worker's cache, else live once.
    rest = {k: v for k, v in params.items() if k not in ("country", "city")}
    locations = None
    rest_variant = _unfiltered_confidence(rest)
    if rest_variant is not None:
        if (params.get("roles") or "").lower() == "tech":
            rest_variant = f"{rest_variant}:tech"
        ready = _precomputed_json("facets.json")
        if isinstance(ready, dict) and isinstance(ready.get(rest_variant), dict):
            locations = ready[rest_variant].get("locations")
    pk = "places?" + "&".join(f"{k}={rest[k]}" for k in sorted(rest) if rest.get(k) not in (None, "", False))
    if locations is None:
        phit = _scoped_cache.get(pk)
        if phit and phit[0] > _t.monotonic():
            locations = phit[1]
    with expensive.guard("live_aggregate"):
        out = compute_facets(get_connection(), params, locations=locations)
    if len(_scoped_cache) >= _SCOPED_MAX:
        _scoped_cache.clear()
    _scoped_cache[ck] = (_t.monotonic() + _SCOPED_TTL_S, out)
    if pk not in _scoped_cache or _scoped_cache[pk][0] <= _t.monotonic():
        _scoped_cache[pk] = (_t.monotonic() + _SCOPED_TTL_S, out.get("locations"))
    return out


# Scoped blocks computed live, kept per gunicorn worker for ten minutes.
# The numbers move a few times an hour and a cold one costs up to a
# minute of disk (see precompute.py), so a repeat within the window is
# served from memory.
_SCOPED_TTL_S = 600.0
_SCOPED_MAX = 256
_scoped_cache: dict[str, tuple[float, dict]] = {}


def _scoped_stats(params: dict, ready: dict | None) -> dict:
    import time as _t
    key = scoped_variant_key(params)
    if key and ready and key in (ready.get("scoped_variants") or {}):
        return ready["scoped_variants"][key]
    ck = "&".join(f"{k}={params[k]}" for k in sorted(params) if params.get(k) not in (None, "", False))
    hit = _scoped_cache.get(ck)
    if hit and hit[0] > _t.monotonic():
        return hit[1]
    with expensive.guard("live_aggregate"):
        out = compute_scoped_stats(get_connection(), params)
    if len(_scoped_cache) >= _SCOPED_MAX:
        _scoped_cache.clear()
    _scoped_cache[ck] = (_t.monotonic() + _SCOPED_TTL_S, out)
    return out


def route_stats(params: dict | None = None) -> dict:
    params = params or {}
    # A filtered request gets a scoped block on top of the artifact
    # rather than a fresh compute of the whole response. Everything in
    # the artifact is global BY DEFINITION of this contract (the 14-day
    # series, top_departments, by_ats and the rest describe the market,
    # not a result set), so a filtered caller's copy of those fields is
    # byte-identical to the unfiltered one and recomputing them buys
    # nothing. It costs plenty: compute_stats is twenty queries and
    # measured 7.03s live, against 0.30s for a precomputed read, and
    # /api/stats?israel_only=1 is already precomputed on purpose (see
    # top_locations_israel). Falling all the way through the way
    # route_facets does would have made that request twenty times
    # slower to gain nothing, so only the scoped block is live: three
    # queries, added below.
    filtered = has_board_filters(params)
    ready = _precomputed_json("stats.json")
    if ready is not None:
        # israel_only is the only thing that changes this response, and it
        # changes exactly one field, so both versions of that field ship
        # in one object rather than two near-identical files.
        out = {k: v for k, v in ready.items() if k != "top_locations_israel"}
        if bool_param(params, "israel_only"):
            out["top_locations"] = ready.get("top_locations_israel", out.get("top_locations", []))
        if filtered:
            out["scoped"] = _scoped_stats(params, ready)
        elif (params.get("roles") or "").lower() == "tech":
            # The default view: narrowed by roles alone, whose scoped
            # block the merge precomputes as scoped_tech. Missing only
            # on a snapshot from before it existed.
            out["scoped"] = ready.get("scoped_tech")
            if not out["scoped"]:
                with expensive.guard("live_aggregate"):
                    out["scoped"] = compute_scoped_stats(get_connection(), params)
        # Two fields in here are clocks, not aggregates, and freezing a
        # clock for fifteen minutes makes it wrong rather than stale.
        # Reported live: the Data Health tile read "19M old" while the
        # pipeline was four minutes behind, because the artifact carried
        # the timestamp from when it was built.
        #
        # Refreshed from the snapshot on every request. This is one
        # indexed MAX and a six-row table read, which is nothing like the
        # aggregates the artifact exists to avoid.
        try:
            out["freshness"], out["meta"] = _live_freshness()
        except Exception as e:
            print(f"couldn't refresh freshness on precomputed stats: {e!r}")
        return out
    # No artifact: compute_stats attaches the same scoped key itself, so
    # both paths answer the same shape. Kept in the same ten-minute cache
    # as the scoped blocks: the full compute is twenty queries, and on
    # 2026-09-27, with the artifact missing, every request ran them and
    # each took 125s while the disk thrashed.
    import time as _t
    ck = "stats-full?" + "&".join(f"{k}={params[k]}" for k in sorted(params) if params.get(k) not in (None, "", False))
    hit = _scoped_cache.get(ck)
    if hit and hit[0] > _t.monotonic():
        return hit[1]
    with expensive.guard("live_aggregate"):
        out = compute_stats(get_connection(), params)
    if len(_scoped_cache) >= _SCOPED_MAX:
        _scoped_cache.clear()
    _scoped_cache[ck] = (_t.monotonic() + _SCOPED_TTL_S, out)
    return out


# /me/alerts: the one write surface on this whole API. Cognito-JWT-gated
# at the API Gateway layer (infra/apigateway.tf), not just in application
# code -- an unauthenticated request never reaches this Lambda for these
# routes at all. Backed by DynamoDB, not jobs.db: a per-user, low-volume,
# write-heavy table has nothing in common with the read-only, batch-
# loaded job data, and putting it in the same SQLite file would mean
# every fast-poll re-upload of jobs.db could race a user's own write.
#
# alert item shape: {user_id (Cognito sub), alert_id (uuid4), filter (the
# same query-param dict /api/jobs accepts), created_at, active,
# last_notified_at}. alerts.py (the evaluator, running in the scrape-fast
# Lambda after each fast-poll) reads this same table and feeds `filter`
# straight into job_filters.build_jobs_where -- an alert matches exactly
# what its owner would see applying those same filters on the live board,
# not a second approximation of it.

_LOGO_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,78}[a-z0-9]$")
_LOGO_CACHE_DIR = Path(os.environ.get("LOGO_CACHE_DIR", "/var/lib/otj/logo-cache"))
_LOGO_MAX_BYTES = 2 * 1024 * 1024
_LOGO_TTL_S = 7 * 24 * 3600
_LOGO_MISS_TTL_S = 24 * 3600
_LOGO_MISS = "miss:2"  # bumped when the route learns a new place to look


def _real_icon(got: tuple[str, bytes] | None) -> tuple[str, bytes] | None:
    """A fetched image, unless it is Google's 16x16 "nothing found"
    placeholder: a PNG's IHDR carries its size at bytes 16 to 24."""
    if not got:
        return None
    ct, body = got
    if body[:8] == b"\x89PNG\r\n\x1a\n" and len(body) >= 24:
        w = int.from_bytes(body[16:20], "big")
        h = int.from_bytes(body[20:24], "big")
        if w == 16 and h == 16:
            return None
    return got


# What a logo may be, by declared type and by its own first bytes. The
# type alone was trusted before, and a company site that served HTML or
# script under an image/* label had it served back from this origin
# (security review, 2026-10-03). SVG stays: dozens of real logos are SVG,
# and _logo_response's sandbox CSP stops one opened as a page from
# running anything.
_LOGO_SIGNATURES = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/jpg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/x-icon": (b"\x00\x00\x01\x00", b"\x89PNG\r\n\x1a\n"),
    "image/vnd.microsoft.icon": (b"\x00\x00\x01\x00", b"\x89PNG\r\n\x1a\n"),
}
# Each fetch gets this long in all, however the remote host paces its
# bytes: requests' timeout restarts on every read, so a host that dripped
# a byte every few seconds held a gunicorn thread indefinitely.
_LOGO_FETCH_DEADLINE_S = 6.0
# New fetches at once, per worker. A logo that is not cached costs a
# thread for up to the deadline; past this many the request is answered
# 503 (the page falls back to the company's initial) and nothing is
# cached, so the next view tries again.
_logo_fetch_permits = threading.BoundedSemaphore(2)


def _logo_bytes_ok(ct: str, body: bytes) -> bool:
    if ct in _LOGO_SIGNATURES:
        return body.startswith(_LOGO_SIGNATURES[ct])
    if ct == "image/webp":
        return body[:4] == b"RIFF" and body[8:12] == b"WEBP"
    if ct == "image/avif":
        return body[4:12] in (b"ftypavif", b"ftypavis")
    if ct == "image/svg+xml":
        head = body[:2048].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
        return head.startswith((b"<svg", b"<?xml", b"<!--", b"<!doctype svg")) and b"<svg" in body[:4096].lower()
    return False


def _fetch_logo(url: str) -> tuple[str, bytes] | None:
    """The image behind a resolved logo URL, or None. Only an image whose
    bytes match its declared type, only up to 2MB, only within
    _LOGO_FETCH_DEADLINE_S, and only from the URL the resolver stored,
    never from a caller's own."""
    import requests

    started = time.monotonic()
    try:
        r = requests.get(url, timeout=(3, 3), stream=True,
                         headers={"User-Agent": "Mozilla/5.0 (compatible; oceanofjobs.com logo cache)"})
        ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if r.status_code != 200 or not ct.startswith("image/"):
            return None
        chunks, size = [], 0
        while True:
            if time.monotonic() - started > _LOGO_FETCH_DEADLINE_S:
                return None
            chunk = r.raw.read(64 * 1024, decode_content=True)
            if not chunk:
                break
            size += len(chunk)
            if size > _LOGO_MAX_BYTES:
                return None
            chunks.append(chunk)
        body = b"".join(chunks)
        if not body or not _logo_bytes_ok(ct, body):
            return None
        return ct, body
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            r.close()
        except Exception:  # noqa: BLE001
            pass


def route_company_logo(domain: str, conn=None, fetch=None, cache_dir: Path | None = None) -> dict:
    """GET /api/logo/{domain}: the company's resolved logo, fetched once
    from where the resolver found it and kept on disk for a week; a
    miss is kept for a day so a dead URL is not asked again on every
    open. The domain has to be a company on the board, and the image
    comes from that row's own logo_url, so this cannot be pointed at an
    arbitrary host. Served with a week of cache, which CloudFront and
    the mail clients' image proxies both honour."""
    import base64
    import hashlib
    import time

    domain = (domain or "").split("?")[0].strip().lower()
    if domain.endswith(".png"):
        domain = domain[:-4]
    if not _LOGO_DOMAIN_RE.match(domain):
        return _response(404, json.dumps({"error": "no such company"}))
    cache_dir = cache_dir or _LOGO_CACHE_DIR
    key = hashlib.sha1(domain.encode("utf-8")).hexdigest()
    blob, meta = cache_dir / f"{key}.bin", cache_dir / f"{key}.ct"
    now = time.time()
    try:
        if meta.exists():
            age = now - meta.stat().st_mtime
            ct = meta.read_text(encoding="utf-8").strip()
            # A miss is marked with the code's own version, so a miss
            # from before the Google fallback below existed is retried.
            if ct == _LOGO_MISS and age < _LOGO_MISS_TTL_S:
                return _response(404, json.dumps({"error": "no logo"}))
            if not ct.startswith("miss") and age < _LOGO_TTL_S and blob.exists():
                cached = blob.read_bytes()
                if _logo_bytes_ok(ct, cached):
                    return _logo_response(ct, cached)
    except OSError:
        pass

    conn = conn or get_connection()
    row = conn.execute("SELECT logo_url FROM companies WHERE domain = ?", (domain,)).fetchone()
    if row is None:
        return _response(404, json.dumps({"error": "no such company"}))
    url = row[0] or ""
    get = fetch or _fetch_logo
    if not _logo_fetch_permits.acquire(timeout=1.0):
        resp = _response(503, json.dumps({"error": "busy"}))
        resp["headers"]["Retry-After"] = "5"
        resp["headers"]["Cache-Control"] = "no-store"
        return resp
    try:
        return _fetch_and_cache_logo(domain, url, get, blob, meta, cache_dir)
    finally:
        _logo_fetch_permits.release()


def _fetch_and_cache_logo(domain, url, get, blob, meta, cache_dir) -> dict:
    got = get(url) if url.startswith(("http://", "https://")) else None
    # The resolved URL can refuse a server: HelloFresh's icon answers 403
    # to anything that is not a browser (2026-10-01), and the board used
    # to load it from the browser. Google's favicon service is a neutral
    # host that has most of them; its "nothing found" answer is a 16x16
    # placeholder served as a success, so that size is read as a miss.
    if not got:
        got = _real_icon(get(f"https://www.google.com/s2/favicons?domain={quote(domain)}&sz=64"))
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        if got:
            blob.write_bytes(got[1])
            meta.write_text(got[0], encoding="utf-8")
        else:
            meta.write_text(_LOGO_MISS, encoding="utf-8")
    except OSError:
        pass
    if not got:
        return _response(404, json.dumps({"error": "no logo"}))
    return _logo_response(got[0], got[1])


def _logo_response(content_type: str, body: bytes) -> dict:
    import base64

    # Sandboxed and unsniffable: a logo opened as a page (an SVG, say)
    # runs no script and loads nothing, and no browser reads the bytes as
    # anything but the declared image type.
    return {"statusCode": 200,
            "headers": {"Content-Type": content_type, "Cache-Control": f"public, max-age={_LOGO_TTL_S}",
                        "X-Robots-Tag": "noindex", "X-Content-Type-Options": "nosniff",
                        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
                        **CORS_HEADERS},
            "body": base64.b64encode(body).decode("ascii"), "isBase64Encoded": True}


def route_unsubscribe(user_id, alert_id, token) -> tuple[int, dict]:
    """Turn one alert off from its mail's unsubscribe link.

    The token is alerts.unsubscribe_token over the alert's key, so the
    URL in a mail works for that alert and no other; compare_digest so
    a wrong one takes as long to reject as a right one. An alert that no
    longer exists is a 404, not an error: the person is unsubscribed
    either way. Without a secret the route is closed, since every token
    would then verify.
    """
    import hmac as _hmac

    import unsubscribe_token as _unsub

    if not _unsub.SECRET:
        return 404, {"error": "unsubscribe links are not enabled"}
    if not (user_id and alert_id and token):
        return 400, {"error": "missing parameters"}
    if not _hmac.compare_digest(str(token), _unsub.unsubscribe_token(user_id, alert_id)):
        return 403, {"error": "bad token"}
    if alert_id == consent.EMAIL:
        # The newsletter's link: its key is the #email row, so the same
        # signature that guards an alert guards this.
        consent.set_newsletter(_alerts_table, user_id, False, source="link")
        return 200, {"unsubscribed": True, "newsletter": True}
    try:
        _alerts_table.update_item(
            Key={"user_id": user_id, "alert_id": alert_id},
            UpdateExpression="SET active = :f",
            ConditionExpression="attribute_exists(alert_id)",
            ExpressionAttributeValues={":f": False},
        )
    except _alerts_table.meta.client.exceptions.ConditionalCheckFailedException:
        return 404, {"error": "no alert with that id"}
    return 200, {"unsubscribed": True}


def _unsubscribe_html(heading: str, inner: str) -> str:
    """The unsubscribe pages, in the site's own head, bar and foot."""
    return (page_chrome.head(f"{heading} | Ocean of Jobs", heading, f"{page_chrome.SITE}/account", robots="noindex",
                             og_type="website")
            + page_chrome.topbar()
            + f"""  <main class="pg-main" id="main" tabindex="-1">
    <div class="pg-article">
      <h1 class="job-page-title pg-title">{heading}</h1>
      {inner}
    </div>
  </main>
{page_chrome.FOOT}""")


def unsubscribe_page(user_id, alert_id, token) -> str:
    """A person, not a mail client, opened the unsubscribe link: one
    button that POSTs it, so a link scanner's GET turns nothing off."""
    import html as _html
    from urllib.parse import urlencode as _urlencode

    action = "/api/alerts/unsubscribe?" + _urlencode({"u": user_id or "", "a": alert_id or "", "t": token or ""})
    if alert_id == consent.EMAIL:
        return _unsubscribe_html("Unsubscribe from product updates?", (
            "<p>You'll stop getting our emails about new features and product updates. Job alerts you set up stay as they are. "
            'You can subscribe again from <a href="/account#settings">your account settings</a>.</p>'
            f'<form method="post" action="{_html.escape(action)}"><button type="submit" class="pg-btn pg-btn-fill">Unsubscribe</button></form>'))
    return _unsubscribe_html("Unsubscribe from this alert?", (
        '<p>You\'ll stop getting email for this alert. Your other alerts stay as they are, and you can turn '
        'this one back on from <a href="/account">your account</a>.</p>'
        f'<form method="post" action="{_html.escape(action)}"><button type="submit" class="pg-btn pg-btn-fill">Unsubscribe</button></form>'))


def unsubscribed_page(status: int, body: dict) -> str:
    """What the person sees after the button: route_unsubscribe's answer."""
    if status == 200 and body.get("newsletter"):
        return _unsubscribe_html("Unsubscribed", "<p>You won't get any more product update emails. You can subscribe again from "
                                 '<a href="/account#settings">your account settings</a>.</p>')
    if status == 200:
        return _unsubscribe_html("Unsubscribed", '<p>You\'re unsubscribed from this alert. You can turn it back on from '
                                 '<a href="/account">your account</a>.</p>')
    if body.get("error") == "no alert with that id":
        return _unsubscribe_html("Unsubscribed", "<p>This alert no longer exists, so you won't get any more email from it.</p>")
    return _unsubscribe_html("This link doesn't work", '<p>This unsubscribe link doesn\'t work. Turn the alert off from '
                             '<a href="/account">your account</a>.</p>')


def route_list_alerts(user_id: str) -> dict:
    rows = apply.query_all(_alerts_table, user_id)
    # The profile and every saved job share this partition under
    # sentinel sort keys (see profile.py and saved.py), so they come back
    # from the same Query. The profile would render as an alert with no
    # filter; a saved job would put one row in the reader's alert list
    # per star, which for anyone who uses the Saved view is most of it.
    items = [i for i in rows
             if not str(i.get("alert_id") or "").startswith("#")  # the profile, the overview, its run marker
             and not is_saved_id(i.get("alert_id"))]
    return {"alerts": items}


def route_get_profile(user_id: str) -> dict:
    """The caller's own profile, or an empty one.

    Absent is not an error: everyone has a profile conceptually, most
    have never filled one in, and a 404 would make the page handle a
    case that is really just "no skills yet".
    """
    resp = _alerts_table.get_item(Key={"user_id": user_id, "alert_id": PROFILE_ID})
    item = resp.get("Item") or {}
    stored = empty_profile()
    # DynamoDB hands numbers back as Decimal, which json.dumps(default=str)
    # would send as "0"; MCP's get_preferences schema wants an integer.
    stored.update({k: int(item[k]) if isinstance(item[k], Decimal) else item[k] for k in stored if k in item})
    # The vocabularies ship with the profile rather than from their own
    # route. The page needs both to render at all, and a second copy of
    # the skill list in the frontend is exactly the drift this project
    # already created once between probe.py and the API.
    return {
        "profile": stored,
        "options": {"skills": SKILLS, "seniority": SENIORITY, "workplace": WORKPLACE, "cadence": CADENCE},
        # The full rules for frontend/cv_skills.js, the same ones probe.py
        # tags jobs with. The needles ship as well as the labels because
        # the CV analyser runs in the reader's own browser: the file is
        # never uploaded, so the matching has to happen there, and the
        # browser needs the same terms probe.py uses. Not secret, and
        # shipping them is what keeps one vocabulary rather than two.
        #
        # A second copy of the same data used to ride along under
        # "skill_terms", in the shape the analyser wanted before
        # cv_skills.js existed. It was kept for account pages cached from
        # before that deploy and then never removed: 37KB of a 99KB
        # response, with nothing in the frontend reading it.
        "skill_spec": skill_spec(),
    }


# A day. The numbers are about open roles over weeks; a day's drift is
# nothing, and computing them is three passes over the table.
DASHBOARD_TTL_S = 24 * 3600


def route_dashboard(user_id: str, refresh: bool = False) -> dict:
    """The overview's numbers (dashboard.py), never computed while the
    reader waits.

    The stored copy in DynamoDB answers whenever there is one. When it
    is under a day old and for the same skills, that is the whole answer.
    When it is older, made for another skill list, or refresh=1 asked for
    new numbers, it still answers at once, marked `updating`, and a
    background thread computes and stores the new copy. With no copy at
    all the answer is {"computing": true}; the page asks again shortly.

    Computing it for forty skills takes longer than a request may hold
    a database statement (expensive.STATEMENT_DEADLINE_S): every attempt
    was cut off, answered 503 and never stored, so every visit started
    over (2026-10-03). The background thread has no such deadline."""
    profile = route_get_profile(user_id)["profile"]
    key = dashboard.scope_key(profile)
    stored = None
    item = _alerts_table.get_item(Key={"user_id": user_id, "alert_id": DASHBOARD_ID}).get("Item") or {}
    if item.get("blob"):
        try:
            stored = json.loads(item["blob"])
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(stored["computed_at"])).total_seconds()
        except (ValueError, KeyError, TypeError):
            stored, age = None, None
    if stored and not refresh and item.get("key") == key and age < DASHBOARD_TTL_S:
        return _for_reader(user_id, stored)
    _dashboard_in_background(user_id, profile, key)
    if stored:
        return _for_reader(user_id, dict(stored, updating=True, for_other_skills=item.get("key") != key))
    return {"computing": True, "key": key}


def _for_reader(user_id: str, out: dict) -> dict:
    """The stored overview as this reader sees it now: without the jobs
    and companies they hid, each match marked new when it was first seen
    after their last look (matches_seen_at), and that look moved up to
    this list. Filtered here in Python, not in the query, so the shared
    computation and the live database never see a per-user predicate."""
    keep = not_hidden(apply.query_all(_alerts_table, user_id, HIDDEN_PREFIX))
    seen = (_alerts_table.get_item(Key={"user_id": user_id, "alert_id": MATCHES_SEEN_ID}).get("Item") or {}).get("seen_at")
    # first_seen and computed_at are both UTC isoformat to the second, so they compare as strings.
    out["matches"] = [dict(m, new=not seen or (m.get("first_seen") or "") > seen)
                      for m in out.get("matches") or [] if keep(m)]
    out["matches_seen_at"] = seen
    if out.get("computed_at") and (not seen or out["computed_at"] > seen):
        _alerts_table.put_item(Item={"user_id": user_id, "alert_id": MATCHES_SEEN_ID, "seen_at": out["computed_at"]})
    return out


# One overview computation per user at a time, per worker. The thread
# opens its own connection (db.py keeps one per thread), and since no
# request started on it, the statement deadline never applies.
_dashboard_running: set = set()
_dashboard_lock = threading.Lock()


DASHBOARD_RUNNING_ID = "#dashboard-running"
DASHBOARD_RUN_MAX_S = 600


def _claim_dashboard_run(user_id: str) -> bool:
    """A marker in DynamoDB, so the page's polls, which land on either
    gunicorn worker, start one computation between them, not one each.
    A marker older than DASHBOARD_RUN_MAX_S is a run that died."""
    now = time.time()
    try:
        _alerts_table.put_item(
            Item={"user_id": user_id, "alert_id": DASHBOARD_RUNNING_ID, "started": int(now)},
            ConditionExpression="attribute_not_exists(alert_id) OR started < :stale",
            ExpressionAttributeValues={":stale": int(now - DASHBOARD_RUN_MAX_S)},
        )
        return True
    except _alerts_table.meta.client.exceptions.ConditionalCheckFailedException:
        return False


def _dashboard_in_background(user_id: str, profile: dict, key: str) -> None:
    with _dashboard_lock:
        if user_id in _dashboard_running:
            return
        _dashboard_running.add(user_id)
    if not _claim_dashboard_run(user_id):
        with _dashboard_lock:
            _dashboard_running.discard(user_id)
        return

    def run():
        started = time.monotonic()
        try:
            conn = get_connection()
            computed = dashboard.compute(conn, profile, lambda p: _route_jobs(conn, p))
            _alerts_table.put_item(Item={"user_id": user_id, "alert_id": DASHBOARD_ID, "key": key,
                                         "computed_at": computed["computed_at"],
                                         "blob": json.dumps(computed, default=str)})
            print(f"dashboard computed and stored in {time.monotonic() - started:.1f}s")
        except Exception:  # noqa: BLE001 - the next visit tries again
            traceback.print_exc()
        finally:
            try:
                _alerts_table.delete_item(Key={"user_id": user_id, "alert_id": DASHBOARD_RUNNING_ID})
            except Exception:  # noqa: BLE001 - it ages out after DASHBOARD_RUN_MAX_S
                pass
            with _dashboard_lock:
                _dashboard_running.discard(user_id)

    threading.Thread(target=run, name="dashboard", daemon=True).start()


def _skills_from_resume(user_id: str, text: str) -> list[str]:
    """The resume's skills, added to the search preferences that automatic
    applying matches against. Added, not replaced: skills the user picked
    themselves stay."""
    current = route_get_profile(user_id)["profile"]
    have = set(current.get("skills") or [])
    new = [s for s in extract_skill_labels(text) if s not in have]
    if not new:
        return []
    saved = route_put_profile(user_id, {**current, "skills": [*(current.get("skills") or []), *new]})["profile"]["skills"]
    return [s for s in saved if s not in have]


def route_put_profile(user_id: str, body: dict) -> dict:
    """Replace the caller's profile, validated down to known values.

    A whole-object PUT rather than a PATCH: a profile is small, the page
    always holds all of it, and merging partial updates would make
    "clear my skills" indistinguishable from "leave them alone".
    """
    cleaned = clean_profile(body)
    _alerts_table.put_item(Item={
        "user_id": user_id,
        "alert_id": PROFILE_ID,
        **cleaned,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    return {"profile": cleaned}


def email_is_verified(claims: dict) -> bool:
    """Whether alert mail may go to the token's email address.

    A user can change the email on their own account, and until they
    confirm it Cognito carries the new address with email_verified false.
    Taking that address for alerts would let anyone point digests at a
    stranger's inbox (security review, 2026-10-03). So: verified true is
    yes, verified false is no, and a missing claim is yes only for a
    federated sign-in, whose address the identity provider supplies on
    every sign-in (Google, mapped in infra/cognito.tf). The authorizer on
    Lambda hands claims over as strings, the box's own check as JSON
    values, so both spellings are read."""
    v = claims.get("email_verified")
    if v is not None:
        return v is True or str(v).lower() == "true"
    ids = claims.get("identities")
    if isinstance(ids, str):
        try:
            ids = json.loads(ids)
        except ValueError:
            ids = None
    return bool(isinstance(ids, list) and ids and isinstance(ids[0], dict) and ids[0].get("providerName"))


MAX_ALERTS = 5


def route_create_alert(claims: dict, body: dict) -> dict:
    filter_params = body.get("filter")
    if not isinstance(filter_params, dict):
        raise ValueError("filter must be an object of the same query params /api/jobs accepts")
    unknown = set(filter_params) - _ALLOWED_FILTER_KEYS
    if unknown:
        raise ValueError(f"unknown filter key(s): {', '.join(sorted(unknown))}")
    email = claims.get("email")
    if not email and claims.get("token_use") == "ooj":
        raise ValueError("This token was made before tokens could create alerts. Make a new one at "
                         "https://oceanofjobs.com/account#settings.")
    if not email:
        raise ValueError("Your account has no email address, so there's nowhere to send alerts.")
    if not email_is_verified(claims):
        raise ValueError("Confirm your email address before you create an alert.")
    # Each alert is a query on every evaluation pass, for everyone.
    # shortcut: two creates at once can both pass this count; fine at this size.
    if len(route_list_alerts(claims["sub"])["alerts"]) >= MAX_ALERTS:
        raise ValueError(f"You can have up to {MAX_ALERTS} alerts. Delete one to add another.")

    now = datetime.now(timezone.utc).isoformat()
    item = {
        "user_id": claims["sub"],
        "alert_id": str(uuid.uuid4()),
        "email": email,
        "filter": filter_params,
        "created_at": now,
        "active": True,
        # Not None: alerts.py (the evaluator) only ever looks forward of
        # this watermark, so seeding it at creation time rather than
        # leaving it empty means a brand-new alert's first check only
        # catches genuinely new postings from here on -- not every
        # already-open job that happened to match on day one.
        "last_notified_at": now,
    }
    _alerts_table.put_item(Item=item)
    events.record("alert_created", from_page=False)
    return item


def _alert_update_args(user_id: str, alert_id: str, body: dict) -> dict:
    """The update_item() call for a PATCH, built and validated without
    touching DynamoDB, so the expression itself is testable.
    """
    sets = {}
    if "active" in body:
        sets[":a"] = ("active = :a", bool(body["active"]))
    if "filter" in body:
        filter_params = body["filter"]
        if not isinstance(filter_params, dict):
            raise ValueError("filter must be an object of the same query params /api/jobs accepts")
        unknown = set(filter_params) - _ALLOWED_FILTER_KEYS
        if unknown:
            raise ValueError(f"unknown filter key(s): {', '.join(sorted(unknown))}")
        sets[":f"] = ("#f = :f", filter_params)
        edited = datetime.now(timezone.utc).isoformat()
        sets[":n"] = ("last_notified_at = :n", edited)
        # alerts.py looks back two days behind the watermark; never past
        # the edit, or the new filter would mail jobs from before it.
        sets[":c"] = ("covered_from = :c", edited)
    if not sets:
        raise ValueError("body must include 'active' and/or 'filter'")

    args = {
        "Key": {"user_id": user_id, "alert_id": alert_id},
        "UpdateExpression": "SET " + ", ".join(expr for expr, _ in sets.values()),
        "ConditionExpression": "attribute_exists(alert_id)",
        "ExpressionAttributeValues": {k: v for k, (_, v) in sets.items()},
        "ReturnValues": "ALL_NEW",
    }
    # `filter` is a DynamoDB reserved word, so it can only appear in an
    # UpdateExpression behind a name placeholder. Passing the names map
    # when it is empty is itself an error, hence the conditional.
    if ":f" in sets:
        args["ExpressionAttributeNames"] = {"#f": "filter"}
    return args


def route_update_alert(user_id: str, alert_id: str, body: dict) -> dict | None:
    """Pause/resume, edit the filter, or both in one call.

    This used to be pause/resume only, on the grounds that a filter edit
    could race the evaluator mid-scan. It can, and the cost of losing
    that race is that one 5-minute cycle evaluates the old filter. That
    is a smaller problem than the one it created: the only way to change
    an alert was to delete it and build it again from scratch, which
    loses the alert_id, the created_at, and any chance of the owner
    recognising it in the list.

    A filter edit moves last_notified_at to now, for the same reason
    creation seeds it: widening an alert should start watching from here,
    not mail out every already-open job the new filter happens to match.
    """
    args = _alert_update_args(user_id, alert_id, body)
    try:
        resp = _alerts_table.update_item(**args)
    except _alerts_table.meta.client.exceptions.ConditionalCheckFailedException:
        return None
    return resp["Attributes"]


# /me/saved: the reader's stars, one row per job (see saved.py for the
# shape and why it lives in this table). The rows hold ids and nothing
# else, so the board reads the jobs themselves back through
# /api/jobs?ids=..., and a starred job that has since closed comes back
# with closed_at set rather than vanishing, which is the whole reason
# someone stars one.


def route_list_saved(user_id: str) -> dict:
    """Every job this user has starred, newest first.

    Same whole-partition Query the alert list runs, filtered the same
    way. Sorted here rather than by DynamoDB because the sort key is the
    job id, so the table's own order is by id, which means nothing to a
    reader. A missing saved_at sorts last instead of blowing up the
    comparison.
    """
    rows = [i for i in apply.query_all(_alerts_table, user_id) if is_saved_id(i.get("alert_id"))]
    rows.sort(key=lambda i: i.get("saved_at") or "", reverse=True)
    return {"saved": [{"job_id": job_id_of(i), "saved_at": i.get("saved_at")} for i in rows]}


def route_save_job(user_id: str, job_id: str) -> None:
    """Star a job. Idempotent because the sort key is derived from the
    job id: a second save overwrites the one row rather than adding a
    duplicate, and no read is needed to find out which it is.

    saved_at moves to the later save. That is right for the list's own
    order: someone who unstarred a job and starred it again in the same
    session means it now, not whenever they first noticed it.
    """
    _alerts_table.put_item(Item={
        "user_id": user_id,
        "alert_id": saved_id(job_id),
        # Stored as its own attribute as well as inside the sort key, so
        # anything reading these rows (an export, a delete-my-account)
        # does not have to know how the key is assembled.
        "job_id": job_id,
        "saved_at": datetime.now(timezone.utc).isoformat(),
    })


def route_unsave_job(user_id: str, job_id: str) -> None:
    # No existence check, same convention as route_delete_alert below:
    # unstarring something that is not starred is the state the caller
    # asked for, not an error. The id is still validated first, so a
    # junk path gets a 400 rather than a silent 204 that looks like it
    # did something.
    _alerts_table.delete_item(Key={"user_id": user_id, "alert_id": saved_id(job_id)})


def route_hide(user_id: str, kind: str, value: str, hide: bool) -> None:
    """Hide a job or a whole company from this user's best matches and
    alert digests, or show it again. Same conventions as a saved job:
    one row per hidden thing, the key derived from it so hiding twice is
    one row, and no existence check on the way back."""
    value = value.lower()
    if not (kind == "job" and is_job_id(value) or kind == "company" and company_page.is_domain(value)):
        raise ValueError("hide /job/<job id> or /company/<domain>")
    key = {"user_id": user_id, "alert_id": f"{HIDDEN_PREFIX}{kind}#{value}"}
    if hide:
        _alerts_table.put_item(Item={**key, "kind": kind, "value": value,
                                     "hidden_at": datetime.now(timezone.utc).isoformat()})
    else:
        _alerts_table.delete_item(Key=key)


def route_delete_alert(user_id: str, alert_id: str) -> None:
    # No existence check: DELETE is idempotent by convention here, same
    # as a second delete of an already-deleted resource being a no-op
    # rather than an error.
    _alerts_table.delete_item(Key={"user_id": user_id, "alert_id": alert_id})
