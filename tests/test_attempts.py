"""The regression tests api/AUTO_APPLY_CONTRACT.md requires before any
client switches to api/attempts.py: concurrent reservations, a crash after
each event, duplicate reports, expiry, dispute refunds, and periods.

Against moto's in-memory DynamoDB, which applies real condition
expressions and transactions.

Needs moto (test only):    python -m pip install "moto[dynamodb]==5.1.4"
Run directly, no framework:  python tests/test_attempts.py
"""
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api"))
for k, v in {"AWS_DEFAULT_REGION": "il-central-1", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing"}.items():
    os.environ[k] = v

import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from moto import mock_aws  # noqa: E402

import apply  # noqa: E402
import attempts as at  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


def raises(fn, exc):
    try:
        fn()
        return False
    except exc:
        return True


NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)
GH = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token={}"


def job(n, url=None):
    return {"job_id": f"{n:016x}", "url": url or GH.format(1000 + n), "title": "Engineer", "company": "acme.com"}


def serializable(A):
    """DynamoDB runs each transaction atomically and in isolation; moto
    applies its items one by one, visible to other threads midway. A lock
    around each transaction restores what DynamoDB guarantees, while the
    threads still race on every read and every condition."""
    lock = threading.Lock()
    real = A.client.transact_write_items

    def tx(**kw):
        with lock:
            return real(**kw)

    A.client.transact_write_items = tx
    return A


def fresh_table():
    ddb = boto3.resource("dynamodb", region_name="il-central-1")
    name = f"t{fresh_table.n}"
    fresh_table.n += 1
    t = ddb.create_table(TableName=name, KeySchema=[{"AttributeName": "user_id", "KeyType": "HASH"},
                                                   {"AttributeName": "alert_id", "KeyType": "RANGE"}],
                         AttributeDefinitions=[{"AttributeName": "user_id", "AttributeType": "S"},
                                               {"AttributeName": "alert_id", "AttributeType": "S"}],
                         BillingMode="PAY_PER_REQUEST")
    return t, serializable(at.Attempts(t))


fresh_table.n = 0


def counts(A, user="u", month="2026-10", day="2026-10-21"):
    return A.ledger(user, at.LEDGER_MONTH + month), A.ledger(user, at.LEDGER_DAY + day)


with mock_aws():
    # Concurrent reservations for the last credit: exactly one succeeds.
    t, A = fresh_table()
    for i in range(at.PLAN_LIMITS["free"][0] - 1):
        A.reserve("u", f"pre-{i:04d}", job(i), NOW)
    results, lock = [], threading.Lock()

    def race(i):
        try:
            A.reserve("u", f"race-{i:04d}", job(100 + i), NOW)
            r = "ok"
        except at.LimitReached:
            r = "limit"
        except Exception as e:  # noqa: BLE001
            r = repr(e)
        with lock:
            results.append(r)

    threads = [threading.Thread(target=race, args=(i,)) for i in range(8)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    m, _ = counts(A)
    check("eight tabs race for the last free credit: exactly one gets it", results.count("ok") == 1 and results.count("limit") == 7,
          repr(results))
    check("and the ledger holds exactly the free limit", m["held"] == at.PLAN_LIMITS["free"][0], repr(m))

    # Concurrent reservations for one job: exactly one succeeds.
    t, A = fresh_table()
    results = []

    def same_job(i):
        try:
            A.reserve("u", f"same-{i:04d}", job(7), NOW)
            r = "ok"
        except at.JobTaken:
            r = "taken"
        except Exception as e:  # noqa: BLE001
            r = repr(e)
        with lock:
            results.append(r)

    threads = [threading.Thread(target=same_job, args=(i,)) for i in range(6)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    check("six attempts at one job at once: one gets it", results.count("ok") == 1 and results.count("taken") == 5, repr(results))
    check("and holds one credit", counts(A)[0]["held"] == 1, repr(counts(A)))
    check("the same job from a careers page counts as the same job",
          raises(lambda: A.reserve("u", "careers-0001", job(99, "https://acme.com/careers?gh_jid=1007"), NOW), at.JobTaken))

    # One board job id reserved from two addresses (Workday's autofillWithResume,
    # Breezy's /apply): two canons, one job, one attempt.
    t, A = fresh_table()
    wd = "https://acme.wd1.myworkdayjobs.com/en-US/careers/job/Remote/Engineer_R1"
    A.reserve("u", "twourl-0001", job(5, wd), NOW)
    other = job(5, wd + "/apply/autofillWithResume")
    check("the same job id from another address is refused while the first is reserved",
          raises(lambda: A.reserve("u", "twourl-0002", other, NOW), at.JobTaken))
    A.submission_started("u", "twourl-0001", NOW)
    A.settle("u", "twourl-0001", at.SUBMITTED, "", NOW)
    check("and once it was submitted", raises(lambda: A.reserve("u", "twourl-0003", other, NOW), at.JobTaken))
    A.reserve("u", "twourl-0004", job(6, wd + "6"), NOW)
    A.settle("u", "twourl-0004", at.FAILED, "form errors", NOW)
    check("a released attempt frees both locks, so another address may retry",
          A.reserve("u", "twourl-0005", job(6, wd + "6/apply"), NOW)["state"] == at.RESERVED)
    A.submission_started("u", "twourl-0005", NOW)
    A.settle("u", "twourl-0005", at.UNCONFIRMED, "no confirmation", NOW)
    A.dispute("u", "twourl-0005", NOW)
    check("and so does a disputed one", A.reserve("u", "twourl-0006", {**job(6), "company_domain": "acme.com"}, NOW)["state"] == at.RESERVED)
    check("an attempt keeps the job's company domain for the one-per-company guardrail",
          A._get("u", at.ATTEMPT + "twourl-0006").get("company_domain") == "acme.com"
          and [r.get("company_domain") for r in A.history("u", NOW) if r["attempt_id"] == "twourl-0006"] == ["acme.com"])

    # A crash after each event.
    t, A = fresh_table()
    A.reserve("u", "crash-res-01", job(1), NOW)
    A.expire("u", NOW + timedelta(minutes=29))
    check("reserved, crash: still held at 29 minutes", counts(A)[0]["held"] == 1)
    A.expire("u", NOW + timedelta(minutes=31))
    m, d = counts(A)
    check("reserved, crash: abandoned and released at 31 minutes, nothing charged", m == {"held": 0, "charged": 0, "disputes": 0}
          and d["held"] == 0, repr((m, d)))
    check("and the job can be tried again with a new attempt id",
          A.reserve("u", "crash-res-02", job(1), NOW + timedelta(minutes=32))["state"] == at.RESERVED)

    A.reserve("u", "crash-sub-01", job(2), NOW)
    A.submission_started("u", "crash-sub-01", NOW + timedelta(minutes=1))
    A.expire("u", NOW + timedelta(minutes=29))
    check("submission started, crash: still open at 29 minutes", A._get("u", at.ATTEMPT + "crash-sub-01")["state"] == at.STARTED)
    A.expire("u", NOW + timedelta(minutes=31))
    a = A._get("u", at.ATTEMPT + "crash-sub-01")
    m, _ = counts(A)
    check("submission started, crash: unconfirmed and charged once at 31 minutes", a["state"] == at.UNCONFIRMED and m["charged"] == 1,
          repr((a["state"], m)))
    check("and never retried: a new attempt for the job is refused",
          raises(lambda: A.reserve("u", "crash-sub-02", job(2), NOW + timedelta(minutes=40)), at.JobTaken))

    A.reserve("u", "crash-set-01", job(3), NOW)
    A.submission_started("u", "crash-set-01", NOW)
    A.settle("u", "crash-set-01", at.SUBMITTED, "", NOW)
    A.settle("u", "crash-set-01", at.SUBMITTED, "", NOW)  # the report retried after a lost response
    check("settled, then the report retried: still one charge", counts(A)[0]["charged"] == 2, repr(counts(A)))
    A.expire("u", NOW + timedelta(hours=2))
    check("and expiry leaves a settled attempt alone", A._get("u", at.ATTEMPT + "crash-set-01")["state"] == at.SUBMITTED)

    # Duplicate reports.
    t, A = fresh_table()
    first = A.reserve("u", "dup-000001", job(1), NOW)
    again = A.reserve("u", "dup-000001", job(1), NOW + timedelta(seconds=5))
    check("a reservation retried after a lost response: same attempt, one credit held",
          first["reserved_at"] == again["reserved_at"] and counts(A)[0]["held"] == 1, repr(counts(A)))
    check("the same attempt id for another job is refused", raises(lambda: A.reserve("u", "dup-000001", job(2), NOW), at.Conflict))
    A.submission_started("u", "dup-000001", NOW)
    check("submission start repeated: acknowledged again, nothing changes",
          A.submission_started("u", "dup-000001", NOW)["state"] == at.STARTED and counts(A)[0]["held"] == 1)
    A.settle("u", "dup-000001", at.UNCONFIRMED, "no confirmation", NOW)
    A.settle("u", "dup-000001", at.UNCONFIRMED, "no confirmation", NOW)
    check("unconfirmed reported twice: charged once", counts(A)[0]["charged"] == 1, repr(counts(A)))
    check("a different outcome after settling is refused", raises(lambda: A.settle("u", "dup-000001", at.FAILED, "", NOW), at.Conflict))
    A.settle("u", "dup-000001", at.SUBMITTED, "confirmation seen later", NOW)
    check("unconfirmed then confirmed later: still one charge", counts(A)[0]["charged"] == 1 and counts(A)[0]["held"] == 1)
    check("a failure can't follow a confirmed submission", raises(lambda: A.settle("u", "dup-000001", at.FAILED, "", NOW), at.Conflict))

    A.reserve("u", "dup-000002", job(2), NOW)
    check("a reserved attempt can't be settled as submitted without a submission start",
          raises(lambda: A.settle("u", "dup-000002", at.SUBMITTED, "", NOW), at.Conflict))
    A.settle("u", "dup-000002", at.NEEDS_INPUT, "Needs your answer: Why us?", NOW)
    A.settle("u", "dup-000002", at.NEEDS_INPUT, "Needs your answer: Why us?", NOW)
    check("a release reported twice releases once", counts(A)[0]["held"] == 1, repr(counts(A)))

    # A slow fill (2026-11-02 review): the hold runs from submission start,
    # and a failure reported after an expiry gives the credit back.
    t, A = fresh_table()
    A.reserve("u", "slow-000001", job(1), NOW)
    A.submission_started("u", "slow-000001", NOW + timedelta(minutes=29, seconds=30))
    A.expire("u", NOW + timedelta(minutes=30, seconds=5))
    check("started at 29:30, swept at 30:05: still open", A._get("u", at.ATTEMPT + "slow-000001")["state"] == at.STARTED)
    A.settle("u", "slow-000001", at.FAILED, "the site showed errors", NOW + timedelta(minutes=30, seconds=20))
    m, d = counts(A)
    check("and the failure at 30:20 releases the credit, nothing charged", m["held"] == 0 and m["charged"] == 0 and d["held"] == 0,
          repr((m, d)))
    A.reserve("u", "late-000001", job(2), NOW)
    A.submission_started("u", "late-000001", NOW)
    A.expire("u", NOW + timedelta(minutes=31))
    check("no report for 30 minutes after the start: unconfirmed and charged", counts(A)[0]["charged"] == 1)
    A.settle("u", "late-000001", at.FAILED, "the site showed errors", NOW + timedelta(minutes=40))
    A.settle("u", "late-000001", at.FAILED, "the site showed errors", NOW + timedelta(minutes=41))  # the outbox retried
    m, d = counts(A)
    check("a late failure report refunds the expired charge once", A._get("u", at.ATTEMPT + "late-000001")["state"] == at.FAILED
          and m["held"] == 0 and m["charged"] == 0 and d["held"] == 0, repr((m, d)))
    check("and the job can be tried again", A.reserve("u", "late-000002", job(2), NOW + timedelta(minutes=42))["state"] == at.RESERVED)
    # The same late report, but the human check refused the click: Needs input refunds too.
    A.reserve("u", "late-000003", job(3), NOW)
    A.submission_started("u", "late-000003", NOW)
    A.expire("u", NOW + timedelta(minutes=31))
    A.settle("u", "late-000003", at.NEEDS_INPUT, "ready to submit", NOW + timedelta(minutes=40))
    m, d = counts(A)
    # late-000002 still holds its one credit.
    check("a late human-check refusal refunds the expired charge", A._get("u", at.ATTEMPT + "late-000003")["state"] == at.NEEDS_INPUT
          and m["held"] == 1 and m["charged"] == 0 and d["held"] == 1, repr((m, d)))
    A.reserve("u", "late-000004", job(4), NOW)
    A.submission_started("u", "late-000004", NOW)
    A.settle("u", "late-000004", at.UNCONFIRMED, "no confirmation", NOW)
    check("but an unconfirmed the extension reported can't become Needs input",
          raises(lambda: A.settle("u", "late-000004", at.NEEDS_INPUT, "ready to submit", NOW), at.Conflict))

    # The site's human check refused the click after the start (extension
    # viaGeneral): nothing was sent, so the credit goes back and the job
    # waits in Needs attention for the user to send it.
    t, A = fresh_table()
    A.reserve("u", "bot-000001", job(1), NOW)
    A.submission_started("u", "bot-000001", NOW)
    refused = raises(lambda: A.settle("u", "bot-000001", at.NEEDS_INPUT, "ready to submit", NOW, []), at.Conflict)
    m, d = counts(A)
    check("a human check refused the click: released as Needs input", not refused
          and A._get("u", at.ATTEMPT + "bot-000001")["state"] == at.NEEDS_INPUT and m["held"] == 0 and m["charged"] == 0 and d["held"] == 0,
          repr((refused, m, d)))
    A.expire("u", NOW + timedelta(minutes=31))
    check("and expiry never charges it", counts(A)[0]["charged"] == 0 and A._get("u", at.ATTEMPT + "bot-000001")["state"] == at.NEEDS_INPUT)
    check("it shows in Needs attention, ready to submit", [n.get("ready") for n in A.needs("u")] == [True], repr(A.needs("u")))
    # The extension sends its own wording (match.js reasonText), not the code.
    t, A = fresh_table()
    A.reserve("u", "bot-000002", job(2), NOW)
    A.settle("u", "bot-000002", at.NEEDS_INPUT, "Ready. Open the form and submit it yourself.", NOW, [])
    A.reserve("u", "opt-000001", job(3), NOW)
    A.settle("u", "opt-000001", at.NEEDS_INPUT, "This employer asks not to receive automated applications.", NOW, [])
    needs = {n["attempt_id"]: n for n in A.needs("u")}
    check("today's ready wording is ready to submit too", needs["bot-000002"].get("ready") is True and "opt_out" not in needs["bot-000002"], repr(needs))
    check("a run held for an employer opt-out shows in Needs attention as one, with no questions",
          needs["opt-000001"].get("opt_out") is True and needs["opt-000001"]["questions"] == [] and counts(A)[0]["held"] == 0, repr(needs))

    # Expiry and submission start.
    t, A = fresh_table()
    A.reserve("u", "exp-000001", job(1), NOW)
    check("submission start at 29 minutes is acknowledged",
          A.submission_started("u", "exp-000001", NOW + timedelta(minutes=29))["state"] == at.STARTED)
    A.reserve("u", "exp-000002", job(2), NOW)
    check("submission start at 31 minutes is refused: the extension must not submit",
          raises(lambda: A.submission_started("u", "exp-000002", NOW + timedelta(minutes=31)), at.Expired))
    check("and that attempt is abandoned and released", A._get("u", at.ATTEMPT + "exp-000002")["state"] == at.ABANDONED
          and counts(A)[0]["held"] == 1, repr(counts(A)))
    A.reserve("u", "exp-000003", job(3), NOW)
    check("an attempt started at 29 minutes keeps a fresh hold from its start, so it is still open at 31",
          A._get("u", at.ATTEMPT + "exp-000001")["state"] == at.STARTED)
    A.reserve("v", "exp-000003", job(3), NOW)  # another user, who never calls in again
    n = A.sweep(NOW + timedelta(minutes=45))
    check("the periodic sweep settles expired attempts of users who never call in", n == 2
          and A._get("u", at.ATTEMPT + "exp-000003")["state"] == at.ABANDONED
          and A._get("v", at.ATTEMPT + "exp-000003")["state"] == at.ABANDONED, repr(n))

    # Disputes.
    t, A = fresh_table()
    for i in range(7):
        A.reserve("u", f"dis-{i:06d}", job(i), NOW)
        A.submission_started("u", f"dis-{i:06d}", NOW)
        A.settle("u", f"dis-{i:06d}", at.UNCONFIRMED, "no confirmation", NOW)
    check("seven unconfirmed: seven charged", counts(A)[0]["charged"] == 7)
    A.dispute("u", "dis-000000", NOW + timedelta(days=1))
    m, d = counts(A)
    check("a dispute refunds at once", m["charged"] == 6 and m["held"] == 6 and m["disputes"] == 1 and d["charged"] == 6, repr((m, d)))
    a = A._get("u", at.ATTEMPT + "dis-000000")
    check("and keeps the attempt and its audit trail", a["state"] == at.DISPUTED
          and [e["event"] for e in a["audit"]] == ["reserved", "submission_started", "unconfirmed", "disputed_refunded"], repr(a["audit"]))
    A.dispute("u", "dis-000000", NOW + timedelta(days=1))
    check("disputing it again refunds nothing", counts(A)[0]["charged"] == 6 and counts(A)[0]["disputes"] == 1, repr(counts(A)))
    for i in range(1, 5):
        A.dispute("u", f"dis-{i:06d}", NOW + timedelta(days=1))
    check("the sixth dispute request in the period is refused",
          raises(lambda: A.dispute("u", "dis-000005", NOW + timedelta(days=1)), at.NotDisputable) and counts(A)[0]["charged"] == 2,
          repr(counts(A)))
    check("a dispute after 14 days is refused", raises(lambda: A.dispute("u", "dis-000006", NOW + timedelta(days=15)), at.NotDisputable))
    A.reserve("u", "dis-confirmd", job(50), NOW)
    A.submission_started("u", "dis-confirmd", NOW)
    A.settle("u", "dis-confirmd", at.SUBMITTED, "", NOW)
    check("a confirmed submission can't be disputed", raises(lambda: A.dispute("u", "dis-confirmd", NOW), at.NotDisputable))
    check("a disputed job can be queued again by the user, as a new attempt",
          A.reserve("u", "dis-retry-01", job(0), NOW + timedelta(days=2))["state"] == at.RESERVED)

    # Periods and time zones.
    t, A = fresh_table()
    late = datetime(2026, 10, 31, 21, 50, tzinfo=timezone.utc)  # 23:50 in Jerusalem
    A.reserve("u", "per-000001", job(1), late, tz="Asia/Jerusalem")
    A.submission_started("u", "per-000001", late)
    A.settle("u", "per-000001", at.SUBMITTED, "", datetime(2026, 11, 1, 1, 0, tzinfo=timezone.utc))
    check("a settle delayed past midnight charges the month it was reserved in",
          A.ledger("u", at.LEDGER_MONTH + "2026-10")["charged"] == 1 and A.ledger("u", at.LEDGER_MONTH + "2026-11")["charged"] == 0)
    check("in the user's time zone, not UTC", A._get("u", at.ATTEMPT + "per-000001")["day"] == "2026-10-31")
    A.reserve("u", "per-000002", job(2), late, tz="America/New_York")
    check("a time zone change applies to new attempts only", A._get("u", at.ATTEMPT + "per-000002")["day"] == "2026-10-31"
          and A._get("u", at.ATTEMPT + "per-000001")["tz"] == "Asia/Jerusalem")
    check("an unknown time zone falls back to UTC", at.periods(late, "Mars/Base") == ("2026-10", "2026-10-31"))

    # Limits: Pro per day, and the user's own daily maximum on any plan.
    t, A = fresh_table()
    t.put_item(Item={"user_id": "u", "alert_id": apply.PLAN_ROW, "plan": "pro", "status": "active"})
    for i in range(50):
        A.reserve("u", f"pro-{i:06d}", job(i), NOW)
    check("Pro stops at 50 a day", raises(lambda: A.reserve("u", "pro-x00051", job(51), NOW), at.LimitReached))
    check("and starts again the next day", A.reserve("u", "pro-x00052", job(52), NOW + timedelta(days=1))["state"] == at.RESERVED)
    t, A = fresh_table()
    apply.put_profile(t, "u", {"settings": {"guardrails": {"daily_limit": 3}}})
    for i in range(3):
        A.reserve("u", f"own-{i:06d}", job(i), NOW)
    check("the user's own daily maximum holds on the free plan too", raises(lambda: A.reserve("u", "own-x00004", job(4), NOW), at.LimitReached))
    s = A.summary("u", NOW)
    check("the summary shows what's held and what's left", s["in_progress"] == 3 and s["remaining"] == 0 and s["used"] == 0
          and s["daily_max"] == 3 and s["plan"] == "free" and s["period"] == "month", repr(s))

    # One application per company: an automatic run's reservation is refused
    # while an earlier one to that company is inside one_per_company_days.
    t, A = fresh_table()
    apply.put_profile(t, "u", {"settings": {"guardrails": {"one_per_company_days": 30}}})
    first = {**job(1), "company_domain": "acme.com", "auto": True}
    A.reserve("u", "co-0000001", first, NOW)
    A.submission_started("u", "co-0000001", NOW)
    A.settle("u", "co-0000001", "submitted", now=NOW)
    check("an automatic run skips a company applied to within the window",
          raises(lambda: A.reserve("u", "co-0000002", {**job(2), "company_domain": "acme.com", "auto": True}, NOW + timedelta(days=5)),
                 at.CompanyRecent))
    check("the user's own Submit is not held back",
          A.reserve("u", "co-0000003", {**job(3), "company_domain": "acme.com"}, NOW + timedelta(days=5))["state"] == at.RESERVED)
    check("another company goes ahead",
          A.reserve("u", "co-0000004", {**job(4), "company_domain": "other.com", "auto": True}, NOW + timedelta(days=5))["state"] == at.RESERVED)
    check("and the same company again after the window",
          A.reserve("u", "co-0000005", {**job(5), "company_domain": "acme.com", "auto": True}, NOW + timedelta(days=31))["state"] == at.RESERVED)

    # Filled today: every job the extension filled in, sent or not, each once.
    t, A = fresh_table()
    A.filled("u", "fil-000001", job(1), NOW)
    A.filled("u", "fil-000002", job(1), NOW)          # the same form filled twice
    A.reserve("u", "fil-000003", job(1), NOW)         # then sent from the card
    A.submission_started("u", "fil-000003", NOW)
    A.settle("u", "fil-000003", at.SUBMITTED, None, NOW)
    A.reserve("u", "fil-000004", job(2), NOW)
    A.settle("u", "fil-000004", "failed", "form errors", NOW)
    A.filled("u", "fil-000005", job(3), NOW - timedelta(days=1))
    s = A.summary("u", NOW)
    check("filled today counts each job once, sent or not, and not a failed one or yesterday's",
          s["filled_today"] == 1 and s["applied_today"] == 1, repr(s))
    A.filled("u", "fil-000006", job(4), NOW)
    check("a fill the user sends themselves counts too", A.summary("u", NOW)["filled_today"] == 2)

    # Why Full automatic held a fill: a short code on the Filled record, optional for old clients.
    t, A = fresh_table()
    a = A.filled("u", "hld-000001", {**job(1), "hold": "no_submit_button"}, NOW)
    row = t.get_item(Key={"user_id": "u", "alert_id": at.ATTEMPT + "hld-000001"})["Item"]
    check("the hold reason is stored on the Filled record", row.get("hold") == "no_submit_button" and a.get("hold") == "no_submit_button", repr(row))
    A.filled("u", "hld-000002", job(2), NOW)
    row = t.get_item(Key={"user_id": "u", "alert_id": at.ATTEMPT + "hld-000002"})["Item"]
    check("an old client's fill, with no hold, is stored as before", "hold" not in row, repr(row))
    A.filled("u", "hld-000003", {**job(3), "hold": "<script>" + "x" * 100}, NOW)
    row = t.get_item(Key={"user_id": "u", "alert_id": at.ATTEMPT + "hld-000003"})["Item"]
    check("a hold that isn't a short code is dropped, the fill still recorded", "hold" not in row and row["state"] == at.FILLED, repr(row))

    # A fill the user then sent with the site's button, seen by the extension.
    t, A = fresh_table()
    A.filled("u", "snt-000001", job(5), NOW)
    a = A.sent("u", "snt-000001", "request", NOW)
    again = A.sent("u", "snt-000001", "page", NOW)
    row = next(r for r in A.history("u", NOW) if r["attempt_id"] == "snt-000001")
    s = A.summary("u", NOW)
    check("a sent fill shows as sent (never submitted: nothing confirmed it), costs nothing and reports the same twice",
          a["state"] == at.SENT and again["state"] == at.SENT and row["status"] == "sent" and not row["disputable"]
          and s["used"] == 0 and s["in_progress"] == 0 and s["filled_today"] == 1, repr((a, row, s)))
    check("and the job can't be applied to again", raises(lambda: A.reserve("u", "snt-000002", job(5), NOW), at.JobTaken))
    A.reserve("u", "snt-000003", job(6), NOW)                     # a run holds the job
    A.filled("u", "snt-000004", job(6), NOW)
    check("a send still counts while another attempt holds the job", A.sent("u", "snt-000004", "page", NOW)["state"] == at.SENT)
    A.reserve("u", "snt-000005", job(7), NOW)
    check("only a filled attempt can be marked sent", raises(lambda: A.sent("u", "snt-000005", "page", NOW), at.Conflict))
    check("an unknown attempt is not found", raises(lambda: A.sent("u", "snt-xxxxxx", "page", NOW), at.NotFound))

    # Applications submitted through the old path are respected.
    t, A = fresh_table()
    t.put_item(Item={"user_id": "u", "alert_id": apply.APPLIED + job(9)["job_id"], "job_id": job(9)["job_id"], "url": job(9)["url"],
                     "status": "submitted", "at": NOW.isoformat()})
    check("a job submitted through the old claim path can't be reserved", raises(lambda: A.reserve("u", "old-000001", job(9), NOW), at.JobTaken))

    # A clash with another transaction is tried again; it isn't a refusal.
    t, A = fresh_table()
    real, clashes = A.client.transact_write_items, [2]

    def clashing(**kw):
        if clashes[0]:
            clashes[0] -= 1
            raise ClientError({"Error": {"Code": "TransactionCanceledException"},
                               "CancellationReasons": [{"Code": "TransactionConflict"}] + [{"Code": "None"}] * (len(kw["TransactItems"]) - 1)},
                              "TransactWriteItems")
        return real(**kw)

    A.client.transact_write_items = clashing
    check("a reservation that clashes twice still goes through", A.reserve("u", "tc-0000001", job(1), NOW)["state"] == at.RESERVED
          and counts(A)[0]["held"] == 1)
    clashes[0] = 3
    check("three clashes in a row fail instead of reading as a limit", raises(lambda: A.reserve("u", "tc-0000002", job(2), NOW), RuntimeError))

print()
if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
