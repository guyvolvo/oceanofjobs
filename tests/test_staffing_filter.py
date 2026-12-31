"""exclude_staffing=1 leaves out the firms in STAFFING_DOMAINS, counts on
the facets index rather than reading every row, and every job says
whether a staffing firm posted it (#142).

Run: python -m pytest tests/test_staffing_filter.py
"""

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "loader"))
sys.path.insert(0, str(ROOT / "api"))
for k, v in {"ALERTS_TABLE": "test-alerts", "DATA_BUCKET": "test-bucket", "DATA_KEY": "jobs.db",
             "AWS_DEFAULT_REGION": "il-central-1", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing"}.items():
    os.environ.setdefault(k, v)

import load_to_sqlite as lts  # noqa: E402
import handler  # noqa: E402
import job_filters  # noqa: E402


def board(domain, n):
    return {"domain": domain, "ats": "greenhouse", "token": domain.split(".")[0], "confidence": "verified",
            "job_count": n, "jobs": [{"external_id": f"{domain}-{i}", "ats": "greenhouse", "title": f"Engineer {i}",
                                      "url": f"https://{domain}/{i}", "location": "Tel Aviv, Israel"} for i in range(n)]}


def test_exclude_staffing(tmp_path):
    assert "experis.co.il" in job_filters.STAFFING_DOMAINS
    conn = lts.open_db(tmp_path / "t.db")
    path = tmp_path / "resolved.json"
    path.write_text(json.dumps([board("acme.com", 2), board("experis.co.il", 3)]), encoding="utf-8")
    with conn:
        lts.load_resolved(conn, path)
        lts.normalize_posted_at(conn)
        lts.ensure_box_indexes(conn, optimize=False)
    job_filters.register_functions(conn)
    handler.get_connection = lambda: conn
    caps = job_filters._read_caps(conn)

    every = handler.route_jobs({})
    assert every["total"] == 5
    assert sorted(j["staffing"] for j in every["jobs"]) == [False, False, True, True, True]
    for p in ({}, {"country": "IL"}, {"company": "experis.co.il"}, {"search": "engineer"}):
        got = handler.route_jobs({**p, "exclude_staffing": "1"})
        assert all(j["company_domain"] == "acme.com" for j in got["jobs"]), p
        assert got["total"] == len(got["jobs"]) == (0 if "company" in p else 2), p
    # Covered by the facets index, so facet counts and the board count stay on it.
    assert job_filters.facet_index_hint({"exclude_staffing": "1", "country": "IL"}, caps).endswith("open_facets")
    where_sql, args = job_filters.build_jobs_where({"exclude_staffing": "1"}, caps)
    plan = " ".join(r[3] for r in conn.execute(
        f"EXPLAIN QUERY PLAN SELECT COUNT(*) FROM jobs INDEXED BY idx_jobs_open_facets WHERE {where_sql}", args))
    assert "COVERING INDEX idx_jobs_open_facets" in plan
    assert handler.route_job_detail(every["jobs"][0]["id"])["staffing"] is every["jobs"][0]["staffing"]
    conn.close()
