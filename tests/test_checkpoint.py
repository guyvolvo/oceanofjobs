"""Check Point, read from SmartRecruiters (probe.f_checkpoint).

Its own careers site moved to SmartRecruiters on or about 2026-10-21 and
every read failed, silently, for 67 days (#134). The rows keep the
"checkpoint" ATS and the careers host as token, so the pin, the hourly
Lambda and the close pass carry on unchanged.

Run directly, no framework:  python tests/test_checkpoint.py
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "api"))

import probe  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self.body = status, body
        self.headers = {"Content-Type": "application/json"}

    def json(self):
        return self.body


class Sess:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, **kw):
        self.calls.append(url)
        for key, resp in self.pages.items():
            if key in url:
                return resp
        return Resp(404)


def posting(pid, name, city, country, hybrid=False):
    return {"id": pid, "name": name, "releasedDate": "2026-12-27T12:31:24.081Z",
            "location": {"city": city, "country": country, "remote": False, "hybrid": hybrid},
            "department": {}, "experienceLevel": {"id": "mid_senior_level"}}


ROLES = [posting("744000169043669", "Professional Services Consultant", "Madrid", "es", hybrid=True),
         posting("744000169040439", "Software Developer", "Tel Aviv", "il")]
LIST = "postings?limit=100"
DETAIL = {"jobAd": {"sections": {"jobDescription": {"text": "<p>Build the firewall.</p>"}}}}


def listing(roles, total=None, offset=0):
    return Resp(200, {"offset": offset, "limit": 100, "totalFound": len(roles) if total is None else total,
                      "content": roles})


def read(pages, **kw):
    probe._cond.why = None
    return probe.f_checkpoint(Sess(pages), "careers.checkpoint.com", **kw)


# The guard. The guess loop hands every fetcher a slug off a domain.
for bad in ["checkpoint", "checkpoint.com", "www.checkpoint.com", "", None]:
    sess = Sess({LIST: listing(ROLES)})
    check(f"a guessed token {bad!r} makes no request",
          probe.f_checkpoint(sess, bad) is None and not sess.calls)

# One full read.
sess = Sess({LIST: listing(ROLES)})
jobs = probe.f_checkpoint(sess, "careers.checkpoint.com")
check("reads every role", jobs is not None and [j.external_id for j in jobs] == [r["id"] for r in ROLES],
      repr(jobs))
check("asks Check Point's SmartRecruiters board",
      probe.CHECKPOINT_SMARTRECRUITERS in sess.calls[0], sess.calls[0])
check("rows stay under the checkpoint ATS and the careers host",
      all((j.ats, j.token) == ("checkpoint", "careers.checkpoint.com") for j in jobs))
check("the apply link is SmartRecruiters' public page",
      jobs[0].url == f"https://jobs.smartrecruiters.com/{probe.CHECKPOINT_SMARTRECRUITERS}/744000169043669",
      jobs[0].url)
check("the posting date comes through", bool(jobs[0].posted_at), repr(jobs[0].posted_at))
check("hybrid comes through", jobs[0].workplace_type == "hybrid", repr(jobs[0].workplace_type))
check("no budget fetches no descriptions", len(sess.calls) == 1 and all(j.description is None for j in jobs))
filled = probe._fill_classifications(jobs, "checkpoint.com")
check("countries resolve", [j.country for j in filled] == ["ES", "IL"], repr([j.country for j in filled]))

# A short or empty read must fail, and say why, or the close pass would
# close the rest.
check("an empty board is a failed read", read({LIST: listing([])}) is None)
check("the empty read says why", "listed no roles" in (probe._cond.why or ""), repr(probe._cond.why))
check("a 403 is a failed read", read({LIST: Resp(403)}) is None)
check("the 403 says why", "no complete read" in (probe._cond.why or ""), repr(probe._cond.why))
check("a missing second page is a failed read",
      read({"offset=": Resp(500), LIST: listing(ROLES, total=150)}) is None)

# Descriptions: only for roles not already described, within the budget.
probe.FETCH_FULL_DESCRIPTIONS, was = True, probe.FETCH_FULL_DESCRIPTIONS
try:
    sess = Sess({LIST: listing(ROLES + [posting("3", "QA", "Ottawa", "ca")]), "/postings/": Resp(200, DETAIL)})
    jobs = probe.f_checkpoint(sess, "careers.checkpoint.com", known_ids={"744000169043669"}, description_budget=1)
finally:
    probe.FETCH_FULL_DESCRIPTIONS = was
details = [u for u in sess.calls if "/postings/" in u]
check("describes only undescribed roles, up to the budget",
      [u.rsplit("/", 1)[1] for u in details] == ["744000169040439"], repr(details))
body = {j.external_id: j.description for j in jobs}["744000169040439"] or ""
check("the description is the posting's text", "Build the firewall." in body, repr(body))

# Wiring.
check("registered as a fetcher", probe.FETCHERS.get("checkpoint") is probe.f_checkpoint)
check("polls hourly, not in the five-minute sweep", "checkpoint" in probe.SLOW_BOARD_ATS)
check("the stray Workable guess is excluded", ("workable", "checkpoint") in probe.KNOWN_FALSE_POSITIVES)
pin = probe.load_pins().get("checkpoint", {}).get("checkpoint.com", {})
check("checkpoint.com is pinned to its careers host", pin.get("token") == "careers.checkpoint.com", repr(pin))
# The handler reads its bucket at import; the value is never used here.
os.environ.setdefault("DATA_BUCKET", "unused-in-this-test")
import scrape_workday_handler  # noqa: E402
check("the hourly Lambda polls it", "checkpoint" in scrape_workday_handler.BIG_TECH_ATS)

# The handler's own call: its budget, and the fetcher's reason on failure.
seen = {}
real = probe.FETCHERS["checkpoint"]
probe.FETCHERS["checkpoint"] = lambda sess, token, **kw: seen.update(kw) or probe._fail("checkpoint x: listed no roles")
try:
    r = scrape_workday_handler._poll_big_tech(None, "checkpoint", "checkpoint.com",
                                              {"token": "careers.checkpoint.com"}, {"1"})
finally:
    probe.FETCHERS["checkpoint"] = real
check("the handler passes Check Point's own description budget",
      seen.get("description_budget") == scrape_workday_handler.CHECKPOINT_DESCRIPTIONS_PER_RUN, repr(seen))
check("a failed read's reason goes to companies.error",
      r["error"] == "checkpoint x: listed no roles" and r["ats"] is None and r["retryable"], repr(r))
probe.FETCHERS["checkpoint"] = lambda sess, token, **kw: None
try:
    r = scrape_workday_handler._poll_big_tech(None, "checkpoint", "checkpoint.com",
                                              {"token": "careers.checkpoint.com"}, set())
finally:
    probe.FETCHERS["checkpoint"] = real
check("a reason from an earlier board does not carry over",
      r["error"] == "no complete checkpoint read this run", repr(r["error"]))

print()
if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
