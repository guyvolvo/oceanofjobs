"""Deleting an account: DELETE /api/me/account (handler.py), finished by
box/attempt_sweep.py when one request isn't enough.

Everything a member has is in the alerts table under their own user id,
plus their CV in S3 (user_files.py) and their Cognito user. The request
is recorded first, under PENDING, so a closed tab or a box restart never
leaves a half-deleted account: the sweep picks it up within SWEEP_MINUTES.
Then, in this order:

  1. tokens (#token#*): no extension or MCP client writes while the rest goes
  2. the Pro waitlist place is given back (consent.remove_from_waitlist)
  3. the CV in S3
  4. every other row in the partition, page by page, 25 to a BatchWrite
  5. the Cognito user, last, so a retry after a failure can still sign in
  6. the PENDING record

Each step is safe to repeat, so a retry or the sweep finishes what's left.

Kept: KEEP, the payment records. #plan and #plan#<subscription> hold
subscription ids, plans, statuses and dates, #billing the Dodo customer id.
No name or email. Dodo, the merchant of record, keeps the invoices and the
customer, so refunds, chargebacks and the accounting still line up.
"""
import os
import time
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Key

import consent
import tokens
import user_files

PENDING = "#account-deletions"  # partition: alert_id is the user id being deleted
KEEP = ("#plan", "#billing")
# One request's share of the work; the sweep finishes the rest.
BUDGET_S = 20
SWEEP_BUDGET_S = 150
SWEEP_MINUTES = 10


def _pool_id() -> str:
    # COGNITO_ISSUER is https://cognito-idp.<region>.amazonaws.com/<pool id>
    return os.environ.get("COGNITO_ISSUER", "").rstrip("/").rsplit("/", 1)[-1]


def delete_cognito_user(username: str) -> None:
    pool = _pool_id()
    if "_" not in pool:
        raise RuntimeError("COGNITO_ISSUER is not set, so the sign-in can't be deleted")
    client = boto3.client("cognito-idp", region_name=pool.split("_")[0])
    try:
        client.admin_delete_user(UserPoolId=pool, Username=username)
    except client.exceptions.UserNotFoundException:
        pass  # deleted by an earlier run


def request(table, user_id: str, username: str) -> None:
    """Records the deletion before any of it happens. username is the
    Cognito username (cognito:username), which AdminDeleteUser needs: for a
    Google sign-in it isn't the sub."""
    table.put_item(Item={"user_id": PENDING, "alert_id": user_id, "username": username or user_id,
                         "requested_at": datetime.now(timezone.utc).isoformat()})


def _delete_rows(table, user_id: str, prefix: str, deadline: float, clock) -> bool:
    """Deletes the partition's rows under prefix, except KEEP. False when
    time ran out first."""
    cond = Key("user_id").eq(user_id)
    if prefix:
        cond = cond & Key("alert_id").begins_with(prefix)
    # Keys only: attempts with their AI answers make full pages large.
    kw = {"KeyConditionExpression": cond, "ProjectionExpression": "alert_id"}
    while True:
        page = table.query(**kw)
        with table.batch_writer() as batch:
            for r in page.get("Items", []):
                if not r["alert_id"].startswith(KEEP):
                    batch.delete_item(Key={"user_id": user_id, "alert_id": r["alert_id"]})
        if "LastEvaluatedKey" not in page:
            return True
        if clock() > deadline:
            return False
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def run(table, user_id: str, budget_s: float | None = None, clock=time.monotonic) -> bool:
    """Deletes what's left of a recorded request. True once all of it is
    gone, Cognito user included; False when the time ran out (the sweep
    goes on). Raises on a failure, leaving the request for the sweep."""
    deadline = clock() + (BUDGET_S if budget_s is None else budget_s)
    pending = table.get_item(Key={"user_id": PENDING, "alert_id": user_id}, ConsistentRead=True).get("Item")
    if not pending:
        return True
    if not _delete_rows(table, user_id, tokens.ROW, deadline, clock):
        return False
    consent.remove_from_waitlist(table, user_id, "pro")  # before its row goes, or the place is never given back
    user_files.delete_cv_object(user_id)
    if not _delete_rows(table, user_id, "", deadline, clock):
        return False
    delete_cognito_user(pending.get("username") or user_id)
    table.delete_item(Key={"user_id": PENDING, "alert_id": user_id})
    return True


def sweep(table, budget_s: float = SWEEP_BUDGET_S, clock=time.monotonic) -> int:
    """Finishes recorded deletions. Returns how many finished."""
    deadline, done = clock() + budget_s, 0
    for p in table.query(KeyConditionExpression=Key("user_id").eq(PENDING)).get("Items", []):
        left = deadline - clock()
        if left <= 0:
            break
        try:
            done += run(table, p["alert_id"], left, clock)
        except Exception as e:  # noqa: BLE001 -- one account's failure doesn't stop the others
            print(f"account deletion failed for {p['alert_id']}: {e!r}"[:300], flush=True)
    return done
