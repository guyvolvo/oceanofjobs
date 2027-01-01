"""Searching for a company from the Companies dropdown.

The dropdown lists the 500 biggest employers, and its search box used to
filter only those, so "micr" said No matches while Microsoft had listings.
/api/companies/search asks the snapshot for any company whose domain or
name contains the text, counted under the board's other filters.

Run directly, no framework:  python tests/test_company_search.py
"""

import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "api"))

os.environ.setdefault("ALERTS_TABLE", "test-alerts")
os.environ.setdefault("DATA_BUCKET", "test-bucket")
os.environ.setdefault("DATA_KEY", "jobs.db")
os.environ.setdefault("AWS_DEFAULT_REGION", "il-central-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

import aggregates  # noqa: E402
import handler  # noqa: E402
import job_filters  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


def build(with_names=True):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE jobs (id TEXT PRIMARY KEY, company_domain TEXT, ats TEXT, title TEXT,
        location TEXT, department TEXT, seniority TEXT, workplace_type TEXT, url TEXT, posted_at TEXT,
        confidence TEXT, first_seen TEXT, last_seen TEXT, closed_at TEXT, skills TEXT, description TEXT)""")
    cols = "domain TEXT PRIMARY KEY, ats TEXT" + (", company_name TEXT" if with_names else "")
    conn.execute(f"CREATE TABLE companies ({cols})")
    companies = [("microsoft.com", "microsoft", "Microsoft"), ("tripactions.com", "greenhouse", "Navan"),
                 ("micro_focus.com", "workday", "Micro Focus"), ("wix.com", "greenhouse", "Wix"),
                 ("checkpoint.com", "own", "checkpoint"), ("monday.com", "greenhouse", "monday"),
                 ("checkmarx.com", "greenhouse", "Checkmarx")]
    for d, ats, name in companies:
        if with_names:
            conn.execute("INSERT INTO companies VALUES (?,?,?)", (d, ats, name))
        else:
            conn.execute("INSERT INTO companies VALUES (?,?)", (d, ats))
    jobs = [("m1", "microsoft.com", "Tel Aviv, Israel"), ("m2", "microsoft.com", "Redmond, US"),
            ("n1", "tripactions.com", "Tel Aviv, Israel"), ("f1", "micro_focus.com", "London, UK"),
            ("w1", "wix.com", "Tel Aviv, Israel"), ("w2", "wix.com", "Tel Aviv, Israel"),
            ("c1", "checkpoint.com", "Tel Aviv, Israel"), ("d1", "monday.com", "Tel Aviv, Israel"),
            ("x1", "checkmarx.com", "Tel Aviv, Israel")]
    for jid, d, loc in jobs:
        conn.execute("INSERT INTO jobs (id, company_domain, ats, title, location, confidence, posted_at, first_seen, last_seen)"
                     " VALUES (?,?,'x','Engineer',?,'verified',datetime('now'),datetime('now'),datetime('now'))", (jid, d, loc))
    conn.commit()
    job_filters.register_functions(conn)
    return conn


conn = build()
found = aggregates.search_companies(conn, {"name": "micr"})["companies"]
check("a domain search finds companies past any top-N cut",
      [r["value"] for r in found] == ["microsoft.com", "micro_focus.com"], repr(found))
check("counts are open listings", found[0]["n"] == 2, repr(found))
check("the company's own name is searched too",
      [r["value"] for r in aggregates.search_companies(conn, {"name": "navan"})["companies"]] == ["tripactions.com"])
check("case does not matter", aggregates.search_companies(conn, {"name": "MICROSOFT"})["companies"][0]["value"] == "microsoft.com")
check("an underscore is a literal character, not a wildcard",
      [r["value"] for r in aggregates.search_companies(conn, {"name": "o_f"})["companies"]] == ["micro_focus.com"],
      repr(aggregates.search_companies(conn, {"name": "o_f"})["companies"]))
names = lambda q, c=None: [r["value"] for r in aggregates.search_companies(c or conn, {"name": q})["companies"]]  # noqa: E731
check("spaces in the name are ignored (Check Point finds checkpoint.com)", names("Check Point") == ["checkpoint.com"],
      repr(names("Check Point")))
check("a space for the dot finds monday.com", names("monday com") == ["monday.com"], repr(names("monday com")))
check("the dot itself still works", names("monday.com") == ["monday.com"])
check("a hyphen is ignored too", names("check-point") == ["checkpoint.com"])
check("dropping spaces does not widen the match (check point is not Checkmarx)", "checkmarx.com" not in names("check point"))
check("one letter and a dot asks nothing", names("m.") == [] and names("- -") == [])
check("a name that is nowhere finds nothing", names("zz top") == [])
check("two letters with a dot between are not squashed into a wider match", names("m.c") == [], repr(names("m.c")))
check("one character asks nothing", aggregates.search_companies(conn, {"name": "m"})["companies"] == [])
check("other filters still count", aggregates.search_companies(conn, {"name": "micro", "search": "nothing-matches-this"})["companies"] == [])
check("the company filter itself is ignored, so a ticked company does not hide the others",
      len(aggregates.search_companies(conn, {"name": "micr", "company": "wix.com"})["companies"]) == 2)

bare = build(with_names=False)
check("a snapshot without company names drops spaces too",
      [r["value"] for r in aggregates.search_companies(bare, {"name": "check point"})["companies"]] == ["checkpoint.com"])
check("a snapshot without company names still searches domains",
      [r["value"] for r in aggregates.search_companies(bare, {"name": "micr"})["companies"]] == ["microsoft.com", "micro_focus.com"])

# #142: short brand names went to whichever company had the most listings
# and held those letters anywhere. Each decoy here has more listings.
brands = sqlite3.connect(":memory:")
brands.row_factory = sqlite3.Row
brands.executescript("""CREATE TABLE jobs (id TEXT PRIMARY KEY, company_domain TEXT, ats TEXT, title TEXT,
    location TEXT, department TEXT, seniority TEXT, workplace_type TEXT, url TEXT, posted_at TEXT,
    confidence TEXT, first_seen TEXT, last_seen TEXT, closed_at TEXT, skills TEXT, description TEXT);
    CREATE TABLE companies (domain TEXT PRIMARY KEY, ats TEXT, company_name TEXT);""")
pairs = [("wiz", "wiz.io", "Wiz, Inc.", "dealertire.com", "Dent Wizard International"),
         ("island", "island.io", "Island", "medaviehs.com", "Island EMS"),
         ("unity", "unitytech.ai", "Unity Technologies SF", "seamar.org", "Sea Mar Community Health Center"),
         ("ramp", "ramp.com", "Ramp", "eisneramper.com", "EA RESIG"),
         ("via", "ridewithvia.com", "Via", "iqvia.com", "IQVIA"),
         ("arm", "arm.com", "Arm", "astrazeneca.com", "AstraZeneca Pharmaceuticals"),
         ("meta", "meta.com", "Meta", "aiam.com", "American Iron and Metal")]
for _, real, real_name, decoy, decoy_name in pairs:
    for d, name, count in ((real, real_name, 1), (decoy, decoy_name, 3)):
        brands.execute("INSERT INTO companies VALUES (?,'x',?)", (d, name))
        for i in range(count):
            brands.execute("INSERT INTO jobs (id, company_domain, ats, title, location, confidence, posted_at, first_seen,"
                           " last_seen) VALUES (?,?,'x','Engineer','Tel Aviv, Israel','verified',datetime('now'),"
                           "datetime('now'),datetime('now'))", (f"{d}{i}", d))
job_filters.register_functions(brands)
for q, real, *_ in pairs:
    got = aggregates.search_companies(brands, {"name": q})["companies"]
    check(f"{q} picks {real} over a bigger company that only contains the letters",
          got and got[0]["value"] == real and got[0]["match"] < got[-1]["match"], repr([dict(r) for r in got]))
brands.execute("INSERT INTO companies VALUES ('islandhealth.ca','x','Vancouver Island Health')")
brands.execute("INSERT INTO jobs (id, company_domain, ats, title, location, confidence, posted_at, first_seen, last_seen)"
               " VALUES ('vih','islandhealth.ca','x','Engineer','Tel Aviv, Israel','verified',datetime('now'),"
               "datetime('now'),datetime('now'))")
check("tiers: equal, starts with, whole word",
      [r["match"] for r in aggregates.search_companies(brands, {"name": "island"})["companies"]] == [0, 1, 1],
      repr([dict(r) for r in aggregates.search_companies(brands, {"name": "island"})["companies"]]))
for d, name, count in (("getacme.com", "Acme, Inc.", 1), ("acmewidgets.com", "Acme Widgets", 3)):
    brands.execute("INSERT INTO companies VALUES (?,'x',?)", (d, name))
    for i in range(count):
        brands.execute("INSERT INTO jobs (id, company_domain, ats, title, location, confidence, posted_at, first_seen,"
                       " last_seen) VALUES (?,?,'x','Engineer','Tel Aviv, Israel','verified',datetime('now'),"
                       "datetime('now'),datetime('now'))", (f"{d}{i}", d))
check("a trailing legal suffix does not stop an exact name match",
      [(r["value"], r["match"]) for r in aggregates.search_companies(brands, {"name": "acme"})["companies"]]
      == [("getacme.com", 0), ("acmewidgets.com", 1)],
      repr([dict(r) for r in aggregates.search_companies(brands, {"name": "acme"})["companies"]]))
brands.execute("INSERT INTO companies VALUES ('wellhealth.com','x','Wellhealth Group')")
for i in range(5):
    brands.execute("INSERT INTO jobs (id, company_domain, ats, title, location, confidence, posted_at, first_seen,"
                   " last_seen) VALUES (?,'wellhealth.com','x','Engineer','Tel Aviv, Israel','verified',"
                   "datetime('now'),datetime('now'),datetime('now'))", (f"wh{i}",))
check("a whole word in the name ranks above a bigger bare substring",
      [(r["value"], r["match"]) for r in aggregates.search_companies(brands, {"name": "health"})["companies"]]
      == [("seamar.org", 2), ("islandhealth.ca", 2), ("wellhealth.com", 3)],
      repr([dict(r) for r in aggregates.search_companies(brands, {"name": "health"})["companies"]]))

handler.get_connection = lambda: conn
resp = handler.lambda_handler({"rawPath": "/api/companies/search", "rawQueryString": "name=wix",
                               "queryStringParameters": {"name": "wix"},
                               "requestContext": {"http": {"method": "GET"}}}, None)
import json  # noqa: E402
body = json.loads(resp["body"])
check("the route answers before /companies", resp["statusCode"] == 200 and body["companies"][0]["value"] == "wix.com", repr(resp)[:200])

print()
if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
