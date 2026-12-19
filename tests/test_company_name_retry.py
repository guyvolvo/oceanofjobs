"""Bad stored names get asked again and never reach the board (#117, #118, #124).

Run directly, no framework:  python tests/test_company_name_retry.py
"""

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "box"))

import resolve_company_names as r  # noqa: E402
import apply_company_names as acn  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


tmp = Path(tempfile.mkdtemp())

# A resolver run where every board fails: posthog.com holds "Jobs" from
# before GENERIC_NAMES caught it, named.com holds a real name.
known = tmp / "known.json"
out = tmp / "names.json"
known.write_text(json.dumps([{"domain": "posthog.com", "ats": "ashby", "token": "posthog"},
                             {"domain": "named.com", "ats": "ashby", "token": "named"}]), encoding="utf-8")
out.write_text(json.dumps({"posthog.com": "Jobs", "named.com": "Named"}), encoding="utf-8")
asked = []


def failing(entry, sess):
    asked.append(entry["domain"])
    return entry["domain"], None, None


r.resolve_one = failing
os.environ["DATA_PATH"] = str(tmp / "no.db")
sys.argv = ["resolve_company_names.py", "--known", str(known), "--out", str(out), "--ats", "ashby"]
r.main()
names = json.loads(out.read_text(encoding="utf-8"))
tried = json.loads((tmp / r.TRIED_FILE).read_text(encoding="utf-8"))
check("due() asks again a company stored as a generic name", "posthog.com" in asked, repr(asked))
check("and leaves a real stored name alone", "named.com" not in asked, repr(asked))
check("a failed retry of a generic name writes \"\" and stamps the try",
      names.get("posthog.com") == "" and "posthog.com" in tried, repr((names.get("posthog.com"), tried)))
check("a real name is kept", names.get("named.com") == "Named", repr(names.get("named.com")))

# The apply step: a generic name in the file clears the row instead of
# being written, but a static name that happens to be generic still wins.
acn.DB = tmp / "jobs.db"
(tmp / acn.NAMES_KEY).write_text(json.dumps({
    "morrisonexpress.com": "Sign in to your account", "lucastree.com": " OneLogin",
    "microsoft.com": "Microsoft", "okta.com": "Okta", "acme.com": "Acme",
    "ag.ai": "Avathon Government", "mastercard.com": "Peru: Mastercard Peru"}), encoding="utf-8")
applied = acn.load_names("")
check("apply turns a generic name into \"\" (clears the row)",
      applied["morrisonexpress.com"] == "" and applied["lucastree.com"] == "", repr(applied["lucastree.com"]))
check("apply keeps static names that are also generic words",
      applied["microsoft.com"] == "Microsoft" and applied["okta.com"] == "Okta")
check("apply keeps an ordinary name", applied["acme.com"] == "Acme")
for domain, want in [("ag.ai", "Airbus"), ("manulife.ai", "Manulife"),
                     ("sonyglobal.myworkdayjobs.com", "Sony"), ("mastercard.com", "Mastercard")]:
    check(f"{domain} applies as {want}", applied.get(domain) == want, repr(applied.get(domain)))

# A country in front of a Workday hiring organization comes off; any
# other word before a colon stays.
for raw, want in [("Peru: Mastercard Peru", "Mastercard Peru"),
                  ("United Kingdom: Acme Ltd", "Acme"),
                  ("Lifeworks: Autism Services", "Lifeworks: Autism Services"),
                  ("Peruvian Foods", "Peruvian Foods")]:
    got = r._clean_org(raw)
    check(f"_clean_org({raw!r}) -> {want!r}", got == want, repr(got))

print()
if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
