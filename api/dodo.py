"""Dodo Payments: checkout, the customer portal, and the notifications
that give an account its paid plan.

POST /api/me/checkout {"plan": "basic"|"pro"}: a hosted checkout for the
signed-in account (frontend/checkout.html sends the buyer there). Each
account has one Dodo customer, made here on the first checkout and
remembered both ways: on the account (#billing) and under
CUSTOMERS/<customer id>, so a notification finds its account from the
customer even when the checkout's metadata isn't copied onto the
subscription.

POST /api/me/billing: a customer portal link, where the buyer cancels,
changes card and sees invoices.

POST /api/dodo/webhook: Dodo's Standard Webhooks. webhook-signature holds
"v1,<base64>" entries, each HMAC-SHA256 over "<id>.<timestamp>.<raw
body>" keyed with the base64-decoded secret after "whsec_". Subscription
events keep one #plan#<subscription id> row per subscription (apply.plan_of
reads them) and a #plan summary of them for the account page and the CRM,
with Dodo's statuses in the words that row has always used. Keyed by
subscription because one account can hold two: an upgrade bought through
/pricing starts a new subscription, and cancelling the old one must not
end the new plan. When the new one is active, the old ones are set to
cancel at their next billing date, so they are never charged again; a
checkout for a plan the account already pays for (or a lower one) is
refused. A succeeded refund cancels its subscription now, as the refund
policy says. A call to Dodo that fails during a notification answers 503,
so Dodo sends it again; both calls are safe to repeat. Events can
arrive out of order: one older than the event the row was written from
is ignored.

Configured by environment: DODO_API_KEY, DODO_WEBHOOK_SECRET (unset
means every notification is refused), DODO_ENV ("live" or "test"),
DODO_PRODUCTS ("pdt_x=basic,pdt_y=pro") and DODO_DISCOUNT (a code applied
to every checkout, optional).
"""

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request

import apply

PLAN_ROW = "#plan"
# One row per subscription, "#plan#<subscription id>"; #plan is their summary.
SUB_ROW = PLAN_ROW + "#"
BILLING_ROW = "#billing"
# Not a user: the partition that maps a Dodo customer to its account.
CUSTOMERS = "#dodo-customers"
MAX_SKEW_S = 300
SITE = "https://oceanofjobs.com"
# Dodo's statuses in the words the #plan row, apply.plan_of and the CRM
# use. past_due is Dodo's grace period, so the plan stays; on_hold has no
# grace left.
STATUS = {"active": "active", "past_due": "past_due", "on_hold": "on_hold", "paused": "paused",
          "cancelled": "canceled", "expired": "expired", "failed": "failed", "pending": "pending"}


class DodoError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class Retry(Exception):
    """A notification's call to Dodo failed; answer 503 so Dodo sends it again."""


def _rank(plan) -> int:
    return list(apply.LIMITS).index(plan) if plan in apply.LIMITS else -1


def _paid(table, user_id: str) -> list[dict]:
    """The account's Dodo subscriptions in force."""
    return [r for r in apply.query_all(table, user_id, SUB_ROW)
            if r.get("status") in apply.PAID_STATUSES and r.get("provider") == "dodo" and r.get("subscription_id")]


def _host() -> str:
    return "https://live.dodopayments.com" if os.environ.get("DODO_ENV") == "live" else "https://test.dodopayments.com"


def products() -> dict:
    """{product id: plan} from DODO_PRODUCTS."""
    pairs = (p.split("=", 1) for p in os.environ.get("DODO_PRODUCTS", "").split(",") if "=" in p)
    return {k.strip(): v.strip() for k, v in pairs}


def _call(method: str, path: str, body: dict | None = None, send=None) -> dict:
    key = os.environ.get("DODO_API_KEY", "")
    if not key:
        raise DodoError("payments are not configured")
    req = urllib.request.Request(_host() + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        raw = (send or (lambda r: urllib.request.urlopen(r, timeout=15).read()))(req)
    except urllib.error.HTTPError as e:
        raise DodoError(f"Dodo {method} {path}: {e.code} {e.read()[:300]!r}", e.code) from e
    except OSError as e:
        raise DodoError(f"Dodo {method} {path}: {e!r}") from e
    return json.loads(raw or b"{}")


def customer_for(table, user_id: str, email: str, send=None) -> str:
    """The account's Dodo customer, made on first use."""
    row = table.get_item(Key={"user_id": user_id, "alert_id": BILLING_ROW}).get("Item") or {}
    if row.get("customer_id"):
        return row["customer_id"]
    made = _call("POST", "/customers", {"email": email, "name": email.split("@")[0], "metadata": {"user_id": user_id}}, send)
    cid = made["customer_id"]
    # Two tabs at once each make a customer; the first to save wins, the other's stays unused at Dodo.
    try:
        table.put_item(Item={"user_id": user_id, "alert_id": BILLING_ROW, "customer_id": cid},
                       ConditionExpression="attribute_not_exists(alert_id)")
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return table.get_item(Key={"user_id": user_id, "alert_id": BILLING_ROW}, ConsistentRead=True)["Item"]["customer_id"]
    table.put_item(Item={"user_id": CUSTOMERS, "alert_id": cid, "owner": user_id})
    return cid


def checkout(table, user_id: str, email: str | None, plan: str, send=None) -> dict:
    """{"url": hosted checkout} for plan, or {"error", "code"}."""
    product = next((p for p, name in products().items() if name == plan), None)
    if not product:
        return {"error": "That plan isn't for sale.", "code": "unknown_plan"}
    if not email:
        return {"error": "Your account needs a confirmed email address to buy a plan.", "code": "no_email"}
    if any(_rank(r.get("plan")) >= _rank(plan) for r in _paid(table, user_id)):
        return {"error": "You already have this plan or a higher one. You can change it under Billing in your account.", "code": "has_plan"}
    body = {"product_cart": [{"product_id": product, "quantity": 1}],
            "customer": {"customer_id": customer_for(table, user_id, email, send)},
            "metadata": {"user_id": user_id},
            # A customer attached by id locks its name and email on the
            # checkout; the buyer types their real name and may bill another
            # address. The account is still found by the customer id.
            "feature_flags": {"allow_customer_editing_name": True, "allow_customer_editing_email": True},
            "return_url": f"{SITE}/apply?checkout=done", "cancel_url": f"{SITE}/pricing"}
    if os.environ.get("DODO_DISCOUNT"):
        try:
            return {"url": _call("POST", "/checkouts", {**body, "discount_codes": [os.environ["DODO_DISCOUNT"]]}, send)["checkout_url"]}
        except DodoError as e:
            # The code expired (LAUNCH50 ends 2026-12-31) or ran out: sell at
            # the full price rather than not at all.
            if not 400 <= e.status < 500:
                raise
            print(f"dodo: checkout without {os.environ['DODO_DISCOUNT']}: {e}")
    return {"url": _call("POST", "/checkouts", body, send)["checkout_url"]}


def state(table, user_id: str) -> dict:
    """What the account page's Billing tab shows: the paid plan as Dodo
    last reported it, a plan given in the CRM, and whether the account has
    a Dodo customer to open the portal for. Read only, no call to Dodo."""
    row = lambda k: table.get_item(Key={"user_id": user_id, "alert_id": k}).get("Item") or {}
    paid, grant, billing = row(PLAN_ROW), row("#grant"), row(BILLING_ROW)
    return {"paid": {k: paid.get(k) or "" for k in ("plan", "status", "period_end")} if paid.get("plan") else None,
            "license": {"plan": grant["plan"], "until": grant.get("until") or ""} if grant.get("plan") not in (None, "free") else None,
            "customer": bool(billing.get("customer_id"))}


def portal(table, user_id: str, send=None) -> dict:
    """{"url": customer portal} for the account's Dodo customer, or
    {"error", "code"} when it never bought anything."""
    cid = (table.get_item(Key={"user_id": user_id, "alert_id": BILLING_ROW}).get("Item") or {}).get("customer_id")
    if not cid:
        return {"error": "You don't have a paid plan yet.", "code": "no_customer"}
    return {"url": _call("POST", f"/customers/{cid}/customer-portal/session", {}, send)["link"]}


def verify(headers: dict, body: str, secret: str, now: float | None = None) -> bool:
    """Whether Dodo signed this body with our secret, recently."""
    wid, ts, sigs = headers.get("webhook-id", ""), headers.get("webhook-timestamp", ""), headers.get("webhook-signature", "")
    if not (wid and ts.isdigit() and sigs and secret) or abs((now or time.time()) - int(ts)) > MAX_SKEW_S:
        return False
    try:
        key = base64.b64decode(secret.removeprefix("whsec_"))
    except ValueError:
        return False
    want = base64.b64encode(hmac.new(key, f"{wid}.{ts}.{body}".encode(), hashlib.sha256).digest()).decode()
    # Space-separated "v1,<sig>"; during a secret rotation there are two.
    return any(hmac.compare_digest(want, s.split(",", 1)[1]) for s in sigs.split() if s.startswith("v1,"))


def _owner(table, data: dict) -> str | None:
    uid = (data.get("metadata") or {}).get("user_id")
    if uid:
        return uid
    cid = (data.get("customer") or {}).get("customer_id")
    row = table.get_item(Key={"user_id": CUSTOMERS, "alert_id": cid}).get("Item") if cid else None
    return (row or {}).get("owner")


def _summary(rows: list[dict]) -> dict:
    """The #plan row: the best plan among subscriptions in force, else the
    latest subscription's state (a cancelled plan reads as canceled)."""
    live = [r for r in rows if r.get("status") in apply.PAID_STATUSES and r.get("plan") in apply.LIMITS]
    pick = max(live, key=lambda r: list(apply.LIMITS).index(r["plan"])) if live else max(rows, key=lambda r: r.get("event_at") or "")
    return {**pick, "alert_id": PLAN_ROW, "event_at": max(r.get("event_at") or "" for r in rows)}


def _patch(subscription_id: str, change: dict, send=None) -> None:
    """Changes a subscription during a notification. Dodo refusing it (a
    4xx: already cancelled, unknown) is logged for a person; anything else
    raises Retry."""
    try:
        _call("PATCH", f"/subscriptions/{subscription_id}", change, send)
    except DodoError as e:
        if 400 <= e.status < 500:
            print(f"REFUND/UPGRADE: Dodo refused {change} on {subscription_id} ({e}); check it in Dodo by hand")
            return
        raise Retry(str(e)) from e


def _end_replaced(table, user_id: str, row: dict, send=None) -> None:
    """row is active: the account's other subscriptions on a lower plan (or
    the same plan, keeping the one with the larger id, so two events never
    cancel each other) stop at their next billing date."""
    if row["status"] != "active" or row["plan"] not in apply.LIMITS:
        return
    for r in _paid(table, user_id):
        if r["subscription_id"] != row["subscription_id"] and (
                _rank(r.get("plan")) < _rank(row["plan"])
                or (_rank(r.get("plan")) == _rank(row["plan"]) and r["subscription_id"] < row["subscription_id"])):
            _patch(r["subscription_id"], {"cancel_at_next_billing_date": True}, send)


def apply_event(table, event: dict, send=None) -> str:
    """Updates the user's #plan row from one event. Returns what it did,
    for the log and the tests."""
    kind = event.get("type") or ""
    data = event.get("data") or {}
    at = event.get("timestamp") or ""
    if kind.startswith("subscription."):
        user_id = _owner(table, data)
        if not user_id:
            return f"{kind}: no account for {data.get('subscription_id')}, ignored"
        plan = products().get(data.get("product_id") or "")
        sub_id = data.get("subscription_id") or ""
        if not apply.query_all(table, user_id, SUB_ROW):
            # Paid before per-subscription rows: keep that subscription as its own row first.
            old = table.get_item(Key={"user_id": user_id, "alert_id": PLAN_ROW}).get("Item") or {}
            if old.get("subscription_id") and old["subscription_id"] != sub_id:
                table.put_item(Item={**old, "alert_id": SUB_ROW + old["subscription_id"]})
        row = {"user_id": user_id, "alert_id": SUB_ROW + sub_id, "plan": plan or "free",
               "status": STATUS.get(data.get("status") or "", data.get("status") or ""),
               "subscription_id": data.get("subscription_id") or "",
               "customer_id": (data.get("customer") or {}).get("customer_id") or "",
               "period_end": data.get("next_billing_date") or "", "event_at": at, "provider": "dodo"}
        try:
            table.put_item(Item=row, ConditionExpression="attribute_not_exists(event_at) OR event_at <= :at",
                           ExpressionAttributeValues={":at": at})
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            return f"{kind}: older than the stored event, ignored"
        summary = _summary(apply.query_all(table, user_id, SUB_ROW))
        table.put_item(Item=summary)
        _end_replaced(table, user_id, row, send)
        return f"{kind}: {user_id} is {summary['plan']} ({summary['status']})"
    if kind == "refund.succeeded":
        # Dodo refunds a payment and leaves its subscription running: left
        # alone, a refunded customer keeps the plan and is charged again.
        pay = data.get("payment_id") or ""
        try:
            sub = _call("GET", f"/payments/{pay}", None, send).get("subscription_id") or ""
        except DodoError as e:
            if not 400 <= e.status < 500:
                raise Retry(str(e)) from e
            print(f"REFUND: payment {pay} not read ({e}); cancel its subscription in Dodo by hand")
            return f"{kind}: {pay} not read, cancel by hand"
        if not sub:
            return f"{kind}: {pay} has no subscription"
        _patch(sub, {"status": "cancelled"}, send)
        return f"{kind}: refund for {sub}, canceled in Dodo"
    return f"{kind}: not handled"


def handle(table, headers: dict, body: str, send=None) -> tuple[int, dict]:
    secret = os.environ.get("DODO_WEBHOOK_SECRET", "")
    if not secret:
        return 503, {"error": "payments are not configured"}
    headers = {k.lower(): v for k, v in headers.items()}
    if not verify(headers, body, secret):
        return 401, {"error": "bad signature"}
    try:
        event = json.loads(body)
    except ValueError:
        return 400, {"error": "not JSON"}
    try:
        print(f"dodo {headers.get('webhook-id', '')}: {apply_event(table, event, send)}")
    except Retry as e:
        print(f"dodo {headers.get('webhook-id', '')}: Dodo call failed, asking for a retry: {e}")
        return 503, {"error": "try again"}
    return 200, {"ok": True}
