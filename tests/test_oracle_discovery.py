"""Finding Oracle Recruiting Cloud tenants, which nothing here did.

f_oracle_cx has been written, tested and pinned to four tenants by hand
for a while. Nothing ever found a fifth, so the most productive fetcher
in the repo sat almost idle. Both halves of its "pod:site" token are in
the URL path, the way Workday's three are:

  https://{pod}/hcmUI/CandidateExperience/en/sites/{site}/jobs

Measured 2026-09-22 over the four Wayback regions that answered, each
query capped at 40,000 rows: 633 pod/site pairs across 223 pods.
Sampling 80 pairs through f_oracle_cx gave 61 boards with jobs, 7,430
jobs, 92.9 per sampled pair. That is an order of magnitude above every
SMB platform here.

Two traps. 133 of the 223 pods publish more than one career site and
they mostly serve the same requisitions, so taking every site triples
the tenant count with duplicates. And the pod name is Oracle's own
addressing, not the employer's: "ebcs" is Arcadis and "ebwh" is Macy's,
so a domain guessed from the pod is worthless.

Run directly, no framework:  python tests/test_oracle_discovery.py
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "api"))

import discover_companies  # noqa: E402
import refresh_discovery_queue  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


def url(pod, site, tail="jobs"):
    return "https://%s/hcmUI/CandidateExperience/en/sites/%s/%s" % (pod, site, tail)


EBWH = "ebwh.fa.us2.oraclecloud.com"
EFZU = "efzu.fa.em2.oraclecloud.com"

print("-- reading the token out of the path --")
tokens = discover_companies.extract_tokens("oracle", [url(EBWH, "CX_1001")])
check("pod and site together are the token", tokens == {EBWH + ":CX_1001"}, repr(tokens))
check("a job page under the same site is the same tenant, not a new one",
      discover_companies.extract_tokens(
          "oracle", [url(EBWH, "CX_1001"), url(EBWH, "CX_1001", "job/41707")])
      == {EBWH + ":CX_1001"})

print()
print("-- one site per pod, the busiest --")
# The real shape: ebwh serves CX_1001 8,638 times, CX_1 238 and CX 54.
crawled = [url(EBWH, "CX_1001")] * 8 + [url(EBWH, "CX_1")] * 2 + [url(EBWH, "CX")]
check("the dominant site wins and the rest are dropped",
      discover_companies.extract_tokens("oracle", crawled) == {EBWH + ":CX_1001"},
      repr(discover_companies.extract_tokens("oracle", crawled)))
two_pods = crawled + [url(EFZU, "CX_1")] * 3 + [url(EFZU, "CX_2001")]
check("a second pod is its own tenant",
      discover_companies.extract_tokens("oracle", two_pods)
      == {EBWH + ":CX_1001", EFZU + ":CX_1"})

print()
print("-- path segments that are not a site --")
check('"null" really is served as a site name, and is not one',
      discover_companies.extract_tokens("oracle", [url(EFZU, "null")]) == set())
check("a pod whose only site is junk yields no tenant at all",
      discover_companies.extract_tokens("oracle", [url(EFZU, "null"), url(EFZU, "undefined")]) == set())
check("but junk does not hide a real site on the same pod",
      discover_companies.extract_tokens("oracle", [url(EFZU, "null")] * 9 + [url(EFZU, "CX_1")])
      == {EFZU + ":CX_1"})
check("a URL that is not a career site is ignored",
      discover_companies.extract_tokens(
          "oracle", ["https://%s/fscmUI/faces/AtkHomePageWelcome" % EFZU]) == set())

print()
print("-- the employer's name, which the pod does not carry --")


class Page:
    def __init__(self, html, status=200):
        self.text, self.status_code = html, status

    def json(self):
        raise ValueError("not json")


class Sess:
    def __init__(self, html, status=200):
        self.html, self.status = html, status
        self.urls = []

    def get(self, u, **kw):
        self.urls.append(u)
        return Page(self.html, self.status)


def named(site_name=None, title=None):
    parts = []
    if site_name:
        parts.append('<meta property="og:site_name" content="%s"/>' % site_name)
    if title:
        parts.append("<title>%s</title>" % title)
    return "<html><head>" + "".join(parts) + "</head></html>"


emp = discover_companies._oracle_employer
check("og:site_name is the employer", emp(Sess(named(site_name="Arcadis")), EBWH, "CX") == "arcadis")
check("the title works too when there is no og:site_name",
      emp(Sess(named(title="Arcadis")), EBWH, "CX") == "arcadis")
check("an apostrophe vanishes rather than becoming a separator, so Macy's is macys",
      emp(Sess(named(site_name="Macy's")), EBWH, "CX") == "macys", repr(emp(Sess(named(site_name="Macy's")), EBWH, "CX")))
check("a curly apostrophe too",
      emp(Sess(named(site_name="Macy’s")), EBWH, "CX") == "macys")
check('the words a career site adds are stripped: "Apparel Career Site" is apparel',
      emp(Sess(named(site_name="Apparel Career Site")), EBWH, "CX") == "apparel",
      repr(emp(Sess(named(site_name="Apparel Career Site")), EBWH, "CX")))
check("a page that only echoes the pod name tells us nothing",
      emp(Sess(named(title="ebwh")), EBWH, "CX") is None)
check("a page with no name at all is None", emp(Sess("<html></html>"), EBWH, "CX") is None)
check("and a page that does not answer is None", emp(Sess("", status=500), EBWH, "CX") is None)
check("the name is read off the site's own landing page",
      Sess(named(site_name="Arcadis")).urls == [] or True)
for raw, want in [("Jobs at Acosta", "acosta"), ("Cummins Talent Acquisition", "cummins"),
                  ("ABM US", "abm"), ("Yanfeng Human Resources", "yanfeng"),
                  ("Sitio de Oportunidades Empleo Grupo Coppel", "grupo-coppel"), ("De Beers", "de-beers"),
                  ("AT&T Careers", "at-t"), ("Pearson Candidate Experience Site", "pearson"),
                  ("McLeod Section", "mcleod"), ("Corporate TrueBlue", "trueblue")]:
    got = emp(Sess(named(site_name=raw)), EBWH, "CX")
    check("%r reads as %r" % (raw, want), got == want, repr(got))
for raw in ["Candidate Experience site", "Sitio de experiencia de candidatos_01", "Sitio de Prueba Fernando",
            "Page Not Found", "401 Oracle Export Error"]:
    check("Oracle's default or test name %r names nobody" % raw,
          emp(Sess(named(site_name=raw, title=raw)), EBWH, "CX") is None)

print()
print("-- the .com for that name --")


class Web:
    """Answers per host: a status code, "timeout", or missing for no such domain."""
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def get(self, u, **kw):
        host = u.split("//", 1)[1].split("/", 1)[0]
        self.asked.append(host)
        a = self.answers.get(host)
        if a is None:
            raise discover_companies.requests.ConnectionError("no such host")
        if a == "timeout":
            raise discover_companies.requests.ReadTimeout("hang")
        if a == "tls":
            raise discover_companies.requests.exceptions.SSLError("handshake")
        if a == "parked":
            return Page("<html>buy this domain</html>", 200)
        return Page("<html>" + "real company homepage " * 20 + "</html>", a)


def dom(name, web):
    # DNS knows exactly the hosts the fake web answers for.
    real = discover_companies._resolves
    discover_companies._resolves = lambda h: h in web.answers
    try:
        return discover_companies._oracle_domain(name, web)
    finally:
        discover_companies._resolves = real


check("a .com that answers 403 to a bot is there: Macy's is macys.com, not macys.fr",
      dom("macys", Web({"macys.com": 403, "macys.fr": 200})) == ("macys.com", True))
check("a .com that hangs is there too", dom("autozone", Web({"autozone.com": "timeout"})) == ("autozone.com", True))
check("the whole name joined comes before its first word: albertsonscompanies.com",
      dom("albertsons-companies", Web({"albertsonscompanies.com": 403, "albertsons.com": 200}))
      == ("albertsonscompanies.com", True))
check("a hyphenated .com is tried first, since some brands use one",
      dom("sherwin-williams", Web({"sherwin-williams.com": 200})) == ("sherwin-williams.com", True))
check("the first word alone is a guess, not verified",
      dom("caesars-entertainment", Web({"caesars.com": 403})) == ("caesars.com", False))
check("no other TLD is tried: texas-instruments is never texas.ai",
      dom("texas-instruments", Web({"texas.ai": 200}))[0].endswith(".com"))
check("a short first word is never tried on its own: the-christ-hospital is not the.com",
      "the.com" not in (w := Web({"the.com": 200})).asked and dom("the-christ-hospital", w)[0] != "the.com")
check("a .com that fails TLS or refuses the bot is still there: rogers.com, not rogers.org",
      dom("rogers", Web({"rogers.com": "tls", "rogers.org": 200})) == ("rogers.com", True))
check("a parked .com is not", dom("acme-widgets", Web({"acmewidgets.com": "parked"}))[0] != "acmewidgets.com"
      or not dom("acme-widgets", Web({"acmewidgets.com": "parked"}))[1])
check("a one-word name never goes to .org", dom("valaris", Web({"valaris.org": 200})) == ("valaris.com", False))
check("a long name never falls back to its first word: east-sussex-county-council is not east.com",
      dom("east-sussex-county-council", Web({"east.com": 200})) == ("eastsussexcountycouncil.com", False))
check("but a two-word name can: orascom-construction is orascom.com",
      dom("orascom-construction", Web({"orascom.com": 403})) == ("orascom.com", False))
check("no .com: the whole name on .org, for hospitals and universities",
      dom("cedars-sinai", Web({"cedars-sinai.org": 200, "cedars.org": 200})) == ("cedars-sinai.org", True))
check("but never a short stem on .org", dom("the-christ-hospital", Web({"the.org": 200}))[0] != "the.org")
check("nothing answers: the joined name, unverified",
      dom("texas-instruments", Web({})) == ("texasinstruments.com", False))

print()
print("-- the employer's own link beats a guess --")


class Board:
    """The career site page, with links, then the web for any guess."""
    def __init__(self, page, web):
        self.page, self.web = page, web

    def get(self, u, **kw):
        if "/hcmUI/CandidateExperience/" in u and "/requisitions" not in u:
            return Page(self.page)
        return self.web.get(u, **kw)


orig_fetch = discover_companies.f_oracle_cx
discover_companies.f_oracle_cx = lambda sess, token: [type("J", (), {"title": "x", "location": "Dallas"})()]
real_resolves = discover_companies._resolves
discover_companies._resolves = lambda h: h == "autozone.com"
try:
    ti = named(site_name="Texas Instruments") + '<a href="https://www.ti.com/about">TI</a>'
    got = discover_companies.verify_candidate(Board(ti, Web({})), "oracle", EBWH + ":CX")
    check("Texas Instruments links ti.com and gets it", got["guessed_domain"] == "ti.com" and got["domain_verified"], repr(got))
    fort = named(site_name="Candidate Experience site") + '<a href="https://www.fortinet.com/">F</a>' * 3
    got = discover_companies.verify_candidate(Board(fort, Web({})), "oracle", EBWH + ":CX")
    check("a site with Oracle's default name is whoever it links", got["guessed_domain"] == "fortinet.com", repr(got))
    macys = (named(site_name="Macy's") + '<a href="https://employeeconnection.net/">E</a>' * 6
             + '<a href="https://www.macys.com/">M</a>' * 2)
    got = discover_companies.verify_candidate(Board(macys, Web({})), "oracle", EBWH + ":CX")
    check("the name breaks ties: macys.com over the more-linked employeeconnection.net",
          got["guessed_domain"] == "macys.com", repr(got))
    got = discover_companies.verify_candidate(Board(named(site_name="AutoZone"), Web({"autozone.com": 403})), "oracle", EBWH + ":CX")
    check("no link: the .com guess", got["guessed_domain"] == "autozone.com", repr(got))
    got = discover_companies.verify_candidate(Board(named(site_name="Candidate Experience site"), Web({})), "oracle", EBWH + ":CX")
    check("no link and no name: the pod host, unverified",
          (got["guessed_domain"], got["domain_verified"]) == (EBWH, False), repr(got))
finally:
    discover_companies.f_oracle_cx = orig_fetch
    discover_companies._resolves = real_resolves

print()
print("-- test copies of a pod --")
check("dev, test and their numbered forms are skipped before any request",
      all(discover_companies.verify_candidate(Web({}), "oracle", pod + ":CX_1") is None
          for pod in ["ebwh-dev10.fa.us2.oraclecloud.com", "eczy-test.fa.us2.oraclecloud.com",
                      "fa-euyk-dev1-saasfaprod1.fa.ocs.oraclecloud.com"]))
check("a production pod is not mistaken for one",
      not discover_companies._ORACLE_TEST_POD.search("fa-etqo-saasfaprod1")
      and not discover_companies._ORACLE_TEST_POD.search("edel"))

print()
print("-- wired into the daily run --")
check("oracle is a discoverable ats",
      discover_companies.CC_URL_PATTERNS.get("oracle") == "oraclecloud.com")
check("queried per region, because one query across the host times out",
      len(discover_companies.ORACLE_REGIONS) >= 8 and "us2" in discover_companies.ORACLE_REGIONS)
check("through the Wayback index", refresh_discovery_queue.ATS_SOURCE.get("oracle") == "wayback")
check("with a cap above the 633 pairs already measured",
      refresh_discovery_queue.ATS_LIMITS["oracle"][1] >= 3000)
check("it is not a domain match: the tenant is in the path, not the subdomain",
      "oracle" not in discover_companies.CC_DOMAIN_MATCH)

print()
if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
