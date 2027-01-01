import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "box"))

import reclean_company_names as rc  # noqa: E402


def test_reclean_changes_stored_workday_names_only():
    names = {"aptiv.com": "APTIV INDIA PRIVATE", "acme.com": "Acme",
             "dbs.com": "Daimler Buses Solutions", "x.com": ""}
    workday = [("aptiv.com", "aptiv:wd5:x"), ("acme.com", "acme:wd1:x"), ("dbs.com", "dbs:wd3:DBS_Careers"),
               ("x.com", "x:wd1:x"), ("missing.com", "missing:wd1:x")]
    # dbs.com is in STATIC_NAMES, which wins on apply anyway.
    assert rc.reclean(names, workday) == [("aptiv.com", "APTIV INDIA PRIVATE", "APTIV")]


if __name__ == "__main__":
    test_reclean_changes_stored_workday_names_only()
    print("all passed")
