"""Step 1 of the attempts migration: the /api/me/apply/attempts routes and
the expiry sweep, against the acceptance criteria. Ownership, idempotency,
submit authorization, the sweep under repeats, overlap and partial
failure, the old claim and result routes unchanged, and logs without
user data.

Needs moto (test only):    python -m pip install "moto[dynamodb]==5.1.4"
Run directly, no framework:  python tests/test_attempt_routes.py
"""
import contextlib
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api"))
for k, v in {"ALERTS_TABLE": "routes-test", "DATA_BUCKET": "test-bucket", "DATA_KEY": "jobs.db", "AWS_DEFAULT_REGION": "il-central-1",
             "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing"}.items():
    os.environ[k] = v

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


GH = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token={}"


def job(n):
    return {"job_id": f"{n:016x}", "url": GH.format(5000 + n), "title": "Engineer", "company": "acme.com"}


with mock_aws():
    ddb = boto3.resource("dynamodb", region_name="il-central-1")
    table = ddb.create_table(TableName="routes-test", KeySchema=[{"AttributeName": "user_id", "KeyType": "HASH"},
                                                                {"AttributeName": "alert_id", "KeyType": "RANGE"}],
                             AttributeDefinitions=[{"AttributeName": "user_id", "AttributeType": "S"},
                                                   {"AttributeName": "alert_id", "AttributeType": "S"}],
                             BillingMode="PAY_PER_REQUEST")
    import attempts  # noqa: E402
    import handler  # noqa: E402
    handler._alerts_table = table
    A = attempts.Attempts(table)

    def call(user, method, sub, body=None):
        resp = handler.route_apply(user, method, sub, {"body": json.dumps(body or {})}, {})
        return resp["statusCode"], json.loads(resp["body"] or "null")

    def rows(user, prefix):
        return [i for i in table.scan()["Items"] if i["user_id"] == user and i["alert_id"].startswith(prefix)]

    # 0. Saved answers: the extension never gets another company's "why us".
    import apply  # noqa: E402
    route_get_profile = handler.route_get_profile
    handler.route_get_profile = lambda user_id: {"profile": {}}
    apply.put_profile(table, "zoe", {"answers": [{"question": "Why do you want to work here?", "answer": "Riskified's fraud work."},
                                                 {"question": "Notice period?", "answer": "30 days"}]})

    def profile_as(token_use):
        event = {"requestContext": {"authorizer": {"jwt": {"claims": {"sub": "zoe", "token_use": token_use}}}}}
        return json.loads(handler.route_apply("zoe", "GET", "profile", event, {})["body"])["profile"]["answers"]
    check("an extension token gets general answers only, not an old answer that names a company",
          [a["question"] for a in profile_as("ooj")] == ["Notice period?"], repr(profile_as("ooj")))
    check("a signed-in session sees every answer, so it can remove them",
          [a["question"] for a in profile_as("id")] == ["Why do you want to work here?", "Notice period?"])

    # The setup guide: shown until finished or skipped, kept when the profile is saved, back on request.
    onboarded = lambda: json.loads(handler.route_apply("zoe", "GET", "profile", {}, {})["body"])["onboarded"]  # noqa: E731
    check("a new user sees the setup guide", onboarded() is False)
    s, _ = call("zoe", "POST", "onboarded", {"choice": "balance"})
    check("finishing it records the choice and hides it", s == 204 and onboarded() is True
          and table.get_item(Key={"user_id": "zoe", "alert_id": apply.ONBOARDED_ROW})["Item"]["choice"] == "balance")
    apply.put_profile(table, "zoe", {"settings": {"mode": "queue"}})
    check("saving the profile doesn't bring it back", onboarded() is True)
    call("zoe", "POST", "onboarded", {"choice": "whatever"})
    check("an unknown choice is recorded as skipped", table.get_item(Key={"user_id": "zoe", "alert_id": apply.ONBOARDED_ROW})["Item"]["choice"] == "skipped")
    s, _ = call("zoe", "DELETE", "onboarded")
    check("Run setup again shows it once more", s == 204 and onboarded() is False)
    call("zoe", "POST", "onboarded", {})
    call("zoe", "DELETE", "")
    check("deleting auto apply data takes the record too", not table.get_item(Key={"user_id": "zoe", "alert_id": apply.ONBOARDED_ROW}).get("Item"))
    s, _ = call("zoe", "POST", "answers", {"question": "Why do you want to work here?", "answer": "Monday's product.", "job_id": f"{7:016x}"})
    check("answering it for one job keeps it for that job", s == 204 and {"question": "Why do you want to work here?",
          "answer": "Monday's product.", "job_id": f"{7:016x}", "source": "user", "approval": "approved"} in profile_as("ooj"), repr(profile_as("ooj")))
    handler.route_get_profile = route_get_profile

    # 1. Ownership: another user's attempt reads as not found, for every operation.
    s, b = call("alice", "POST", "attempts", {"attempt_id": "alice-0001", **job(1)})
    check("a user reserves an attempt", s == 200 and b["attempt"]["state"] == "reserved", repr((s, b)))
    for method, sub in (("GET", "attempts/alice-0001"), ("POST", "attempts/alice-0001/submission-started"),
                        ("POST", "attempts/alice-0001/settle"), ("POST", "attempts/alice-0001/dispute")):
        s, b = call("mallory", method, sub, {"outcome": "failed"})
        check(f"another user gets not found: {method} {sub.split('/')[-1]}", s == 404 and b["code"] == "not_found", repr((s, b)))
    check("and alice's attempt is untouched", A._get("alice", attempts.ATTEMPT + "alice-0001")["state"] == "reserved")
    s, b = call("mallory", "POST", "attempts", {"attempt_id": "alice-0001", **job(1)})
    check("reusing alice's attempt id makes mallory's own attempt, not alice's", s == 200 and rows("mallory", attempts.ATTEMPT)
          and A.ledger("alice", attempts.LEDGER_MONTH + attempts.periods(datetime.now(timezone.utc), None)[0])["held"] == 1, repr((s, b)))

    # 2. Idempotency through the routes.
    s1, b1 = call("bob", "POST", "attempts", {"attempt_id": "bob-00001", **job(2)})
    s2, b2 = call("bob", "POST", "attempts", {"attempt_id": "bob-00001", **job(2)})
    month = attempts.periods(datetime.now(timezone.utc), None)[0]
    check("a repeated reserve returns the same attempt and holds one credit", b1 == b2
          and A.ledger("bob", attempts.LEDGER_MONTH + month)["held"] == 1, repr((b1, b2)))
    s, b = call("bob", "POST", "attempts", {"attempt_id": "bob-00001", **job(3)})
    check("the same id for another job is a conflict", s == 409 and b["code"] == "conflict" and b["retryable"] is False, repr((s, b)))
    s1, b1 = call("bob", "POST", "attempts/bob-00001/submission-started")
    s2, b2 = call("bob", "POST", "attempts/bob-00001/submission-started")
    check("a repeated submission start is acknowledged the same way", s1 == s2 == 200 and b1["submit"] is True and b2["submit"] is True)
    for _ in range(2):
        s, b = call("bob", "POST", "attempts/bob-00001/settle", {"outcome": "unconfirmed", "reason": "no confirmation"})
    check("a repeated settle charges once", s == 200 and A.ledger("bob", attempts.LEDGER_MONTH + month)["charged"] == 1)
    for _ in range(2):
        s, b = call("bob", "POST", "attempts/bob-00001/dispute")
    led = A.ledger("bob", attempts.LEDGER_MONTH + month)
    check("a repeated dispute refunds once and counts once", s == 200 and b["attempt"]["state"] == "not_sent_disputed"
          and led == {"held": 0, "charged": 0, "disputes": 1}, repr(led))

    # 3. Submit authorization.
    s, b = call("carol", "POST", "attempts", {"attempt_id": "carol-0001", **job(4)})
    table.update_item(Key={"user_id": "carol", "alert_id": attempts.ATTEMPT + "carol-0001"},
                      UpdateExpression="SET expires_at = :t", ExpressionAttributeValues={":t": "2000-01-01T00:00:00+00:00"})
    s, b = call("carol", "POST", "attempts/carol-0001/submission-started")
    check("an expired reservation is refused submission: 410 expired, not retryable",
          s == 410 and b["code"] == "expired" and b["retryable"] is False and "submit" not in b, repr((s, b)))
    check("and it is settled abandoned, releasing the credit", A._get("carol", attempts.ATTEMPT + "carol-0001")["state"] == "abandoned")
    s, b = call("carol", "POST", "attempts/carol-0001/submission-started")
    check("asking again is refused as not eligible", s == 409 and b["code"] == "not_eligible", repr((s, b)))
    call("carol", "POST", "attempts", {"attempt_id": "carol-0002", **job(5)})
    call("carol", "POST", "attempts/carol-0002/settle", {"outcome": "needs_input", "reason": "Needs your answer: Why us?"})
    s, b = call("carol", "POST", "attempts/carol-0002/submission-started")
    check("a settled attempt is refused submission", s == 409 and b["code"] == "not_eligible", repr((s, b)))
    s, b = call("carol", "POST", "attempts/nope-00001/submission-started")
    check("an unknown attempt is refused submission", s == 404 and b["code"] == "not_found")
    s, b = call("carol", "POST", "attempts/carol-0002/dispute")
    check("a dispute of a released attempt is refused, and uses no allowance", s == 409 and b["code"] == "not_disputable"
          and A.ledger("carol", attempts.LEDGER_MONTH + month)["disputes"] == 0, repr((s, b)))

    # A transient failure is retryable, distinct from an expired reservation.
    real = attempts.Attempts.reserve

    def boom(self, *a, **k):
        raise RuntimeError("throttled")

    attempts.Attempts.reserve = boom
    s, b = call("dave", "POST", "attempts", {"attempt_id": "dave-00001", **job(6)})
    attempts.Attempts.reserve = real
    check("a server-side failure is 503, retryable", s == 503 and b["code"] == "unavailable" and b["retryable"] is True, repr((s, b)))
    s, b = call("dave", "POST", "attempts", {"attempt_id": "dave-00001", **job(6)})
    check("and repeating the same request then succeeds once", s == 200 and len(rows("dave", attempts.ATTEMPT)) == 1)

    # 6. Logs: no raw user id, no reasons.
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        call("erin@example.com", "POST", "attempts/x-000000001/settle", {"outcome": "failed", "reason": "Needs your answer: secret"})
    logged = out.getvalue()
    check("a refusal is logged with the code", "code=not_found" in logged and "op=settle" in logged, logged)
    check("without the user's id, email or the reason", "erin" not in logged and "secret" not in logged, logged)

    # 4. The sweep: repeated, overlapping, partial failure.
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    for u in ("s1", "s2", "s3"):
        call(u, "POST", "attempts", {"attempt_id": f"{u}-sweep-01", **job(10)})
        call(u, "POST", f"attempts/{u}-sweep-01/submission-started")
        table.update_item(Key={"user_id": u, "alert_id": attempts.ATTEMPT + f"{u}-sweep-01"},
                          UpdateExpression="SET expires_at = :t", ExpressionAttributeValues={":t": past})
    real_settle = attempts.Attempts._settle
    calls = {"n": 0}

    def flaky(self, user_id, *a, **k):
        if user_id == "s2" and calls["n"] == 0:
            calls["n"] += 1
            raise RuntimeError("throttled")
        return real_settle(self, user_id, *a, **k)

    attempts.Attempts._settle = flaky
    with contextlib.redirect_stdout(io.StringIO()) as quiet:
        first = A.sweep()
    attempts.Attempts._settle = real_settle
    states = {u: A._get(u, attempts.ATTEMPT + f"{u}-sweep-01")["state"] for u in ("s1", "s2", "s3")}
    check("a sweep with one user's failure still settles the others", first == 2 and states["s1"] == states["s3"] == "unconfirmed"
          and states["s2"] == "submission_started", repr((first, states)))
    check("and logs the failure", "expire_failed" in quiet.getvalue(), quiet.getvalue())
    second = A.sweep()
    check("the next run settles what the failed one left", second == 1
          and A._get("s2", attempts.ATTEMPT + "s2-sweep-01")["state"] == "unconfirmed", repr(second))
    check("a repeated run finds nothing to do", A.sweep() == 0)
    for u in ("o1", "o2", "o3", "o4"):
        call(u, "POST", "attempts", {"attempt_id": f"{u}-sweep-01", **job(11)})
        table.update_item(Key={"user_id": u, "alert_id": attempts.ATTEMPT + f"{u}-sweep-01"},
                          UpdateExpression="SET expires_at = :t", ExpressionAttributeValues={":t": past})
    # Two overlapping runs, interleaved the worst way: the first reads the
    # expired attempts, the second settles them all, then the first goes on
    # with what it read. (moto applies a transaction's items without
    # isolation between threads, which DynamoDB never does, so this is
    # played out in order rather than with threads.)
    stale = {u: A._attempts(u) for u in ("o1", "o2", "o3", "o4")}
    second_run = A.sweep()
    real_attempts = attempts.Attempts._attempts
    attempts.Attempts._attempts = lambda self, user_id: stale[user_id]
    with contextlib.redirect_stdout(io.StringIO()) as quiet:
        first_run = sum(A.expire(u) for u in ("o1", "o2", "o3", "o4"))
    attempts.Attempts._attempts = real_attempts
    held = [A.ledger(u, attempts.LEDGER_MONTH + month)["held"] for u in ("o1", "o2", "o3", "o4")]
    done = [A._get(u, attempts.ATTEMPT + f"{u}-sweep-01")["state"] for u in ("o1", "o2", "o3", "o4")]
    check("an overlapping run settles every expired reservation once", second_run == 4 and done == ["abandoned"] * 4, repr((second_run, done)))
    check("and the stale run releases nothing again", first_run == 0 and held == [0, 0, 0, 0] and "failed" not in quiet.getvalue(),
          repr((first_run, held, quiet.getvalue())))

    # 5. /claim is retired (no calls since extension 1.9, 2026-11-02); a row it
    # wrote still settles through /result and counts in usage.
    s, _ = call("frank", "POST", "claim", {"job_id": job(20)["job_id"], "url": job(20)["url"], "company": "acme.com"})
    check("the retired claim route answers 404", s == 404, repr(s))
    table.put_item(Item={"user_id": "frank", "alert_id": apply.APPLIED + job(20)["job_id"], "job_id": job(20)["job_id"],
                         "url": job(20)["url"], "status": "claimed", "reason": "", "at": datetime.now(timezone.utc).isoformat()})
    s, _ = call("frank", "POST", "result", {"job_id": job(20)["job_id"], "status": "submitted"})
    s2, b2 = call("frank", "GET", "usage")
    check("the old result and usage still work", s == 204 and b2["used"] == 1, repr((s, b2)))
    check("and the old flow creates no attempts, ledgers or job locks",
          not rows("frank", attempts.ATTEMPT) and not rows("frank", "#ledger#") and not rows("frank", attempts.JOBLOCK))
    s, b = call("frank", "POST", "attempts", {"attempt_id": "frank-0001", **job(20)})
    check("a job submitted the old way can't be reserved the new way", s == 409 and b["code"] == "job_taken", repr((s, b)))

    # The shared summary, needs, Filled entries, one History and queue order.
    ok_ = call("gina", "POST", "attempts", {"attempt_id": "gina-00001", **job(30)})[0]
    call("gina", "POST", "attempts/gina-00001/submission-started")
    call("gina", "POST", "attempts/gina-00001/settle", {"outcome": "submitted"})
    call("gina", "POST", "attempts", {"attempt_id": "gina-00002", **job(31)})
    call("gina", "POST", "attempts/gina-00002/submission-started")
    call("gina", "POST", "attempts/gina-00002/settle", {"outcome": "unconfirmed", "reason": "no confirmation"})
    call("gina", "POST", "attempts", {"attempt_id": "gina-00003", **job(32)})
    call("gina", "POST", "attempts/gina-00003/settle", {"outcome": "needs_input", "reason": "Needs your answer: Why us?; Notice period?",
                                                         "questions": ["Why us?", "Notice period?"]})
    call("gina", "POST", "attempts", {"attempt_id": "gina-00004", **job(33)})  # still in progress
    s1, b1 = call("gina", "POST", "filled", {"attempt_id": "gina-00005", **job(34)})
    s2, b2 = call("gina", "POST", "filled", {"attempt_id": "gina-00005", **job(34)})
    check("a Filled entry is recorded, and recording it again changes nothing", s1 == s2 == 200 and b1 == b2 and b1["attempt"]["state"] == "filled")
    call("sender", "POST", "filled", {"attempt_id": "sender-0001", **job(34)})
    s, b = call("sender", "POST", "attempts/sender-0001/sent", {"how": "request"})
    s2, b2 = call("bob", "POST", "attempts/sender-0001/sent", {"how": "request"})
    check("the user's own send of a filled form is recorded, and not by another user", s == 200 and b["attempt"]["state"] == "sent"
          and s2 == 404, repr((s, b, s2)))
    table.put_item(Item={"user_id": "gina", "alert_id": apply.APPLIED + job(35)["job_id"], "job_id": job(35)["job_id"],
                         "url": job(35)["url"], "status": "submitted", "reason": "", "at": datetime.now(timezone.utc).isoformat()})  # one through the old path
    s, summ = call("gina", "GET", "summary")
    check("the summary counts submitted and unconfirmed as used, across both paths", s == 200 and summ["used"] == 3, repr(summ))
    check("and the open attempt as in progress, with the rest left", summ["in_progress"] == 1 and summ["remaining"] == handler.apply.LIMITS["free"][1] - 4, repr(summ))
    check("Filled costs nothing", summ["used"] + summ["in_progress"] + summ["remaining"] == handler.apply.LIMITS["free"][1])
    check("unconfirmed, needs and disputes are counted", summ["unconfirmed"] == 1 and summ["needs_input"] == 1 and summ["disputes_left"] == 5, repr(summ))
    s, use = call("gina", "GET", "usage")
    check("the old usage route gives the same numbers", use == {"plan": "free", "period": "month", "limit": handler.apply.LIMITS["free"][1], "used": 4, "remaining": handler.apply.LIMITS["free"][1] - 4}, repr(use))
    s, nd = call("gina", "GET", "needs")
    check("needs list the job and its questions", s == 200 and nd["needs"][0]["questions"] == ["Why us?", "Notice period?"]
          and nd["needs"][0]["job_id"] == job(32)["job_id"], repr(nd))
    table.put_item(Item={"user_id": "gina", "alert_id": "#queue#" + job(32)["job_id"], "job_id": job(32)["job_id"], "added_at": "2026-10-21T00:00:00+00:00"})
    check("once the job is queued again it no longer needs attention", call("gina", "GET", "needs")[1]["needs"] == [])
    s, hist = call("gina", "GET", "history")
    by = {r["job_id"]: r for r in hist["applied"]}
    check("History keeps every status distinct", [by[job(n)["job_id"]]["status"] for n in (30, 31, 32, 33, 34, 35)]
          == ["submitted", "unconfirmed", "needs_input", "in_progress", "filled", "submitted"], repr([r["status"] for r in hist["applied"]]))
    check("only the unconfirmed one is disputable", [r["job_id"] for r in hist["applied"] if r.get("disputable")] == [job(31)["job_id"]])
    for n in (40, 41, 42):
        table.put_item(Item={"user_id": "gina", "alert_id": "#queue#" + job(n)["job_id"], "job_id": job(n)["job_id"],
                             "added_at": f"2026-10-21T00:00:0{n - 40}+00:00"})
    s, _ = call("gina", "POST", "queue-order", {"job_ids": [job(42)["job_id"], job(40)["job_id"], job(41)["job_id"], job(32)["job_id"], "ffffffffffffffff"]})
    check("the queue keeps the order the user set, and ignores ids not in it", s == 204 and [r["job_id"] for r in handler.apply.queue(table, "gina")]
          == [job(42)["job_id"], job(40)["job_id"], job(41)["job_id"], job(32)["job_id"]] and not rows("gina", "#queue#ffffffffffffffff"))

    # A site's human check: filled, then handed to the user to send.
    call("ivy", "POST", "attempts", {"attempt_id": "ivy-000001", **job(50)})
    s, _ = call("ivy", "POST", "attempts/ivy-000001/settle", {"outcome": "needs_input",
        "reason": "Ready to submit. This site checks that a person sends the form, so open it and press Submit yourself.", "questions": []})
    nd = call("ivy", "GET", "needs")[1]["needs"]
    check("a job held back by a human check is listed as ready to submit, with no questions",
          s == 200 and len(nd) == 1 and nd[0].get("ready") is True and nd[0]["questions"] == [], repr(nd))
    s, summ = call("ivy", "GET", "summary")
    check("and costs nothing", summ["used"] == 0 and summ["in_progress"] == 0, repr(summ))
    call("ivy", "POST", "filled", {"attempt_id": "ivy-000002", **job(50)})
    check("once the user fills it in with the extension, it leaves the list", call("ivy", "GET", "needs")[1]["needs"] == [])

    # Credits used through the old path count against the new one.
    for n in range(handler.apply.LIMITS["free"][1]):
        table.put_item(Item={"user_id": "hank", "alert_id": apply.APPLIED + f"{100 + n:016x}", "job_id": f"{100 + n:016x}",
                             "status": "submitted", "reason": "", "at": datetime.now(timezone.utc).isoformat()})
    s, b = call("hank", "POST", "attempts", {"attempt_id": "hank-00001", **job(60)})
    check("the free limit used the old way: a new reservation is refused", s == 402 and b["code"] == "limit_reached", repr((s, b)))

    # The account's time zone decides the ledger day, not each request
    # (2026-11-02 review): Kiritimati and Pago Pago sit on different dates.
    s1, b1 = call("tzu", "POST", "attempts", {"attempt_id": "tzu-000001", **job(70), "tz": "Pacific/Kiritimati"})
    s2, b2 = call("tzu", "POST", "attempts", {"attempt_id": "tzu-000002", **job(71), "tz": "Pacific/Pago_Pago"})
    days = {table.get_item(Key={"user_id": "tzu", "alert_id": attempts.ATTEMPT + i})["Item"]["day"] for i in ("tzu-000001", "tzu-000002")}
    check("switching time zones between reservations doesn't move the ledger day", s1 == 200 and s2 == 200 and len(days) == 1,
          repr((s1, s2, days)))
    check("the first zone sent is kept on the account",
          table.get_item(Key={"user_id": "tzu", "alert_id": attempts.TZ_ROW})["Item"]["tz"] == "Pacific/Kiritimati")
    s, summ = call("tzu", "GET", "summary")
    check("and the summary reads the same day", s == 200 and summ.get("tz") == "Pacific/Kiritimati", repr(summ.get("tz")))

    # An answer the extension drafted with the user's own AI key waits for review.
    s, _ = call("ivy", "POST", "answers", {"question": "Years of Go?", "answer": "Four", "source": "ai"})
    got = apply.get_profile(table, "ivy")["answers"][0]
    check("an own-key AI answer is saved as the AI's, pending", s == 204 and (got["source"], got["approval"]) == ("ai", "pending"), repr(got))

    # A body of the wrong shape is a 400, not an internal error.
    def api(method, path, body):
        event = {"rawPath": "/api" + path, "body": body, "requestContext": {"http": {"method": method},
                 "authorizer": {"jwt": {"claims": {"sub": "ivy", "token_use": "id"}}}}}
        with contextlib.redirect_stderr(io.StringIO()):
            r = handler.lambda_handler(event, None)
        return r["statusCode"], json.loads(r["body"] or "null")
    table.put_item(Item={"user_id": "ivy", "alert_id": apply.PLAN_ROW, "plan": "pro", "status": "active"})
    for body in ('["x"]', '{"facts": ["x"]}', '{"facts": [], "topics": "x"}'):
        s, b = api("PUT", "/me/apply/agent", body)
        check(f"PUT agent {body} is a 400", s == 400, repr((s, b)))

    # Every query reads past DynamoDB's 1 MB page.
    for n in range(40):
        table.put_item(Item={"user_id": "jay", "alert_id": f"#attempt#jay-{n:05d}", "attempt_id": f"jay-{n:05d}", "pad": "x" * 40000})
    check("a partition over 1 MB is read in full", len(A._attempts("jay")) == 40, str(len(A._attempts("jay"))))

    # Account deletion removes the new rows too.
    table.put_item(Item={"user_id": "bob", "alert_id": "#ai#2026-10", "n": 3})
    ledgers = len(rows("bob", "#ledger#"))
    open_ids = {i["alert_id"] for i in rows("bob", "#attempt#") if i.get("state") in attempts.OPEN}
    s, _ = call("bob", "DELETE", "")
    # 2026-11-27 audit: deleting the counts too gave a fresh allowance on the same plan.
    check("deleting the account's auto apply data removes settled attempts but keeps the usage counts and locks",
          s == 204 and {i["alert_id"] for i in rows("bob", "#attempt#")} == open_ids
          and len(rows("bob", "#ledger#")) == ledgers and ledgers > 0 and rows("bob", "#ai#"), repr((s, ledgers, open_ids)))
    s, _ = call("jay", "DELETE", "")
    check("account deletion past 1 MB removes every row", s == 204 and not rows("jay", "#attempt#"))

    # Phase 1: a job's source from the caller's token, one entry per job
    # across surfaces, and outcomes the user reports.
    import sqlite3  # noqa: E402
    board = sqlite3.connect(":memory:", check_same_thread=False)
    board.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, title TEXT, ats TEXT, company_domain TEXT, url TEXT)")
    board.executemany("INSERT INTO jobs VALUES (?, ?, 'greenhouse', 'acme.com', ?)", [(job(n)["job_id"], "Engineer", job(n)["url"]) for n in (60, 61, 62, 64, 65, 66, 67)])
    handler.get_connection = lambda: board
    SESSION = {"sub": "kim", "token_use": "id"}
    MCP = {"sub": "kim", "token_use": "ooj", "scope": "mcp"}
    EXT = {"sub": "kim", "token_use": "ooj", "scope": "extension"}

    def as_(claims, method, sub, body=None):
        event = {"body": json.dumps(body or {}), "requestContext": {"authorizer": {"jwt": {"claims": claims}}}}
        resp = handler.route_apply("kim", method, sub, event, {})
        return resp["statusCode"], json.loads(resp["body"] or "null")

    apply.put_profile(table, "kim", {"settings": {"sources": ["board", "mcp"]}})
    j60, j61, j62 = (job(n)["job_id"] for n in (60, 61, 62))
    s, b = as_(SESSION, "PUT", "queue/" + j60, {"source": "mcp"})
    check("a website session can't say a job came from MCP", s == 400 and not rows("kim", "#queue#"), repr((s, b)))
    s, _ = as_(MCP, "PUT", "queue/" + j60, {"source": "board"})
    check("an MCP token's job is from MCP, whatever the body says", s == 204 and apply.origins(table, "kim")[j60]["source"] == "mcp")
    s, _ = as_(SESSION, "PUT", "queue/" + j60)
    q = as_(SESSION, "GET", "queue")[1]["queue"]
    check("the board adding the same job keeps one entry, labelled MCP, with the board beside it",
          s == 204 and len(q) == 1 and q[0]["source"] == "mcp" and [x["source"] for x in q[0]["sources"]] == ["mcp", "board"], repr(q))
    s, _ = as_(SESSION, "PUT", "queue/" + j61, {"source": "alert"})
    s2, _ = as_(EXT, "PUT", "queue/" + j62)
    got = apply.origins(table, "kim")
    check("a session may say alert; the extension's token only ever re-queues, so it guesses no source",
          s == s2 == 204 and got[j61]["source"] == "alert" and j62 not in got and rows("kim", "#queue#" + j62), repr(got))

    # The extension applies the MCP job: History shows it Submitted, from MCP.
    s, _ = as_(EXT, "POST", "attempts", {"attempt_id": "kim-00001", **job(60)})
    as_(EXT, "POST", "attempts/kim-00001/submission-started")
    as_(EXT, "POST", "attempts/kim-00001/settle", {"outcome": "submitted"})
    as_(EXT, "DELETE", "queue/" + j60)
    hist = [r for r in as_(SESSION, "GET", "history")[1]["applied"] if r["job_id"] == j60]
    check("the queued job's source carries into History", s == 200 and len(hist) == 1 and hist[0]["status"] == "submitted"
          and hist[0]["source"] == "mcp" and hist[0]["outcome"] is None, repr(hist))
    for claims in (MCP, SESSION, EXT):
        s, b = as_(claims, "PUT", "queue/" + j60)
        check(f"once Submitted, it isn't queued again ({claims['token_use']}/{claims.get('scope')})",
              s == 409 and "already applied" in b["error"] and not rows("kim", "#queue#" + j60), repr((s, b)))
    s, _ = as_(EXT, "POST", "attempts", {"attempt_id": "kim-00002", **job(61)})
    s, b = as_(MCP, "PUT", "queue/" + j61)
    check("a queued job in progress isn't queued a second time", s == 204 and len([r for r in rows("kim", "#queue#") if r["job_id"] == j61]) == 1)
    as_(EXT, "DELETE", "queue/" + j61)
    s, b = as_(MCP, "PUT", "queue/" + j61)
    check("and once it has left the queue, an open attempt refuses it", s == 409 and "being applied" in b["error"], repr((s, b)))
    s, _ = as_(EXT, "POST", "attempts", {"attempt_id": "kim-00003", **job(63)})
    check("a job the extension starts itself is from the extension", s == 200 and apply.origins(table, "kim")[job(63)["job_id"]]["source"] == "extension")

    # The MCP server's confirmation of the user's yes queues once.
    j67 = job(67)["job_id"]
    s, _ = as_(MCP, "PUT", "queue/" + j67, {"confirm": "a" * 32})
    queued = bool(rows("kim", "#queue#" + j67))
    as_(MCP, "DELETE", "queue/" + j67)
    s2, b2 = as_(MCP, "PUT", "queue/" + j67, {"confirm": "a" * 32})
    s3, b3 = as_(MCP, "PUT", "queue/" + j67, {"confirm": "not-a-nonce"})
    check("a confirmation queues the job once; used again, or malformed, it queues nothing",
          s == 204 and queued and s2 == 409 and "already used" in b2["error"] and s3 == 400 and not rows("kim", "#queue#" + j67),
          repr((s, s2, b2, s3, b3)))

    # Outcomes: reported by the user, never a status or a credit.
    month = A._get("kim", attempts.ATTEMPT + "kim-00001")["month"]
    led = A.ledger("kim", attempts.LEDGER_MONTH + month)
    attempt = A._get("kim", attempts.ATTEMPT + "kim-00001")
    s, b = as_(SESSION, "PATCH", "history/" + j60, {"outcome": "interview"})
    hist = [r for r in as_(SESSION, "GET", "history")[1]["applied"] if r["job_id"] == j60][0]
    check("the user marks an outcome on a submitted application", s == 200 and b["outcome"] == "interview"
          and hist["outcome"] == "interview" and hist["outcome_at"] and hist["status"] == "submitted", repr((s, b, hist)))
    check("and no credit, attempt or lock changes", A.ledger("kim", attempts.LEDGER_MONTH + month) == led
          and A._get("kim", attempts.ATTEMPT + "kim-00001") == attempt and rows("kim", "#joblock#"))
    s, b = as_(MCP, "PATCH", "history/" + j60, {"outcome": "none"})
    check("an MCP token clears it", s == 200 and b["outcome"] is None and not rows("kim", "#outcome#"), repr((s, b)))
    s, b = as_(SESSION, "PATCH", "history/" + j60, {"outcome": "hired"})
    check("an outcome outside the list is a 400", s == 400 and not rows("kim", "#outcome#"), repr((s, b)))
    s, b = as_(SESSION, "PATCH", "history/" + j61, {"outcome": "interview"})
    check("an application not sent takes no outcome", s == 404 and not rows("kim", "#outcome#"), repr((s, b)))

    # Putting a job back isn't finding it again: Undo, or the extension once
    # its questions are answered, keep the sources it had.
    j64, j65, j66 = (job(n)["job_id"] for n in (64, 65, 66))
    srcs = lambda j: [x["source"] for x in apply.origins(table, "kim")[j]["sources"]]  # noqa: E731
    as_(SESSION, "PUT", "queue/" + j64, {"source": "alert"})
    as_(SESSION, "DELETE", "queue/" + j64)
    s, _ = as_(SESSION, "PUT", "queue/" + j64, {"source": "board", "requeue": True})
    check("Undo puts the job back with its sources as they were", s == 204 and srcs(j64) == ["alert"]
          and rows("kim", "#queue#" + j64), repr(srcs(j64)))
    as_(SESSION, "DELETE", "queue/" + j64)
    s, _ = as_(EXT, "PUT", "queue/" + j64)
    check("the extension re-queueing after answers adds no source", s == 204 and srcs(j64) == ["alert"], repr(srcs(j64)))
    s, _ = as_(MCP, "PUT", "queue/" + j64)
    check("a job that really arrives from somewhere new is still added", s == 204 and srcs(j64) == ["alert", "mcp"], repr(srcs(j64)))
    s, _ = as_(SESSION, "PUT", "queue/" + j65, {"requeue": True})
    check("a re-queue of a job with no source records none, not a guess",
          s == 204 and j65 not in apply.origins(table, "kim") and rows("kim", "#queue#" + j65), repr(apply.origins(table, "kim").get(j65)))

    # A form the user sent with the site's own button: its own status, never Submitted, and it takes an outcome.
    as_(EXT, "POST", "filled", {"attempt_id": "kim-00004", **job(66)})
    s, _ = as_(EXT, "POST", "attempts/kim-00004/sent", {"how": "request"})
    hist = [r for r in as_(SESSION, "GET", "history")[1]["applied"] if r["job_id"] == j66]
    check("History shows the user's own send as sent, not submitted", s == 200 and len(hist) == 1 and hist[0]["status"] == "sent", repr(hist))
    s, b = as_(SESSION, "PATCH", "history/" + j66, {"outcome": "rejected"})
    hist = [r for r in as_(SESSION, "GET", "history")[1]["applied"] if r["job_id"] == j66][0]
    check("and takes an outcome, which leaves it sent", s == 200 and hist["outcome"] == "rejected" and hist["status"] == "sent", repr((s, b, hist)))
    s, b = as_(MCP, "PATCH", "history/" + j66, {"outcome": "interview"})
    hist = [r for r in as_(MCP, "GET", "history")[1]["applied"] if r["job_id"] == j66][0]
    check("an MCP token marking it leaves it sent too", s == 200 and hist["outcome"] == "interview" and hist["status"] == "sent", repr((s, b, hist)))
    s, b = as_(MCP, "PUT", "queue/" + j66)
    check("and it isn't queued again", s == 409 and "already applied" in b["error"], repr((s, b)))

    as_(SESSION, "PATCH", "history/" + j60, {"outcome": "offer"})
    s, _ = call("kim", "DELETE", "")
    check("deleting the account removes sources and outcomes", s == 204 and not rows("kim", "#origin#") and not rows("kim", "#outcome#"))

print()
if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
