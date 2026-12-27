"""The learned estimator: what it parses, where it backs off, when it stays quiet.

The parser gets the most attention here because it is the part that can
quietly poison everything downstream. A model built on mis-parsed pay
looks perfectly healthy: the cells fill, the medians compute, the
backtest prints a number. The first version of this read "$17 - $24 per
hour, $2K - $10K commission" as a ten-million-dollar job, and nothing but
an eyeball on the extremes caught it.

Run directly, no framework:  python tests/test_salary_model.py
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from salary_model import (  # noqa: E402
    MAX_REL_SPREAD,
    MIN_ROWS,
    SalaryModel,
    metro_of,
    parse_disclosed,
    pay_in_description,
)

failures: list[str] = []


def check(name: str, got, want) -> None:
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}: {name}")
    if not ok:
        failures.append(f"{name}: got {got!r}, want {want!r}")


def check_true(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}: {name}")
    if not ok:
        failures.append(f"{name}{'  ' + detail if detail else ''}")


# Every shape that actually occurs in the data, by frequency.
check("plain annual range", parse_disclosed("$180K - $220K"), ("$", 180_000.0, 220_000.0))
check("comma thousands", parse_disclosed("$112,000 - $185,000"), ("$", 112_000.0, 185_000.0))
check("single figure", parse_disclosed("$70K"), ("$", 70_000.0, 70_000.0))
check("hourly annualised", parse_disclosed("$50 – $60 per hour"), ("$", 104_000.0, 124_800.0))
check("monthly annualised", parse_disclosed("$8,000 – $9,000 per month"), ("$", 96_000.0, 108_000.0))
check("sterling stays sterling", parse_disclosed("£130K - £180K"), ("£", 130_000.0, 180_000.0))
check("canadian dollars are their own currency",
      parse_disclosed("CA$120K - CA$150K"), ("CA$", 120_000.0, 150_000.0))

# The one that produced a ten-million-dollar job. Only the first clause
# is the salary; commission and bonus are not, and annualising them as
# an hourly rate is catastrophic rather than merely wrong.
check("commission after the bullet is ignored",
      parse_disclosed("$17 – $24 per hour • $2K – $10K Commission"),
      ("$", 35_360.0, 49_920.0))
check("equity after the bullet is ignored",
      parse_disclosed("$24 per hour • Offers Equity"), ("$", 49_920.0, 49_920.0))

# R$ is Brazilian real. Reading it as USD put a 1M-dollar row in the
# US cells.
check("R$ is not a dollar sign", parse_disclosed("R$920,000 - R$1,150,000"), None)
check("mixed currencies are refused, not guessed",
      parse_disclosed("$100K - £150K"), None)
check("no money at all", parse_disclosed("Competitive"), None)
check("below the sane floor is dropped", parse_disclosed("$0 – $1 per hour"), None)

# Metros, because raw location text gives one cell per listing.
check("bay area suburb", metro_of("San Carlos  - Hybrid"), "us-sf")
check("new york phrasing", metro_of("US - New York"), "us-nyc")
check("israel", metro_of("Israel, Tel Aviv"), "il")
check("US remote is its own market", metro_of("United States, Remote"), "us-remote")
# "Remote" alone says nothing about which country's pay scale applies.
# Reported live: "Remote - Singapore" was being priced from US cells in
# US dollars because the pattern matched the word and stopped looking.
check("remote elsewhere is not the US market", metro_of("Remote - Singapore"), None)
check("nor is bare remote", metro_of("Remote"), None)
check("a named place beats remote", metro_of("Remote - London"), "uk")
# Two-letter state codes collide with country codes: IN is Indiana and
# India, DE is Delaware and Germany.
check("an ambiguous country code is not a US state", metro_of("Remote - Delhi, IN"), None)
check("unplaceable location", metro_of("Shenzhen HQ"), None)
check("no location", metro_of(None), None)


def job(company="acme.com", location="San Francisco", seniority="senior", department="Engineering"):
    return {"company_domain": company, "location": location,
            "seniority": seniority, "department": department}


# The tightest cell answers when it has the rows for it.
rows = [(job(), 190_000 + i * 1000) for i in range(MIN_ROWS + 3)]
model = SalaryModel.build(rows, "$")
got = model.predict(job())
check_true("the tightest cell answers when it has MIN_ROWS",
           got is not None and got["level"] == "company+metro+seniority", str(got))

# One row short, so it must back off rather than quote a cell of four.
thin = [(job(company="thin.com"), 190_000 + i * 1000) for i in range(MIN_ROWS - 1)]
padding = [(job(company=f"other{i}.com"), 150_000 + i * 2000) for i in range(MIN_ROWS + 2)]
model = SalaryModel.build(thin + padding, "$")
got = model.predict(job(company="thin.com"))
check_true("a cell below MIN_ROWS backs off to a broader one",
           got is None or got["level"] != "company+metro+seniority", str(got))

# A company nobody has ever disclosed for still gets an answer from the
# market it sits in. This is the coverage the whole exercise is for.
got = model.predict(job(company="never-seen-before.com"))
check_true("an unseen company still lands on a market cell",
           got is None or not got["level"].startswith("company"), str(got))

# A cell whose middle half is still absurdly wide says nothing at all.
# This is the ₪20K-100K lesson, enforced rather than hoped for.
spread = [(job(company="wide.com"), pay) for pay in
          (30_000, 40_000, 60_000, 200_000, 400_000, 900_000, 1_200_000)]
model = SalaryModel.build(spread, "$")
got = model.predict(job(company="wide.com"))
check_true("a cell too wide to inform anyone is suppressed",
           got is None or (got["high"] - got["low"]) / got["low"] <= MAX_REL_SPREAD,
           str(got))

# A row missing the field a level keys on must not pool with every other
# row missing it. "None seniority at acme" is not a cell.
rows = [(job(seniority=None), 100_000 + i * 1000) for i in range(MIN_ROWS + 2)]
model = SalaryModel.build(rows, "$")
got = model.predict(job(seniority=None))
check_true("a missing key part is skipped, not grouped as itself",
           got is None or "seniority" not in got["level"], str(got))

# Survives a round trip, since the model ships as JSON and its keys are
# tuples, which JSON has no notion of.
rows = [(job(), 190_000 + i * 1000) for i in range(MIN_ROWS + 3)]
original = SalaryModel.build(rows, "$")
restored = SalaryModel.from_json(original.to_json())
check("a round trip through JSON predicts identically",
      restored.predict(job()), original.predict(job()))

# Pay written into a description (issue #113). Every sentence below is
# copied from a live listing, numbers included, unless it says otherwise.
NGC = ("We also offer exceptional benefits/healthcare and a great 401K matching program!\n\n"
       "Primary Level Salary Range: $147,500.00 - $221,000.00\n\n"
       "The above salary range represents a general guideline;")
check("Northrop's primary level range", pay_in_description(NGC, "US"), "$147,500 - $221,000")
check("rebuilt text parses as a disclosed range",
      parse_disclosed(pay_in_description(NGC, "US")), ("$", 147_500.0, 221_000.0))
check("Northrop's two levels give the span of both",
      pay_in_description("Primary Level Salary Range: $118,000.00 - $176,500.00\n\n"
                         "Secondary Level Salary Range: $147,500.00 - $221,000.00\n\nThe above salary range", "US"),
      "$118,000 - $221,000")
check("an hourly range and an annual one are not spanned (made up)",
      pay_in_description("Hourly rate: $40 - $50 per hour. Annual salary range: $83,200 - $104,000.", "US"), None)
check("Northrop intern pay is hourly",
      pay_in_description("Intern Pay Range: Bachelor’s: $19.50 to $35.50 per hour Master’s: $27.50 to $43.50 per hour", "US"),
      "$19.50 - $35.50 per hour")
check("Adobe hourly with cents",
      pay_in_description("The U.S. pay range for this position is $45.00 - $55.00 hourly. Your recruiter", "US"),
      "$45 - $55 per hour")
check("hourly rate annualises through parse_disclosed",
      parse_disclosed("$45 - $55 per hour"), ("$", 93_600.0, 114_400.0))
check("RTX's currency code after each figure",
      pay_in_description("The salary range for this role is 145,600 USD - 276,800 USD. The salary range provided", "US"),
      "$145,600 - $276,800")
check("a code in front signs both ends, even off a US-only listing",
      pay_in_description("Base salary range: USD 120,000 - 150,000 per year.", ""), "$120,000 - $150,000")
check("ranges in K, thousands signed once (made up)",
      pay_in_description("The base pay range for this role is $120-150K.", "US"), "$120,000 - $150,000")
check("Airbnb's em dash and trailing code",
      pay_in_description("USA Annual Base Pay Hiring Range $196,000 — $245,000 USD Reasonable Accommodations", "US"),
      "$196,000 - $245,000")
check("Coinbase's exclusion note does not read as a bonus",
      pay_in_description("Annual base salary range (excluding equity and bonus): $148,835 — $175,100 USD", "US"),
      "$148,835 - $175,100")
check("a sign-on bonus between cue and figures is skipped (made up)",
      pay_in_description("Compensation range: in addition, a sign-on bonus of $10,000 - $20,000 may apply.", "US"), None)
check("a bonus figure after a base range is not read as the range",
      pay_in_description("Base salary range: $150,000 - $180,000 plus a $20,000 - $30,000 annual bonus.", "US"),
      "$150,000 - $180,000")
check("Robinhood's zone label is skipped, the range may be another city's",
      pay_in_description("Base Pay Range: Zone 1 (Menlo Park, CA; New York, NY) $166,000 — $195,000 USD", "US"), None)
check("Nvidia's 20-94 intern spread is too wide to trust",
      pay_in_description("The expected hourly rate for this position is 20 USD – 94 USD.", "US"), None)
check("hourly-sized numbers with no hourly word are skipped",
      pay_in_description("Annual base salary range: $32.45 — $32.45 USD", "US"), None)
check("a monthly range is skipped (made up)",
      pay_in_description("Salary range: $20,000 - $25,000 per month", "US"), None)
check("a bare $ off a non-US listing is skipped, it may be CAD",
      pay_in_description("Salary range: $90,000 - $110,000", "CA"), None)
check("a single 'up to' figure is no range (made up)",
      pay_in_description("Salary range: up to $150,000", "US"), None)
check("a figure with no cue is skipped",
      pay_in_description("Closed deals ($50K–$250K+) and expanded accounts", "US"), None)
check("R$ is not a dollar sign (made up)",
      pay_in_description("Salary range: R$120,000 - R$150,000", "US"), None)
check("nothing to read", pay_in_description(None, "US"), None)

# CVS (cd69769322c43c52): the period is in the next sentence (issue #130).
CVS = ("## Pay Range\n\nThe typical pay range for this role is:\n\n$15.00 - $19.00\n\n"
       "This pay range represents the base hourly rate or base annual full-time salary for all "
       "positions in the job grade within which this position falls.")
check("CVS hourly range, period in the next sentence", pay_in_description(CVS, "US"), "$15 - $19 per hour")
check("CVS hourly range annualizes at 2080 hours",
      parse_disclosed(pay_in_description(CVS, "US")), ("$", 31_200.0, 39_520.0))
check("CVS salaried range on the same template stays annual",
      pay_in_description(CVS.replace("$15.00 - $19.00", "$157,800.00 - $363,936.00"), "US"),
      "$157,800 - $363,936")
check("an hourly word past the next range does not count (made up)",
      pay_in_description("Pay range: $20 - $30. Bonus range: $5 - $10 per hour.", "US"), None)
check("a far hourly word without one near stays unread past 150 chars (made up)",
      pay_in_description("Pay range: $20 - $30." + " x" * 80 + " hourly", "US"), None)
check("a salaried range is not rejected by 'week' in the next sentence (made up)",
      pay_in_description("Salary range: $90,000 - $110,000. This role works 40 hours per week.", "US"),
      "$90,000 - $110,000")

print()
if failures:
    print(f"{len(failures)} failed:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("all passed")
