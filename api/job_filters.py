"""The /api/jobs filter-to-SQL translation, factored out of handler.py so
the alert evaluator (alerts.py, running in the scrape-fast Lambda) can
match a saved alert's filter against newly-seen jobs using the *exact*
same semantics a user sees on the live board -- not a second,
independently-maintained approximation that quietly drifts from it.

Copied into both Lambda deployment packages at build time (see
deploy-api.yml and deploy-scrape-lambda.yml); import it as a flat
top-level module (`from job_filters import ...`), not `api.job_filters`,
so the same import line works in both.
"""

import contextvars
import re
from datetime import datetime, timedelta, timezone

# IL_KEYWORDS moved to countries.py, where the resolver that has to
# agree with it lives. Re-exported so every caller is unchanged.
from countries import ALPHA2, IL_FALSE_FRIENDS, IL_KEYWORDS  # noqa: F401
from skills import SKILL_LABELS

# Coarse, cross-company category -- complements the raw `department`
# column (kept as-is; still shown in the job detail view) rather than
# replacing it. Reported live: one company's "R&D" is another's
# "Engineering," Comeet/Workday/SmartRecruiters postings carry a
# structured department while JazzHR/Teamtailor carry none at all, so
# the "Category" filter (department's actual label in the UI -- see
# handler.py's top_departments comment) was really just "the top 20 raw
# strings by count," not a real taxonomy -- asked for by name: Security,
# Infrastructure, Operations, Software, none of which reliably existed
# as a single clean department string across companies.
#
# Matched against department+title together (either alone is sometimes
# missing or too specific/generic on its own), first match wins, so
# order runs specific -> general: "Security Engineer" needs to land in
# Security, not fall through to Software Engineering's generic
# "engineer" catch-all further down. Computed at query time via a
# registered SQLite function (see register_functions below), not stored
# on the row -- works instantly against every already-scraped job, no
# migration or backfill, and the taxonomy can still be tuned later
# without a re-scrape.
CATEGORIES = [
    "Security",
    "Data & AI",
    "Infrastructure",
    "QA",
    "Software Engineering",
    "Product & Design",
    "Sales & Marketing",
    "Customer Success",
    "Operations & Business",
]

_CATEGORY_RULES: list[tuple[str, "re.Pattern[str]"]] = [
    (label, re.compile(r"\b(?:" + "|".join(re.escape(n) for n in needles) + r")\b", re.IGNORECASE))
    for label, needles in [
        ("Security", [
            "security", "cyber", "soc analyst", "threat intel", "threat research",
            "incident response", "penetration test", "pentest", "red team", "blue team",
            "\\bgrc\\b", "appsec", "application security", "infosec", "malware",
        ]),
        ("Data & AI", [
            "data scientist", "data science", "data engineer", "machine learning",
            "ml engineer", "ml researcher", "artificial intelligence", "ai researcher",
            "ai engineer", "\\bai\\b", "nlp", "computer vision", "data analyst",
            "business intelligence", "\\bbi\\b analyst",
        ]),
        ("Infrastructure", [
            "devops", "\\bsre\\b", "site reliability", "platform engineer",
            "infrastructure", "cloud engineer", "network engineer", "systems engineer",
            "system administrator", "sysadmin", "\\bnoc\\b", "help desk", "helpdesk",
            "it support", "it administrator",
        ]),
        ("QA", [
            "quality assurance", "\\bqa\\b", "test engineer", "test automation", "\\bsdet\\b",
        ]),
        ("Software Engineering", [
            "software engineer", "software development", "developer", "backend",
            "back-end", "back end", "frontend", "front-end", "front end", "full stack",
            "fullstack", "full-stack", "mobile engineer", "ios engineer",
            "android engineer", "embedded", "firmware", "web developer", "engineer",
            "engineering",
        ]),
        ("Product & Design", [
            "product manager", "product owner", "\\bux\\b", "\\bui\\b",
            "user experience", "user research", "product design", "graphic design",
        ]),
        ("Sales & Marketing", [
            "sales", "account executive", "business development", "marketing",
            "growth", "demand generation", "\\bseo\\b", "content writer", "partnerships",
        ]),
        ("Customer Success", [
            "customer success", "customer support", "technical support",
            "solutions engineer", "solution engineer", "support engineer",
            "customer experience",
        ]),
        ("Operations & Business", [
            "operations", "finance", "accounting", "human resources", "\\bhr\\b",
            "people team", "people partner", "legal", "office manager",
            "administrative", "procurement", "supply chain", "recruiter", "recruiting",
            "talent acquisition",
        ]),
    ]
]


def classify_category(department: str | None, title: str | None) -> str | None:
    """None when nothing matches -- real, not every posting fits one of
    these buckets cleanly (an executive assistant role, say), and
    forcing a guess would be worse than admitting it doesn't know.
    """
    text = f"{department or ''} {title or ''}"
    if not text.strip():
        return None
    for label, pattern in _CATEGORY_RULES:
        if pattern.search(text):
            return label
    return None


def register_functions(conn) -> None:
    """Register classify_category as SQLite's `category_of(department,
    title)`, usable directly in SQL (WHERE/GROUP BY/SELECT), so filtering
    and grouping by category still runs as one indexed-ish SQL query
    instead of a fetch-everything-then-filter-in-Python pass. Call once
    per connection -- handler.py's db.py and alerts.py's own sqlite3.connect
    each open their own connection, so each needs its own call.
    """
    conn.create_function("category_of", 2, classify_category)
    conn.create_function("skill_hits", 2, skill_hits, deterministic=True)


# The CV match, as a function rather than one LIKE per skill. A row's
# skills column is at most fifteen comma-joined labels; this splits it
# once and checks each label against the wanted set, where the SQL form
# ran forty LIKEs per row, twice (once to filter, once to rank). Measured
# on the box for 36 skills (2026-10-03): the best-matches page went from
# 20.1s to 2.9s everywhere and from 15.3s to 1.3s in Israel, with the
# same fifty rows in the same order. Case-insensitive, as LIKE was.
SKILL_SEP = "\x1f"
_skill_sets: dict[str, frozenset] = {}


def skill_hits(column, wanted_key) -> int:
    if not column or not wanted_key:
        return 0
    wanted = _skill_sets.get(wanted_key)
    if wanted is None:
        if len(_skill_sets) > 256:
            _skill_sets.clear()
        wanted = _skill_sets[wanted_key] = frozenset(s.lower() for s in wanted_key.split(SKILL_SEP))
    return sum(1 for s in column.lower().split(",") if s in wanted)


def skill_key(wanted: list[str]) -> str:
    """The one SQL argument skill_hits takes for a list of skills."""
    return SKILL_SEP.join(wanted)


# A posting older than this is treated as an archived ghost listing, not
# a real open req. ATSes don't reliably mark outdated postings closed.
# Hidden from the board and stats by default (see include_outdated/
# include_closed params). NULL posted_at is kept, not hidden: unknown
# isn't evidence the posting has aged out.
BOARD_MAX_AGE_DAYS = 365
FRESH_CLAUSE = f"(posted_at IS NULL OR julianday('now') - julianday(posted_at) <= {BOARD_MAX_AGE_DAYS})"


def fresh_clause(caps: "SnapshotCaps") -> tuple[str, list]:
    """FRESH_CLAUSE, or its indexable twin when the snapshot allows it.

    julianday() on every row is a full scan, and it was half of every
    /api/jobs call: 0.54s to count 736k open rows on the box. Once
    posted_at is stored in one canonical UTC form (posted_at_utc in
    meta, set by the loader's --box pass) a plain string comparison
    against a cutoff computed here is the same test, and it runs off the
    posted_at index. The julianday form stays for snapshots that still
    carry mixed offsets, where string order would lie.
    """
    if caps.posted_at_utc:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=BOARD_MAX_AGE_DAYS)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        # The unary + keeps the IS NULL half out of index planning. Left
        # bare, SQLite answers the OR with two index probes and a
        # 723k-rowid union to deduplicate them, 2.3s measured, where
        # walking one partial index with the OR as a row filter is
        # 0.2s and the ordered page off that index is under 5ms.
        return "(+posted_at IS NULL OR posted_at >= ?)", [cutoff]
    return FRESH_CLAUSE, []


# Staffing and IT-services firms. Most of their listings are placements at
# a client the listing doesn't name, so exclude_staffing=1 leaves them out
# and every job says staffing: true/false (#142). Hand-kept: the six Israeli
# firms in companies.yml, plus companies whose own name says staffing or
# recruitment and that had 20 or more open listings on 2026-12-31.
STAFFING_DOMAINS = frozenset({
    "experis.co.il", "matrix.co.il", "yaelgroup.com", "ness-tech.co.il", "comm-it.com", "nogamy.com",
    "collabera2.com", "healthcarerecruiter.org", "ismira.com", "randstad.com", "cesna-group-2.com",
    "roberthalf.com", "hudsonmanpower.com", "experts-plus.com", "aditistaffing.com",
    "davidkennedyrecruitment.com", "advantagemedicalstaffing.com", "manilarecruitment.com",
    "allegisglobalsolutions.com", "reed.com", "teambuilderrecruiting.com", "bullfinch.com", "iwsllc.net",
    "hamilton-recruitment.com", "computerswedenrecruitment.com", "smsstaffing.com", "nextgeneration.com",
    "fullcircle.com",
})
# Inlined, not bound: constant, and it keeps the WHERE comparable in facet_index_hint.
_STAFFING_SQL = ",".join(f"'{d}'" for d in sorted(STAFFING_DOMAINS))


def bool_param(params: dict, name: str) -> bool:
    return params.get(name, "").lower() in ("1", "true", "yes")


def _add_in_filter(where: list, args: list, params: dict, param_name: str, column: str,
                   or_null: bool = False) -> None:
    """?param=a,b,c -> `column IN (?,?,?)`. Shared by every multi-select
    filter (ats, company, department, seniority, etc.). or_null lets a row
    with no value through as well.
    """
    raw = params.get(param_name)
    if not raw:
        return
    values = [v.strip() for v in raw.split(",") if v.strip()]
    if not values:
        return
    in_sql = f"{column} IN (%s)" % ",".join("?" * len(values))
    where.append(f"({in_sql} OR {column} IS NULL)" if or_null else in_sql)
    args.extend(values)


def salary_source_select(conn) -> str:
    """salary_source if the snapshot has it, otherwise the same answer
    derived from the flag that has always been there.

    Same deployment-clock problem as _has_company_name: code ships in
    seconds, the snapshot gains a column only when the merge next runs.
    Unlike company_name this degrades to a real value rather than NULL,
    because the old boolean already carries the distinction the new
    column refines. Every estimate before the learned model came from
    probe.py's table, so "salary_is_estimate = 1" means "table" for every
    row written before this column existed. API consumers therefore see
    the new field working from the moment it deploys, and it simply gets
    more precise once the column lands.
    """
    has_column = False
    try:
        has_column = any(r[1] == "salary_source" for r in conn.execute("PRAGMA table_info(jobs)"))
    except Exception:
        pass
    if has_column:
        return "salary_source"
    return ("CASE WHEN salary_text IS NULL OR salary_text = '' THEN NULL "
            "WHEN salary_is_estimate = 1 THEN 'table' ELSE 'disclosed' END AS salary_source")


def has_role_class(conn) -> bool:
    """Whether this database carries the role verdict column. The
    handler drops a roles= parameter when it does not, so a snapshot
    from before the column answers with every role rather than an
    error."""
    try:
        return any(r[1] == "role_class" for r in conn.execute("PRAGMA table_info(jobs)"))
    except Exception:
        return False


class SnapshotCaps:
    """What the snapshot in hand can do, read from the file itself.

    Returned by has_fts_index() in place of the bool it used to be, and
    truthy exactly when the full-text index is usable, so every
    `if has_fts:` and every build_jobs_where(params, has_fts_index(conn))
    call site reads as before. The extra fields let the query layer use
    what the box's loader adds (a category column, canonical posted_at)
    without a second signature to keep in step across the API, the
    alert evaluator and bootstrap.py.

    fts is usable only when the loader has marked the index complete
    (meta fts_complete = 1). Existence is not enough: after the outage
    fix the table came back empty and refilled with only the rows that
    changed since, and search answered from 1.9% of the corpus while
    claiming to search all of it. Not marked means not used.
    """

    __slots__ = ("fts", "fts_full", "category_col", "posted_at_utc", "board_indexes", "salary_ils", "place_index",
                 "open_index_all", "verified_index", "facets_index", "first_posted_at")

    def __init__(self, fts: bool = False, fts_full: bool = False,
                 category_col: str | None = None, posted_at_utc: bool = False,
                 board_indexes: bool = False, salary_ils: bool = False,
                 place_index: bool = False, open_index_all: bool = False, verified_index: bool = False,
                 facets_index: bool = False, first_posted_at: bool = False):
        # jobs.first_posted_at exists (a loader-added column), so the age
        # filters can count from a Workday listing's date before re-dating.
        self.first_posted_at = first_posted_at
        # idx_jobs_open_facets exists (see facet_index_hint). By name, for
        # the same reason as verified_index.
        self.facets_index = facets_index
        # idx_jobs_open_verified_posted exists, so a verified-only count can
        # name it. Checked by name, not by board_indexes: the loader builds
        # it on its next apply, which can come after the API ships.
        self.verified_index = verified_index
        # The board indexes cover open rows of any confidence (meta
        # board_indexes = 3), so confidence=all can name one too.
        self.open_index_all = open_index_all
        self.salary_ils = salary_ils
        self.fts = fts
        self.fts_full = fts_full
        self.category_col = category_col
        self.posted_at_utc = posted_at_utc
        self.board_indexes = board_indexes
        # The board indexes carry city as well as country (meta
        # board_indexes = 2), so a place filter never reads a row and
        # aggregates.place_rows has nothing to add.
        self.place_index = place_index

    def __bool__(self) -> bool:
        return self.fts

    @classmethod
    def coerce(cls, value) -> "SnapshotCaps":
        return value if isinstance(value, cls) else cls(fts=bool(value))


# Capabilities by connection, kept for a minute. Three schema reads per
# call is nothing on its own, but compute_scoped_stats asks per clause
# and the alert evaluator per alert, and the snapshot behind an open
# connection changes at most once a minute anyway (db.py's own recheck
# cadence on Lambda; the applier's timer on the box).
_CAPS_TTL_S = 60.0
_caps_cache: dict[int, tuple[float, SnapshotCaps]] = {}


def has_fts_index(conn) -> SnapshotCaps:
    """The snapshot's capabilities; truthy when jobs_fts is complete.

    Checked rather than assumed because the same function serves the
    merged snapshot and the per-shard partitions, and those gain the
    index at different times. See SnapshotCaps for why a table that
    merely exists does not count.
    """
    import time

    now = time.monotonic()
    hit = _caps_cache.get(id(conn))
    if hit and hit[0] > now:
        return hit[1]
    caps = _read_caps(conn)
    if len(_caps_cache) > 64:
        _caps_cache.clear()
    _caps_cache[id(conn)] = (now + _CAPS_TTL_S, caps)
    return caps


# The search index in its own file (box/split_fts.py, box/STAGE2-FTS.md).
#
# The invariant: jobs-fts.db is derived from jobs.db. Its rowids are
# jobs.rowid values, which belong to one generation of the main file, and
# that generation is named by meta.fts_rowid_epoch, stamped in both files
# when the index is built. So:
#   - epochs equal: search uses the index;
#   - epochs differ, or the file is missing: search falls back to the LIKE
#     path. Degraded search, never wrong search;
#   - anything that may change main's rowids (VACUUM, a restore from a
#     different generation) must bump main's epoch, which turns the index
#     off, then rebuild jobs-fts.db against the new rowids, stamp the new
#     epoch in it, and only then swap it in. Bumping alone invalidates the
#     old index; it does not repair it.
FTS_FILE = "jobs-fts.db"


def fts_file_for(main_path) -> "Path":
    from pathlib import Path
    return Path(main_path).with_name(FTS_FILE)


def attach_fts(conn, main_path, readonly: bool = True) -> bool:
    """Attach jobs-fts.db, beside the main file, as schema `fts`.

    Only when the file exists and main has no jobs_fts of its own: name
    resolution checks main before attached schemas, so a table in main
    would win and the attached one would never be read. Every query keeps
    saying `jobs_fts` unqualified and finds it here. A read-only attach
    needs the connection opened with uri=True."""
    path = fts_file_for(main_path)
    if not path.exists():
        return False
    if conn.execute("SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = 'jobs_fts'").fetchone():
        return False
    target = f"file:{path.as_posix()}?mode=ro" if readonly else str(path)
    conn.execute("ATTACH DATABASE ? AS fts", (target,))
    return True


def fts_schema(conn) -> str:
    """Which schema holds jobs_fts: "main", or "fts" when split out."""
    if conn.execute("SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = 'jobs_fts'").fetchone():
        return "main"
    attached = conn.execute("SELECT 1 FROM pragma_database_list WHERE name = 'fts'").fetchone()
    return "fts" if attached else "main"


def _read_caps(conn) -> SnapshotCaps:
    # One statement, not four: test_scoped_stats budgets the schema
    # probes per request, and this is the probe the FTS check always
    # was, just answering more questions. The index's own CREATE text
    # says which columns it carries.
    try:
        (fts_sql, category, fts_complete, posted_at_utc, board_indexes, salary_ils, split, verified_index,
         facets_index, first_posted_at) = conn.execute(
            "SELECT (SELECT sql FROM main.sqlite_master WHERE type = 'table' AND name = 'jobs_fts'),"
            " (SELECT COUNT(*) FROM pragma_table_info('jobs') WHERE name = 'category'),"
            " (SELECT value FROM main.meta WHERE key = 'fts_complete'),"
            " (SELECT value FROM main.meta WHERE key = 'posted_at_utc'),"
            " (SELECT value FROM main.meta WHERE key = 'board_indexes'),"
            " (SELECT COUNT(*) FROM pragma_table_info('jobs') WHERE name = 'salary_min_ils'),"
            " (SELECT COUNT(*) FROM pragma_database_list WHERE name = 'fts'),"
            " (SELECT COUNT(*) FROM main.sqlite_master WHERE type = 'index' AND name = 'idx_jobs_open_verified_posted'),"
            " (SELECT COUNT(*) FROM main.sqlite_master WHERE type = 'index' AND name = 'idx_jobs_open_facets'),"
            " (SELECT COUNT(*) FROM pragma_table_info('jobs') WHERE name = 'first_posted_at')"
        ).fetchone()
    except Exception:
        return SnapshotCaps()
    if not fts_sql and split:
        # The split layout. The index counts only when it is complete and
        # built for this generation of main (see the invariant above).
        try:
            fts_sql, fts_complete, fts_epoch, main_epoch = conn.execute(
                "SELECT (SELECT sql FROM fts.sqlite_master WHERE type = 'table' AND name = 'jobs_fts'),"
                " (SELECT value FROM fts.meta WHERE key = 'fts_complete'),"
                " (SELECT value FROM fts.meta WHERE key = 'fts_rowid_epoch'),"
                " (SELECT value FROM main.meta WHERE key = 'fts_rowid_epoch')"
            ).fetchone()
        except Exception:
            fts_sql = None
        else:
            if not fts_epoch or fts_epoch != main_epoch:
                fts_complete = None
    complete = bool(fts_sql) and fts_complete == "1"
    return SnapshotCaps(
        fts=complete,
        fts_full=complete and "title" in (fts_sql or ""),
        category_col="category" if category else None,
        posted_at_utc=posted_at_utc == "1",
        board_indexes=board_indexes in ("1", "2", "3"),
        salary_ils=bool(salary_ils),
        place_index=board_indexes in ("2", "3"),
        verified_index=bool(verified_index),
        open_index_all=board_indexes == "3",
        facets_index=bool(facets_index),
        first_posted_at=bool(first_posted_at),
    )


# Filters that have an index of their own, and so should pick it rather
# than be handed the one below.
#
# Not search. Its MATCH is a set of rowids, and every entry of the index
# below carries its rowid, so the walk tests it without reading the
# table. Left to the planner, a search read the jobs row of every match:
# "python" is 80k rows scattered over a 4.4 GB table on a 3.8 GB box,
# and its count and page each ran past the 25s guard (2026-12-27). With
# the index both answer in about a second.
#
# salary_known too: it keeps only the few thousand rows idx_jobs_salary_ils
# holds, and the planner takes that index when nothing is named. Walking
# the posted index instead read the row of every open listing to test the
# salary, and country=US&salary_known=1 ran past the 25s guard (0.1s now).
_SELECTIVE_PARAMS = ("roles", "department", "company", "seniority", "workplace",
                     "ats", "ids", "keywords", "skills", "name", "salary_known")


def count_index_hint(params: dict, caps: "SnapshotCaps") -> str:
    """`INDEXED BY ...` for the "Showing 1-50 of N" count, or "".

    The count is the one query on the board with no ORDER BY, and
    without one SQLite has nothing pushing it towards an index: it
    compares a full scan of the table against a full scan of a covering
    index and, with no STAT4 in Ubuntu's build, treats them as roughly
    equal and takes the table. Measured on the box, 862,354 open
    listings: 11.6s scanning a 1GB table against 0.252s scanning the
    38MB index that answers the same question, and 26.4s if the
    freshness test is left to resolve as a two-range OR instead.

    So the index is named. Only for a request that carries no filter
    with a better index of its own, because naming one forbids the
    others: department=Security answers from idx_jobs_open_category in
    7ms and must not be dragged onto this one.

    Empty string wherever the snapshot has no board indexes, which is
    every Lambda snapshot, since INDEXED BY an index that is not there
    is an error rather than a hint.

    And empty wherever the WHERE does not satisfy the index's own
    partial predicate. idx_jobs_open_posted is built WHERE closed_at IS
    NULL AND confidence = 'verified', so a request that does not promise
    both cannot use it, and INDEXED BY an index SQLite cannot use is not
    ignored: it is the error "no query solution", a 500 in 2ms.

    That was live. The board sends confidence=all on every single
    request, so the only thing standing between it and a broken count
    was roles=tech being in the selective list above and skipping the
    hint. One click on All roles and every count on the board 500'd,
    which is why "Showing 1-50 of N" lost its N and the detail pane's
    headline sat on a skeleton that never resolved. Reported live with a
    screenshot.
    """
    if not caps.board_indexes:
        return ""
    # roles=all adds no clause (see build_jobs_where), so it is not a
    # filter with an index of its own; roles=tech is.
    if any(params.get(p) for p in _SELECTIVE_PARAMS if not (p == "roles" and (params.get("roles") or "").lower() == "all")):
        return ""
    # The partial index's own two conditions, asked of the request.
    if (params.get("confidence") or "verified") != "verified" and not caps.open_index_all:
        return ""
    if bool_param(params, "include_closed"):
        return ""
    # The same test build_jobs_where uses to add confidence = 'verified'.
    if params.get("confidence", "verified") == "verified" and caps.verified_index:
        return " INDEXED BY idx_jobs_open_verified_posted"
    return " INDEXED BY idx_jobs_open_posted"


# The filters idx_jobs_open_facets carries every column of. Not
# salary_known: it narrows to the few thousand rows idx_jobs_salary_ils
# holds, a smaller walk than this index. A search counts too: its MATCH
# is tested on the rowid every index entry carries (see _SELECTIVE_PARAMS).
_FACET_INDEX_PARAMS = ("confidence", "roles", "department", "company", "exclude_staffing", "country", "city",
                       "seniority", "workplace", "max_age_days", "min_age_days", "salary_min", "salary_max", "include_outdated",
                       "search", "search_mode", "search_exact", "q")


def facet_index_hint(params: dict, caps: "SnapshotCaps") -> str:
    """`INDEXED BY idx_jobs_open_facets` for a facet count, or "".

    Named rather than left to the planner. Given confidence = 'verified',
    role_class = 'tech' or a seniority, it picks the index that tests that
    one column and then reads the row of every match, random reads across
    a table bigger than the box's RAM. A walk of this index reads nothing
    else.

    Only when every clause the request adds is on a column the index
    carries, decided by comparing the WHERE with and without the other
    params, as has_board_filters does. A skills match or a
    salary_disclosed has a narrower path of its own, and include_closed
    drops the index's own condition, where INDEXED BY is the error "no
    query solution" rather than a slow answer.
    """
    if not caps.facets_index:
        return ""
    covered = {k: params[k] for k in _FACET_INDEX_PARAMS if k in params}
    if build_jobs_where(params, caps) != build_jobs_where(covered, caps):
        return ""
    return " INDEXED BY idx_jobs_open_facets"


def category_sql(conn) -> str:
    """The category expression for a SELECT or GROUP BY on this snapshot.

    The stored column when the loader has filled it (empty string means
    "no bucket fits", which reads back as NULL here), else the Python
    callback, which costs a regex per row and made department=Security
    a 33 second query on 846k rows."""
    if has_fts_index(conn).category_col:
        return "NULLIF(category, '')"
    return "category_of(department, title)"


# A term FTS5's tokenizer would mangle. unicode61 drops "+" and "#", so
# "c++" and "c#" would both become a search for "c". Those go through
# the substring path instead, where they always worked.
def fts_safe(term: str) -> bool:
    return not any(ch in term for ch in "+#")


def fts_escape(term: str) -> str:
    """Wrap a user term as an FTS5 string literal.

    FTS5's query language treats ", *, ^, -, NEAR, OR and friends as
    syntax, so a raw term like C++ or "senior-engineer" is either a
    syntax error or silently a different query. Quoting makes it a
    literal phrase, and doubling embedded quotes escapes them.
    """
    return '"' + term.replace('"', '""') + '"'


# The skills a caller asked to match on, as canonical labels.
#
# Validated against the vocabulary rather than passed through, which is
# what lets the SQL below interpolate them into a LIKE without escaping:
# nothing outside SKILL_LABELS survives this, and no label contains a
# LIKE wildcard. It also means a stale bookmark naming a skill we have
# since dropped narrows the match instead of erroring the board out.
MAX_MATCH_SKILLS = 40


# The name of a temp table holding the rowids of the open jobs that match
# this request's skills, set by compute_facets for the length of one call.
# A context variable, not a request parameter, so no URL can name a table.
# While it is set, the skills clause reads the table instead of running
# one LIKE per skill over every row again: the rail's five or so passes
# for a CV of fifteen skills took 14s, each pass redoing the same tests.
skill_rowset: contextvars.ContextVar = contextvars.ContextVar("skill_rowset", default=None)


# The same idea for the place filters, set by aggregates.place_rows: the
# name of a temp table holding the open jobs in the chosen countries and
# cities, and the (countries, cities) it was built for. Country and city
# are comma lists matched with LIKE, which no index can serve, so every
# count the rail and the overview make was a full scan of the open jobs,
# about a second each, eight of them per filter click. With the table
# set, those clauses become a rowid lookup into a few hundred rows.
# Used only when the request asks for exactly the places the table
# holds and for open jobs only, as the table does, so a facet that drops
# the place filters and a throughput pass that counts closings never
# read it.
place_rowset: contextvars.ContextVar = contextvars.ContextVar("place_rowset", default=None)

# The same idea for a search: the name of a temp table holding the rowids
# the search's MATCH found, and the MATCH expression it was built from
# (aggregates.search_rows). The rail asks for its counts seven times over
# with the search unchanged, and a search with related roles costs a third
# of a second to match each time. Read only for the identical expression.
search_rowset: contextvars.ContextVar = contextvars.ContextVar("search_rowset", default=None)


def wanted_skills(params: dict) -> list[str]:
    known = {s.lower(): s for s in SKILL_LABELS}
    out: list[str] = []
    for part in (params.get("skills") or "").split(","):
        label = known.get(part.strip().lower())
        if label and label not in out:
            out.append(label)
    return out[:MAX_MATCH_SKILLS]


def skills_score_sql(wanted: list[str]) -> tuple[str, list]:
    """How many of `wanted` a row carries, as a SELECT expression.

    SQLite has no set intersection, so this is one LIKE per skill summed
    as booleans. Forty of them is the cap and they run over a column
    that is at most fifteen comma-joined labels, so it stays cheap.

    The count saturates: probe.py stores only the first fifteen skills it
    finds in a job, so a row matching more of yours than that still scores fifteen.
    Fine for ranking, which is all it is for.
    """
    if not wanted:
        return "0", []
    return "skill_hits(skills, ?)", [skill_key(wanted)]


# One search box, one param.
#
# It replaces two that a reader had to choose between without being told
# the difference: q matched a substring of the title, company, location
# or department, and keywords was semicolon-separated, AND-matched, and
# the only one that read the job description. Nobody could be expected to
# know that "kubernetes" in the left box and the right box asked
# different questions.
#
# So: whitespace-separated words, all of which must appear, each matched
# against everything we hold about a job, description included. That is
# what a search box is assumed to do. Quotes keep a phrase whole.
#
# q and keywords are still honoured below, because saved alerts carry
# them and a filter someone saved in March must keep meaning what it
# meant in March.
# Past this many terms a query costs more than it can be worth. The
# extras used to be dropped in silence; callers are told now (route_jobs
# returns them, and the board says so).
from search_terms import MAX_SEARCH_TERMS, search_query, tokenize  # noqa: E402
import search_compile  # noqa: E402


def search_terms(raw: str, limit: int | None = MAX_SEARCH_TERMS) -> list[str]:
    """Whitespace-separated, with "quoted phrases" kept whole. The words
    a search used, for the reply; what they mean is search_query's."""
    out = [t for t, _ in tokenize(raw)]
    return out if limit is None else out[:limit]


# Whole words, not substrings. NOT IN USE -- see the note below.
#
# Reverted 2026-09-22, hours after it shipped, because it made the site
# unusable. Timed live against 805,863 jobs: search=python returned HTTP
# 500 after 29 seconds on both sorts, which is the Lambda's timeout, and
# search=engineer did the same on relevance. Rare terms were fine and
# common ones died, because the cost scales with how many rows the LIKE
# lets through to the GLOB: for a term matching a large share of the
# table that is a string concatenation and a GLOB per row per column,
# twice over, once for the listing and once for the count behind
# "Showing 1-50 of N".
#
# The correctness argument below is still right and the fix belongs in
# FTS5, which tokenises and has an index, and is why the description
# half of this search never had the Trust Officer problem in the first
# place. Extend the existing FTS table (loader/rebuild_fts.py) to carry
# title, company_domain, location and department, then match against it
# here. boundary_glob and word_match_sql are kept for that work and for
# the fallback a snapshot predating those columns will need.
#
# What went wrong is worth naming: this shipped with 25 correctness
# assertions against an eight-row fixture and no measurement of what the
# query costs on the real table.
#
# Reported live: searching "rust" returned Trust Officer, Entrust
# Identity and Begeleider - Buitenrust, because every field was matched
# with LIKE '%rust%'. SQLite's LIKE has no character classes, and
# registering a Python REGEXP callback would run per row over 600k rows.
#
# GLOB does have character classes, and is one operation per field
# rather than the sixteen nested REPLACEs that normalising the haystack
# would need. The value is padded with spaces so a term at either end
# still has a boundary character beside it, and lowercased because GLOB
# is case-sensitive where LIKE is not.
#
# The plain LIKE stays in front of it as a prefilter. Both are full
# scans, but LIKE is the cheaper of the two and SQLite evaluates the
# terms of an AND in order here, so the class match only runs on rows
# that could possibly match.
#
# "+" and "#" are deliberately not boundary characters: C++ and C# are
# searches people actually make, and treating those as separators would
# turn both into a bare "c".
GLOB_META = ("*", "?", "[", "]")


def boundary_glob(term: str) -> str | None:
    """A GLOB pattern matching `term` only as a whole word, or None when
    the term carries GLOB syntax of its own and the caller should fall
    back to the plain substring match."""
    low = term.lower()
    if not low or any(ch in low for ch in GLOB_META):
        return None
    return f"*[^a-z0-9+#]{low}[^a-z0-9+#]*"


def word_match_sql(column: str) -> str:
    """`column` holds the term as a whole word. Two placeholders: the
    LIKE prefilter, then the boundary pattern."""
    return (f"(LOWER(COALESCE({column}, '')) LIKE ?"
            f" AND ' ' || LOWER(COALESCE({column}, '')) || ' ' GLOB ?)")


# Every term must appear ("all", the default) or any one of them may
# ("any"). Never inferred: a search that finds nothing is broadened by
# the reader asking for it, so the results always answer the question
# that was actually put.
def search_mode(params: dict) -> str:
    return "any" if (params.get("search_mode") or "").lower() == "any" else "all"


# What a term matching each field is worth, for sort=relevance. A term in
# the title is the strongest signal a listing can give; one buried in a
# long description is the weakest. Relevance is never the default sort
# (route_jobs keeps newest), so nothing about the board's usual order
# depends on these numbers.
RELEVANCE_WEIGHTS = {"title": 10, "company_domain": 7, "location": 6, "department": 5}
RELEVANCE_DESCRIPTION = 2
# The whole query, in that order, inside the title.
RELEVANCE_PHRASE_BONUS = 40
# Every term in the title, in any order.
RELEVANCE_ALL_IN_TITLE_BONUS = 30


def relevance_score_sql(params: dict, has_fts=False) -> tuple[str, list]:
    """How well each row answers the search, as a SQL expression.

    Compiled by api/search_compile.py from the same SearchQuery that
    build_jobs_where matches with, so a row scores only for what it
    matched on. Field-weighted and countable by hand: no hidden model.
    "0" when there is no search to score against, which route_jobs treats
    as no relevance sort to do.
    """
    return search_compile.rank_sql(search_query(params), SnapshotCaps.coerce(has_fts))


# The countries a caller asked for, as codes this vocabulary knows.
#
# Validated rather than passed through, which is what lets the SQL
# interpolate them into a LIKE without escaping, and what makes a stale
# link naming a code we have since dropped narrow the filter instead of
# erroring the board out. Same rule as wanted_skills below it.
MAX_COUNTRIES_FILTER = 20


def wanted_country_codes(params: dict) -> list[str]:
    out: list[str] = []
    for part in (params.get("country") or "").split(","):
        code = part.strip().upper()
        if code in ALPHA2 and code not in out:
            out.append(code)
    return out[:MAX_COUNTRIES_FILTER]


# The cities a caller asked for, by canonical name.
#
# Not validated the way wanted_country_codes validates codes, because
# there is no set to validate against: countries.py keeps a city it does
# not recognise under its own written name, deliberately, so that a place
# nobody has added to the gazetteer still appears on the board. The
# vocabulary is open, so a name arriving from a link can be one this
# process has never seen and still be right.
#
# Sanitising is what replaces validation, since the SQL below interpolates
# nothing and the names go in as bound parameters, but a LIKE pattern is
# still a pattern. A "%" or a "_" inside a name is a wildcard and would
# match places nobody asked for. A "," would split one name into two
# across the comma-wrapping the match depends on. No real city name holds
# any of the three, so a name that does is dropped rather than escaped:
# the filter narrows, exactly as a stale country code does, instead of
# erroring the board out.
MAX_CITIES_FILTER = 20
CITY_IN_COUNTRY_RE = re.compile(r"^([A-Za-z]{2}):(.+)$")


def wanted_city_pairs(params: dict) -> list[tuple]:
    """(country code or None, city name) for each city asked for.

    A city can be written with its country, "AR:Buenos Aires", and then
    means that city in that country alone. The board writes every city
    this way since October 2026: there is a Buenos Aires in Argentina,
    Bolivia and Brazil, and a bare name matched all three, which is
    what made ticking one tick the others (reported 2026-10-01). A bare
    name still means the city in any country, for links and saved
    alerts from before.
    """
    out: list[tuple] = []
    for part in (params.get("city") or "").split(","):
        name = part.strip()
        code = None
        m = CITY_IN_COUNTRY_RE.match(name)
        if m and m.group(1).upper() in ALPHA2:
            code, name = m.group(1).upper(), m.group(2).strip()
        # The comma test cannot fire while the input is split on commas.
        # It is written anyway so this stays correct if a caller ever
        # hands the names over already split.
        if not name or "," in name or "%" in name or "_" in name:
            continue
        if (code, name) not in out:
            out.append((code, name))
    return out[:MAX_CITIES_FILTER]


def city_clauses(pairs: list) -> tuple:
    """The SQL for a list of (code, name) pairs: one clause each, ORed."""
    clauses, args = [], []
    for code, name in pairs:
        if code:
            clauses.append("((',' || COALESCE(country, '') || ',') LIKE ? AND (',' || COALESCE(city, '') || ',') LIKE ?)")
            args += [f"%,{code},%", f"%,{name},%"]
        else:
            clauses.append("(',' || COALESCE(city, '') || ',') LIKE ?")
            args.append(f"%,{name},%")
    return " OR ".join(clauses), args


# Israeli places that listings name in more than one way: a region
# ("גוש דן", "Center", "שפלה") or a city in Hebrew and in English. A saved
# alert for "גוש דן" used to match only listings whose city was that exact
# text, and none of Ramat Gan's (2026-12-08). Only alerts widen by these
# (include_unknown), so the board's facets keep their own counts.
# Matched by LIKE, which ignores ASCII case.
_IL_REGIONS = {
    ("Gush Dan", "גוש דן"): ("Tel Aviv", "Ramat Gan", "Givatayim", "Bnei Brak", "Holon", "Bat Yam", "Petah Tikva",
                            "Kiryat Ono", "Or Yehuda", "Yehud", "Herzliya", "Ramat Hasharon", "Airport City"),
    ("Sharon", "שרון", "השרון"): ("Herzliya", "Raanana", "Kfar Saba", "Hod Hasharon", "Netanya", "Ramat Hasharon",
                                 "Even Yehuda", "Kibbutz Shefayim"),
    ("Shfela", "שפלה", "השפלה"): ("Rehovot", "Rishon LeZion", "Ness Ziona", "Yavne", "Gedera", "Modiin", "Lod", "Ramla",
                                 "Be'er Ya'akov", "Shoham"),
    ("North", "צפון", "Northern District"): ("Haifa", "Yokneam", "Migdal Haemek", "Caesarea", "Karmiel",
                                            "Kiryat Bialik", "Afula", "Nazareth", "Tel Hai", "Hadera"),
    ("South", "דרום", "Southern District"): ("Beer Sheva", "Ashkelon", "Kiryat Gat", "Dimona", "Eilat", "Sderot",
                                            "Netivot", "Sdom"),
}
# The Center is the three regions around Tel Aviv together.
_IL_REGIONS[("Center", "מרכז", "Central District", "Center District", "Hamerkaz", "המרכז והשפלה")] = tuple(
    c for names, cities in _IL_REGIONS.items() if names[0] in ("Gush Dan", "Sharon", "Shfela") for c in cities)
_IL_CITY_NAMES = (
    ("Tel Aviv", 'ת"א', "תל אביב", "תל אביב-יפו", "יפו", "Tel Aviv-Yafo", "TLV Office"),
    ("Ramat Gan", "רמת גן"), ("Givatayim", "גבעתיים"), ("Bnei Brak", "בני ברק"), ("Holon", "חולון"),
    ("Bat Yam", "בת ים"), ("Petah Tikva", "פתח תקווה", "Petach Tikva"), ("Kiryat Ono", "קרית אונו"),
    ("Or Yehuda", "אור יהודה"), ("Yehud", "יהוד"), ("Herzliya", "הרצליה"), ("Ramat Hasharon", "רמת השרון"),
    ("Airport City", 'נתב"ג'), ("Raanana", "רעננה", "Ra'anana"), ("Kfar Saba", "כפר סבא"),
    ("Hod Hasharon", "הוד השרון"), ("Netanya", "נתניה"), ("Rehovot", "רחובות"),
    ("Rishon LeZion", "ראשון לציון"), ("Ness Ziona", "נס ציונה"), ("Yavne", "יבנה"), ("Modiin", "מודיעין", "Modi'in"),
    ("Lod", "לוד"), ("Ramla", "רמלה"), ("Be'er Ya'akov", "באר יעקב", "Beer Yaakov"), ("Shoham", "שוהם"),
    ("Haifa", "חיפה"), ("Yokneam", "יקנעם"), ("Afula", "עפולה"), ("Hadera", "חדרה"), ("Beer Sheva", "באר שבע"),
    ("Ashkelon", "אשקלון"), ("Kiryat Gat", "קרית גת"), ("Dimona", "דימונה"), ("Eilat", "אילת"), ("Sderot", "שדרות"),
    ("Netivot", "נתיבות"), ("Jerusalem", "ירושלים"), ("Ashdod", "אשדוד"), ("Beit Shemesh", "בית שמש"),
)


def _il_place_index() -> dict[str, set[str]]:
    """Each known name, folded, to every name an alert for it should
    also match: a city's other spellings and the regions around it; a
    region's other names, its cities and theirs."""
    spellings = {n.casefold(): set(group) for group in _IL_CITY_NAMES for n in group}
    out: dict[str, set[str]] = {}
    for key, group in spellings.items():
        out[key] = set(group)
    for names, cities in _IL_REGIONS.items():
        members = {s for c in cities for s in spellings.get(c.casefold(), {c})}
        for n in names:
            out.setdefault(n.casefold(), set()).update(names, members)
        for m in members:
            out.setdefault(m.casefold(), set()).update(names)
    return out


_IL_PLACES = _il_place_index()


def widen_city_pairs(pairs: list) -> list[tuple]:
    """pairs plus every other name the same Israeli place goes by."""
    out = list(pairs)
    for code, name in pairs:
        if code in (None, "IL"):
            out += [(code, n) for n in sorted(_IL_PLACES.get(name.casefold(), ())) if (code, n) not in out]
    return out


def wanted_cities(params: dict) -> list[str]:
    """The city names alone, for callers that only need to know which."""
    out: list[str] = []
    for _, name in wanted_city_pairs(params):
        if name not in out:
            out.append(name)
    return out


# The job ids a caller asked for.
#
# This is what the Saved view is built on: the board holds a reader's
# stars as ids and asks for exactly those rows, so a star stays visible
# whether or not the job happens to be in the 50 rows currently loaded.
#
# Validated rather than interpolated, same rule as the country codes
# above. An id here is loader/load_to_sqlite.py's job_id(), an md5
# hexdigest slice, so lowercase hex is the only shape a real one takes
# and anything else cannot match a row anyway. Dropped rather than
# rejected, so a stale star naming a job from before a re-keying narrows
# the request instead of erroring the whole board out.
#
# 200 is the cap because a request naming every star a person has is
# still one bound parameter each, and an unbounded IN list is a query
# SQLite can refuse to compile at all.
MAX_IDS_FILTER = 200
JOB_ID_RE = re.compile(r"^[0-9a-f]{8,64}$")


def is_job_id(value) -> bool:
    """Whether this could be an id this database holds. Used by the API's
    own /me/saved routes too, so a saved row can never be written for
    something that is not a job.
    """
    return isinstance(value, str) and JOB_ID_RE.match(value) is not None


def wanted_ids(params: dict) -> list[str]:
    out: list[str] = []
    for part in (params.get("ids") or "").split(","):
        jid = part.strip()
        if is_job_id(jid) and jid not in out:
            out.append(jid)
    return out[:MAX_IDS_FILTER]


def has_places(conn) -> bool:
    """Whether this database carries the country and city columns.

    Same reason has_fts_index exists, and the same trap load_to_sqlite.py
    warns about at _NEW_COLUMNS: this Lambda's code and the database it
    reads deploy on completely separate clocks. Code ships in seconds,
    jobs-read.db only gains a column when the merge next rebuilds it, up
    to an hour later. Shipping the country filter before that window
    closed turned every ?country= request into "no such column: country",
    exactly as that comment predicted for company_name. Confirmed live,
    on the very deploy the comment was warning about.

    Degrading means the filter is ignored for one merge cycle, so a
    reader sees more listings than they asked for rather than an error.
    """
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        return "country" in cols and "city" in cols
    except Exception:
        return False


def israel_clause(places: bool) -> tuple[str, list]:
    """The Israel-only filter as one SQL clause plus its bound arguments.

    Two ways to ask the same question, and one of them is free. The
    country column already holds this answer, derived from these very
    keywords by countries_of (countries.py says why the two are required
    to agree), so reading it is a single LIKE against a short list of
    codes. Matching the raw location text instead is forty LIKEs over
    free text, and no index helps either shape.

    Measured live before this existed: /api/facets?israel_only=1 took
    14.2s against country=IL's 3.9s, and /api/jobs 5.8s against 1.3s.
    The two disagreed on 2 rows in 3,002, both of them rows the column
    had gone stale on rather than rows the keywords read better.

    The keyword form stays for a snapshot written before the column
    existed, on the same degrade-rather-than-error rule has_places is
    there for.
    """
    if places:
        return "(',' || COALESCE(country, '') || ',') LIKE ?", ["%,IL,%"]
    # REPLACE, not NOT LIKE. A location can name a real Israeli office
    # and a Beth Israel hospital in the same string, and NOT LIKE would
    # throw the whole row away. Blanking the false friend first leaves
    # every other keyword free to match what is left, which is exactly
    # what countries.matches_israel does in Python.
    haystack = "LOWER(COALESCE(location, ''))"
    for name in IL_FALSE_FRIENDS:
        haystack = f"REPLACE({haystack}, '{name}', ' ')"
    return ("(%s)" % " OR ".join(f"{haystack} LIKE ?" for _ in IL_KEYWORDS),
            [f"%{kw}%" for kw in IL_KEYWORDS])


def build_jobs_where(params: dict, has_fts=False,
                     places: bool = True) -> tuple[str, list]:
    """Same WHERE-clause construction route_jobs() uses for /api/jobs,
    minus sort/limit/offset (callers that need a full listing add those
    themselves; the alert evaluator only ever needs WHERE + first_seen).

    has_fts is a SnapshotCaps from has_fts_index(), or the bare bool it
    used to be; both are accepted so no caller had to change.
    """
    caps = SnapshotCaps.coerce(has_fts)
    has_fts = caps.fts
    # The old q is answered as a search. It was a LIKE over four columns,
    # a read of every open row (past the 25s guard on the box), and search
    # covers the same fields. The board and the MCP no longer send it;
    # saved alerts and old links still do. Beside a search it adds nothing.
    if params.get("q") and not params.get("search"):
        params = {**params, "search": params["q"]}
    where = ["1=1"]
    args: list = []

    if not bool_param(params, "include_closed"):
        where.append("closed_at IS NULL")

    confidence = params.get("confidence", "verified")
    if confidence == "verified":
        where.append("confidence = 'verified'")
    elif confidence == "best_effort":
        where.append("confidence = 'best_effort'")
    elif confidence != "all":
        raise ValueError("confidence must be one of: verified, best_effort, all")

    _add_in_filter(where, args, params, "ats", "ats")
    _add_in_filter(where, args, params, "company", "company_domain")
    if bool_param(params, "exclude_staffing"):
        where.append(f"company_domain NOT IN ({_STAFFING_SQL})")
    # "department" is the param/UI name (see CATEGORIES above for why),
    # but it now filters on the normalized category_of(department,
    # title), not the raw column -- _add_in_filter just interpolates
    # whatever column expression it's given.
    _add_in_filter(where, args, params, "department", caps.category_col or "category_of(department, title)")
    # include_unknown is set by alerts.py alone: an alert would rather
    # mail a listing that never said its workplace than miss it. 80% of
    # open Israeli listings don't (2026-12-08), so ticking all three
    # workplaces used to hide most of the country. Not the level: 65%
    # never say one, mostly roles that aren't the one asked for, and
    # letting them through took a junior alert from 9 matches a week to
    # 514 and its query from 0.3s to 53s.
    unknown = bool_param(params, "include_unknown")
    _add_in_filter(where, args, params, "seniority", "seniority")
    _add_in_filter(where, args, params, "location", "location")
    _add_in_filter(where, args, params, "workplace", "workplace_type", or_null=unknown)
    # roles=tech: only listings the classifier (api/role_class.py) judged
    # technical work. Anything else, or nothing, is every role. The
    # handler drops the parameter when the snapshot predates the column.
    if (params.get("roles") or "").lower() == "tech":
        where.append("role_class = 'tech'")

    wanted_id_list = wanted_ids(params)
    if wanted_id_list:
        where.append("id IN (%s)" % ",".join("?" * len(wanted_id_list)))
        args.extend(wanted_id_list)
    # No else branch on purpose. An ids param that survives validation
    # empty (every id malformed, or a bare "ids=") adds no clause at all,
    # so the board comes back unfiltered rather than empty, which is how
    # every other filter in this file treats a value it cannot use.

    if not bool_param(params, "include_outdated"):
        fresh_sql, fresh_args = fresh_clause(caps)
        where.append(fresh_sql)
        args.extend(fresh_args)

    wanted = wanted_skills(params)
    # Best matches on the board and an alert built from a CV both mean
    # listings that share at least one skill. There used to be a rank-only
    # mode for the board that kept every listing and just ordered it, and
    # it made the count and the filters look broken: Israel in Best
    # matches said 2,612 listings, the same as All listings. Reported live.
    if wanted:
        # OR, not AND. This is the CV match, and a person who knows a
        # dozen things is not looking for the job that demands all
        # twelve. It ranks by how many overlap instead (see
        # skills_score_sql); the filter only decides who is on the list.
        #
        # Matched against the tagged `skills` column rather than the
        # description, because both sides already speak one vocabulary:
        # probe.py tags every job from skills.py and the CV analyser
        # reads a CV with the same terms. A LIKE over descriptions would
        # find "no Python experience required" and call it a match.
        rowset = skill_rowset.get()
        if rowset:
            where.append(f"jobs.rowid IN (SELECT rid FROM temp.{rowset})")
        elif not bool_param(params, "include_closed"):
            # The matching rows found by a scan of idx_jobs_open_skills,
            # which covers this subquery, and only those rows read whole.
            # Left as a plain test, the page query walked
            # idx_jobs_open_confidence and read the full row of every open
            # verified job to look at its skills: 1.19M rows, past the
            # box's 25s guard for Best matches (2026-10-19). Same rows
            # either way; where the index is missing this is the same scan.
            where.append("jobs.rowid IN (SELECT rowid FROM jobs WHERE closed_at IS NULL AND skill_hits(skills, ?) > 0)")
            args.append(skill_key(wanted))
        else:
            where.append("skill_hits(skills, ?) > 0")
            args.append(skill_key(wanted))

    wanted_countries = wanted_country_codes(params) if places else []
    wanted_city_names = wanted_city_pairs(params) if places else []
    prows = place_rowset.get()
    if prows and (wanted_countries or wanted_city_names)             and not bool_param(params, "include_closed")             and prows[1] == (tuple(wanted_countries), tuple(wanted_city_names)):
        where.append(f"jobs.rowid IN (SELECT rid FROM temp.{prows[0]})")
        wanted_countries = wanted_city_names = []
    if wanted_countries:
        # OR across codes, and a LIKE against the comma-joined column for
        # the same reason skills uses one: a job can name more than one
        # country, and "Remote, Canada; Remote, Israel" has to be findable
        # under either. Comma-wrapped so IL never matches the IL inside
        # some future three-letter code.
        clauses = " OR ".join("(',' || COALESCE(country, '') || ',') LIKE ?" for _ in wanted_countries)
        where.append(f"({clauses})")
        args.extend(f"%,{c},%" for c in wanted_countries)

    if wanted_city_names:
        # Same shape as country above, against a column stored the same
        # comma-joined way, and OR across the names for the same reason: a
        # posting naming two offices has to be findable under either.
        # Comma-wrapped so "Haifa" never matches inside some longer name
        # that happens to contain it.
        #
        # Combined with country by AND, like every other filter here, so
        # country=IL&city=Haifa asks for both and a Haifa in some other
        # country would not answer it. A city written with its own
        # country, "AR:Buenos Aires", is ANDed with that country inside
        # its clause, so two such cities in two countries still OR.
        if unknown:
            wanted_city_names = widen_city_pairs(wanted_city_names)
        clauses, city_args = city_clauses(wanted_city_names)
        if unknown:
            # A listing in the right country that names no city might be
            # in the one asked for (a fifth of Israel's, 2026-12-08).
            if wanted_countries:
                clauses += " OR COALESCE(city, '') = ''"
            for code in sorted({c for c, _ in wanted_city_names if c}):
                clauses += " OR ((',' || COALESCE(country, '') || ',') LIKE ? AND COALESCE(city, '') = '')"
                city_args.append(f"%,{code},%")
        where.append(f"({clauses})")
        args.extend(city_args)

    if params.get("search"):
        # One parse (api/search_terms.py), compiled by search_compile into
        # the clauses that decide what qualifies. relevance_score_sql
        # compiles the same SearchQuery for the order.
        clauses, clause_args = search_compile.where_sql(search_query(params), caps, search_rowset.get())
        where.extend(clauses)
        args.extend(clause_args)

    if params.get("keywords"):
        # ';'-separated, ALL must appear (AND, not OR): "azure;excel;iso"
        # means the job mentions all three. Matched against title OR
        # description so it still works for ATSes with no description.
        for term in (t.strip() for t in params["keywords"].split(";")):
            if not term:
                continue
            like = f"%{term.lower()}%"
            if caps.fts_full and fts_safe(term):
                where.append("jobs.rowid IN (SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH ?)")
                args.append(fts_escape(term))
            elif has_fts:
                # Descriptions no longer live in this table (see
                # db/schema.sql's jobs_fts and loader/descriptions.py), so
                # the text half of this match comes from the full-text
                # index instead of a LIKE scan. Faster too: a real index
                # rather than a substring scan over every open row.
                # Title still matches by substring, so a partial word in
                # a title behaves exactly as it always has.
                where.append(
                    "(LOWER(title) LIKE ? OR jobs.rowid IN "
                    "(SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH ?))"
                )
                args.extend([like, fts_escape(term)])
            else:
                # No FTS table in this database: a partition written
                # before the index existed, or any caller still holding a
                # snapshot with the description column populated. Falls
                # back to the original behaviour rather than silently
                # matching nothing, which is what a keyword filter
                # failing open would do to saved alerts.
                where.append("(LOWER(title) LIKE ? OR LOWER(COALESCE(description, '')) LIKE ?)")
                args.extend([like, like])

    if bool_param(params, "israel_only"):
        clause, il_args = israel_clause(places)
        where.append(clause)
        args.extend(il_args)

    # Age counts from the earliest of the employer's date, the date a
    # Workday repost replaced (first_posted_at) and our first sighting, so
    # a re-dated listing is not new again (issue #106). Alerts key on
    # first_seen the same way.
    min_age = params.get("min_age_days")
    if min_age:
        # Old enough if any of the dates is. A row with no posted_at counts
        # from first_seen, which is never later than the real posting.
        terms = ["julianday('now') - julianday(posted_at) >= ?", "julianday('now') - julianday(first_seen) >= ?"]
        if caps.first_posted_at:
            terms.append("julianday('now') - julianday(first_posted_at) >= ?")
        where.append("(%s)" % " OR ".join(terms))
        args.extend([int(min_age)] * len(terms))

    max_age = params.get("max_age_days")
    if max_age:
        # New enough only if every date is, written as separate terms so
        # the posted_at one is still answered from the board and facet
        # indexes before a row is read. No posted_at stays excluded: a
        # first sighting alone cannot say the listing is new.
        where.append("posted_at IS NOT NULL AND julianday('now') - julianday(posted_at) <= ?")
        args.append(int(max_age))
    # shortcut: the other dates are in no index, so each row inside the
    # posted_at window is read. Measured on the box: 30 days went from
    # 7.8s to 46s, 1 and 7 days unchanged. Index first_seen to lift this.
    if max_age and int(max_age) <= 7:
        where.append("julianday('now') - julianday(first_seen) <= ?")
        args.append(int(max_age))
        if caps.first_posted_at:
            where.append("(first_posted_at IS NULL OR julianday('now') - julianday(first_posted_at) <= ?)")
            args.append(int(max_age))

    _add_salary_filter(where, args, params, caps)

    return " AND ".join(where), args


def _add_salary_filter(where: list, args: list, params: dict, caps: "SnapshotCaps") -> None:
    """salary_min / salary_max, in monthly gross shekels, plus salary_known.

    Overlap, not containment: a listing at 30-40 answers a search for
    35-50, because a reader asking for at least 35 would take that job.

    A listing with no shekel figure stays while the handles move. Most
    listings quote nothing, so a range that dropped them would answer a
    nudge on one handle by deleting most of the board. salary_known=1 is
    the separate control for the other behaviour.

    Skipped on a snapshot without the columns: a filter ignored hands
    back a wider answer, where naming a missing column hands back a 500.
    """
    # An employer's own figure, in whatever currency they wrote it. Not
    # tied to the shekel columns, so it works on every board.
    if bool_param(params, "salary_disclosed"):
        where.append("salary_source = 'disclosed'")
    if not caps.salary_ils:
        return
    known_only = bool_param(params, "salary_known")
    if known_only:
        where.append("salary_min_ils IS NOT NULL")

    def bound(name: str, clause: str) -> None:
        raw = params.get(name)
        if not raw:
            return
        try:
            value = int(float(raw))
        except (TypeError, ValueError):
            return
        where.append(clause if known_only else f"({clause} OR salary_min_ils IS NULL)")
        args.append(value)

    bound("salary_min", "salary_max_ils >= ?")
    bound("salary_max", "salary_min_ils <= ?")
