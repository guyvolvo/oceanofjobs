"""Deleting an account (api/account.py, DELETE /api/me/account): a heavy
account's rows across several query pages, other members untouched,
tokens revoked, payment records kept, the Cognito user deleted last, and
a retry or the sweep finishing what a failed or timed-out run left.

Needs moto (test only):    python -m pip install "moto[dynamodb,s3]==5.1.4"
Run directly, no framework:  python tests/test_account_delete.py
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api"))
for k, v in {"ALERTS_TABLE": "account-test", "DATA_BUCKET": "test-bucket", "DATA_KEY": "jobs.db", "AWS_DEFAULT_REGION": "il-central-1",
             "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "OOJ_USER_KEY": "alias/test"}.items():
    os.environ[k] = v

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + str(detail)))
    if not ok:
        failures.append(name)


with mock_aws():
    ddb = boto3.resource("dynamodb", region_name="il-central-1")
    table = ddb.create_table(TableName="account-test", KeySchema=[{"AttributeName": "user_id", "KeyType": "HASH"},
                                                                  {"AttributeName": "alert_id", "KeyType": "RANGE"}],
                             AttributeDefinitions=[{"AttributeName": "user_id", "AttributeType": "S"},
                                                   {"AttributeName": "alert_id", "AttributeType": "S"}],
                             BillingMode="PAY_PER_REQUEST")
    s3 = boto3.client("s3", region_name="il-central-1")
    s3.create_bucket(Bucket="test-bucket", CreateBucketConfiguration={"LocationConstraint": "il-central-1"})
    import account  # noqa: E402
    import consent  # noqa: E402
    import handler  # noqa: E402
    import tokens  # noqa: E402
    import user_files  # noqa: E402
    handler._alerts_table = table

    cognito = {"Google_1": True, "other": True}
    cognito_down = [False]

    def fake_delete_user(username):
        if cognito_down[0]:
            raise RuntimeError("AccessDenied")
        cognito.pop(username, None)

    account.delete_cognito_user = fake_delete_user

    BIG = "x" * 4000  # attempts carry AI answers: about 3,000 of these pass 1 MB, so the query pages

    def seed(user):
        with table.batch_writer() as b:
            for i in range(3000):
                b.put_item(Item={"user_id": user, "alert_id": f"#attempt#{i:05d}", "state": "submitted", "answers": BIG})
            for i in range(400):
                b.put_item(Item={"user_id": user, "alert_id": f"#saved#{i:032x}", "job_id": f"{i:032x}"})
                b.put_item(Item={"user_id": user, "alert_id": f"#queue#{i:032x}"})
                b.put_item(Item={"user_id": user, "alert_id": f"#applied#{i:032x}"})
            for i in range(60):
                b.put_item(Item={"user_id": user, "alert_id": f"00000000-0000-4000-8000-{i:012d}", "active": True})
            for key in ("#profile", "#dashboard", "#apply_profile", "#agent#settings", "#agent_resume#1", "#consent", "#tz",
                        "#ledger#month#2026-12", "#grant", "#storage"):
                b.put_item(Item={"user_id": user, "alert_id": key})
            b.put_item(Item={"user_id": user, "alert_id": "#email", "newsletter": True, "email": f"{user}@example.com"})
            for key in ("#plan", "#plan#sub_1", "#billing"):
                b.put_item(Item={"user_id": user, "alert_id": key, "subscription_id": "sub_1"})
        consent.join_waitlist(table, user, "pro", email=f"{user}@example.com")
        s3.put_object(Bucket="test-bucket", Key=user_files.PREFIX + user, Body=b"%PDF resume")
        return [tokens.create(table, user, f"t{i}", None, scope="mcp" if i else "extension")["token"] for i in range(3)]

    def rows(user):
        out, kw = [], {}
        while True:
            page = table.query(KeyConditionExpression="user_id = :u", ExpressionAttributeValues={":u": user},
                               ProjectionExpression="alert_id", **kw)
            out += [r["alert_id"] for r in page["Items"]]
            if "LastEvaluatedKey" not in page:
                return out
            kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def has_cv(user):
        return s3.list_objects_v2(Bucket="test-bucket", Prefix=user_files.PREFIX + user).get("KeyCount", 0) > 0

    def call(user, method="DELETE", claims=None):
        claims = claims or {"sub": user, "cognito:username": "Google_1" if user == "heavy" else user}
        event = {"rawPath": "/api/me/account", "rawQueryString": "", "body": "", "headers": {},
                 "requestContext": {"http": {"method": method}, "authorizer": {"jwt": {"claims": claims}}}}
        r = handler.lambda_handler(event, None)
        return r["statusCode"], json.loads(r["body"] or "null")

    heavy_tokens = seed("heavy")
    other_tokens = seed("other")
    before_other = sorted(rows("other"))
    pages = table.query(KeyConditionExpression="user_id = :u", ExpressionAttributeValues={":u": "heavy"})
    check("the heavy account needs more than one query page", "LastEvaluatedKey" in pages)
    check("both are on the Pro waitlist", consent.counts(table)["pro"]["taken"] == 2, consent.counts(table))

    # A token can't delete the account, and only DELETE does.
    s, out = call("heavy", claims={"sub": "heavy", "token_use": "ooj", "scope": "extension"})
    check("a personal access token can't delete the account", s == 403 and len(rows("heavy")) > 3000, (s, out))
    s, out = call("heavy", method="GET")
    check("only DELETE", s == 405, (s, out))

    # A failure partway: Cognito refuses (the IAM permission missing, say).
    cognito_down[0] = True
    s, out = call("heavy")
    check("a failed run answers 503 and says nothing was deleted", s == 503 and out["deleted"] is False and out["retryable"], (s, out))
    check("the data is gone but the sign-in stays, so a retry can sign in", sorted(rows("heavy")) == ["#billing", "#plan", "#plan#sub_1"]
          and cognito.get("Google_1"), rows("heavy")[:10])
    check("the request stays recorded for the sweep",
          table.get_item(Key={"user_id": account.PENDING, "alert_id": "heavy"}).get("Item", {}).get("username") == "Google_1")
    check("tokens are revoked", all(tokens.verify(table, t) is None for t in heavy_tokens))

    # The retry finishes it.
    cognito_down[0] = False
    s, out = call("heavy")
    check("the retry finishes and says deleted", s == 200 and out == {"deleted": True}, (s, out))
    check("only the payment records stay", sorted(rows("heavy")) == ["#billing", "#plan", "#plan#sub_1"], rows("heavy"))
    check("the Cognito user is deleted, by its username", "Google_1" not in cognito, cognito)
    check("the CV is deleted from S3", not has_cv("heavy"))
    check("the request record is gone", not table.get_item(Key={"user_id": account.PENDING, "alert_id": "heavy"}).get("Item"))
    check("the Pro place was given back once", consent.counts(table)["pro"]["taken"] == 1, consent.counts(table))
    check("newsletter and waitlist rows are gone", not ({"#email", "#consent", "#waitlist#pro"} & set(rows("heavy"))))
    s, out = call("heavy")
    check("deleting again is safe", s == 200 and out == {"deleted": True} and consent.counts(table)["pro"]["taken"] == 1, (s, out))

    check("the other member is untouched", sorted(rows("other")) == before_other and has_cv("other") and cognito.get("other"))
    check("the other member's tokens still work", all(tokens.verify(table, t) for t in other_tokens))

    # Out of time: the request answers 202 and the sweep finishes it.
    seed("slow")
    cognito["slow"] = True
    ticks = iter(range(0, 10**6, 100))  # every clock read is 100 s later, so the budget runs out after the first page
    account.request(table, "slow", "slow")
    done = account.run(table, "slow", clock=lambda: next(ticks))
    check("a run out of time stops early and reports it", done is False and len(rows("slow")) > 3, len(rows("slow")))
    real_budget = account.BUDGET_S
    account.BUDGET_S = 0
    s, out = call("slow")
    account.BUDGET_S = real_budget
    check("the route then answers 202 with the minutes", s == 202 and out == {"deleted": False, "pending": True,
                                                                              "minutes": account.SWEEP_MINUTES}, (s, out))
    check("the sweep finishes it", account.sweep(table) == 1 and sorted(rows("slow")) == ["#billing", "#plan", "#plan#sub_1"]
          and "slow" not in cognito and not has_cv("slow"), rows("slow")[:10])
    check("and has nothing left to do", account.sweep(table) == 0)
    check("the other member is still untouched", sorted(rows("other")) == before_other and has_cv("other"))

print("\n%d failure(s)" % len(failures) if failures else "\nall passed")
sys.exit(1 if failures else 0)
