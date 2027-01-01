"""Personal access tokens (api/tokens.py) and what serve.py lets one do.

Run directly, no framework:  python tests/test_tokens.py
"""
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "api"))
for k, v in {"ALERTS_TABLE": "test-alerts", "DATA_BUCKET": "test-bucket", "DATA_KEY": "jobs.db", "AWS_DEFAULT_REGION": "il-central-1",
             "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing"}.items():
    os.environ.setdefault(k, v)

import handler  # noqa: E402
import serve  # noqa: E402
import tokens  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print("%s: %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  -- " + detail))
    if not ok:
        failures.append(name)


class FakeTable:
    """The alerts table, keyed (user_id, alert_id), reading its key
    conditions the way DynamoDB does for the two shapes used here."""

    # What api/attempts.py reads from a table: its name and client. The
    # attempt routes themselves are tested on moto (test_attempt_routes.py).
    name = "test-alerts"

    class meta:  # noqa: N801
        class client:  # noqa: N801
            class exceptions:  # noqa: N801
                ConditionalCheckFailedException = type("ConditionalCheckFailedException", (Exception,), {})

    def __init__(self):
        self.items = {}
        self.updates = 0

    @staticmethod
    def _terms(cond):
        expr = cond.get_expression()
        if expr["operator"] == "AND":
            return [t for c in expr["values"] for t in FakeTable._terms(c)]
        return [(expr["operator"], expr["values"][0].name, expr["values"][1])]

    def query(self, KeyConditionExpression=None, **kw):
        rows = list(self.items.values())
        for op, name, value in self._terms(KeyConditionExpression):
            rows = [r for r in rows if (r[name] == value if op == "=" else str(r[name]).startswith(value))]
        return {"Items": rows}

    def get_item(self, Key=None, **kw):
        item = self.items.get((Key["user_id"], Key["alert_id"]))
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item=None, ConditionExpression=None):
        self.items[(Item["user_id"], Item["alert_id"])] = dict(Item)

    def update_item(self, Key=None, ExpressionAttributeValues=None, **kw):
        row = self.items[(Key["user_id"], Key["alert_id"])]
        v = ExpressionAttributeValues
        if ":s" in v:  # apply.result
            row.update(status=v[":s"], reason=v[":r"], done_at=v[":t"])
            return
        if ":a" in v or ":f" in v:  # an alert's PATCH
            row.update({k: v[p] for k, p in (("active", ":a"), ("filter", ":f")) if p in v})
            return {"Attributes": dict(row)}
        self.updates += 1
        row["last_used_at"] = v[":t"]

    def delete_item(self, Key=None):
        self.items.pop((Key["user_id"], Key["alert_id"]), None)


table = FakeTable()
handler._alerts_table = table
# The queue checks each job's site, so the routes need a jobs table.
import sqlite3  # noqa: E402
_jobs = sqlite3.connect(":memory:", check_same_thread=False)
_jobs.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, ats TEXT)")
_jobs.executemany("INSERT INTO jobs VALUES (?, ?)", [("0123456789abcdef", "greenhouse"), ("fedcba9876543210", "greenhouse"),
                                                     ("97602f3e8d77ca9a", "amazon")])
handler.get_connection = lambda: _jobs
NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
USER = "0f1e2d3c-aaaa-bbbb-cccc-1234567890ab"

made = tokens.create(table, USER, "Claude Code laptop", 90, NOW)
tok = made["token"]
check("a token reads ooj_ and names its user", tok.startswith("ooj_") and tokens.parse(tok) == (USER, made["id"]), tok)
stored = list(table.items.values())[0]
check("only the hash is stored, never the token",
      stored["hash"] == tokens.digest(tok) and tok not in json.dumps(stored), repr(stored))
listed = tokens.list_tokens(table, USER)
check("the list shows name, last four and expiry, and no secret",
      len(listed) == 1 and listed[0]["name"] == "Claude Code laptop" and listed[0]["hint"] == tok[-4:]
      and "token" not in listed[0] and "hash" not in listed[0] and listed[0]["expires_at"].startswith("2027-01-18"), repr(listed))

ALL = {a: "write" if a in tokens.FIRST else "none" for a in tokens.AREAS}
check("a good token is its user, scoped to MCP by default, writing the first areas and none added since unless told otherwise",
      tokens.verify(table, tok, NOW) == {"user_id": USER, "scope": "mcp", "permissions": ALL}, repr(tokens.verify(table, tok, NOW)))
check("the first use stamps last_used, a second within the hour does not",
      table.updates == 1 and tokens.verify(table, tok, NOW + timedelta(minutes=5))["user_id"] == USER and table.updates == 1, str(table.updates))
check("a token with one character of its secret changed is refused", tokens.verify(table, tok[:-1] + ("A" if tok[-1] != "A" else "B"), NOW) is None)
other = tokens._b64("someone-else")
check("the same id and secret under another user is refused",
      tokens.verify(table, "ooj_" + other + tok[tok.index("."):], NOW) is None)
check("malformed tokens are refused", all(tokens.verify(table, t, NOW) is None
      for t in ("", "ooj_", "ooj_a.b.c", "Bearer x", "ooj_" + "a" * 400, None)))
check("an expired token is refused", tokens.verify(table, tok, NOW + timedelta(days=91)) is None)

forever = tokens.create(table, USER, "", None, NOW)
check("an empty name becomes Token, and no expiry means none", forever["name"] == "Token" and forever["expires_at"] is None, repr(forever))
for bad in (7, "90", 365):
    try:
        tokens.create(table, USER, "x", bad, NOW)
        check(f"expiry {bad!r} is refused", False)
    except ValueError:
        pass
try:
    tokens.create(table, USER, "x", 30, NOW, scope="admin")
    check("an unknown scope is refused", False)
except ValueError:
    check("an unknown scope is refused", True)
for i in range(3):
    tokens.create(table, USER, f"t{i}", 30, NOW)
try:
    tokens.create(table, USER, "sixth", 30, NOW)
    check("a sixth token is refused", False)
except ValueError:
    check("a sixth token is refused", True)

# A second browser or computer gets its own token: connecting it must not
# sign the first one out. Reconnecting drops the least recently used.
H = timedelta(hours=1)
home = tokens.create(table, "u-reconnect", "Chrome extension", None, NOW, scope="extension")
work = tokens.create(table, "u-reconnect", "Chrome extension", None, NOW + H / 2, scope="extension")
check("connecting the extension in a second browser keeps the first one connected",
      bool(tokens.verify(table, home["token"], NOW + H)) and bool(tokens.verify(table, work["token"], NOW + H)))
for i in range(2, 8):
    last = tokens.create(table, "u-reconnect", "Chrome extension", None, NOW + i * H, scope="extension")
    tokens.verify(table, home["token"], NOW + i * H + H / 2)  # the first browser keeps running every hour
mine = [t for t in tokens.list_tokens(table, "u-reconnect") if t["scope"] == "extension"]
check("reconnecting again and again keeps a few extension tokens, not one per connect",
      len(mine) == tokens.MAX_EXTENSIONS and any(t["id"] == last["id"] for t in mine), repr(mine))
check("and the browser still in use keeps its token", bool(tokens.verify(table, home["token"], NOW + 9 * H)))
# Editing: the name and permissions change; the token keeps working.
got = tokens.update(table, USER, made["id"], "  renamed ", {"saved": "read", "queue": "none", "alerts": "write", "preferences": "none"})
check("a token can be renamed and its permissions changed",
      got["name"] == "renamed" and got["permissions"]["alerts"] == "write" and got["permissions"]["saved"] == "read", repr(got))
check("an edited token still works, with its new permissions",
      tokens.verify(table, tok, NOW)["permissions"] == got["permissions"])
check("a name alone leaves the permissions", tokens.update(table, USER, made["id"], "again")["permissions"] == got["permissions"])
for bad, why in ((("zzzzzzzz", "x"), "not a token id"), (("0" * 8, "x"), "no such token"),
                 ((made["id"], None, {"saved": "none", "queue": "none", "alerts": "none", "preferences": "none"}), "needs access")):
    try:
        tokens.update(table, USER, *bad)
        check(f"update refuses: {why}", False)
    except ValueError as e:
        check(f"update refuses: {why}", why in str(e), str(e))
ext = tokens.create(table, "u-ext-edit", "Chrome extension", None, NOW, scope="extension")
try:
    tokens.update(table, "u-ext-edit", ext["id"], None, {"saved": "read"})
    check("the extension's token has no permissions to edit", False)
except ValueError:
    check("the extension's token has no permissions to edit", tokens.update(table, "u-ext-edit", ext["id"], "Work laptop")["name"] == "Work laptop")
tokens.revoke(table, USER, made["id"])
check("a revoked token stops working at once", tokens.verify(table, tok, NOW) is None)
try:
    tokens.revoke(table, USER, "../x")
    check("revoke refuses an id that is not one", False)
except ValueError:
    check("revoke refuses an id that is not one", True)

# serve.py: where a token may go.
live = tokens.create(table, "u-serve", "mcp", 30)["token"]


def call(path, method="GET", auth=None, body=None):
    raw = json.dumps(body).encode() if body is not None else b""
    environ = {"PATH_INFO": path, "REQUEST_METHOD": method, "wsgi.input": io.BytesIO(raw), "CONTENT_LENGTH": str(len(raw))}
    if auth:
        environ["HTTP_AUTHORIZATION"] = "Bearer " + auth
    got = {}
    body = serve.app(environ, lambda status, headers: got.update(status=status))
    return got["status"], b"".join(body)


status, body = call("/api/me/saved", auth=live)
check("a token reads its own saved list", status.startswith("200") and b'"saved"' in body, status)
status, _ = call("/api/me/saved/0123456789abcdef", "PUT", auth=live)
check("a token can save a job", status.startswith("204"), status)
check("and the row lands under its own user", ("u-serve", "#saved#0123456789abcdef") in table.items)
status, _ = call("/api/me/hidden/job/0123456789abcdef", "PUT", auth=live)
check("and hide one", status.startswith("204") and ("u-serve", "#hidden#job#0123456789abcdef") in table.items, status)
for path, method in (("/api/me/tokens", "GET"), ("/api/me/tokens", "POST"), ("/api/me/dashboard", "GET"),
                     ("/api/me/savedx", "GET"), ("/api/me/alertsx", "GET"), ("/api/me/profilex", "GET")):
    status, _ = call(path, method, auth=live)
    check(f"a token is refused at {method} {path}", status.startswith("403"), status)
# 2026-11-27 audit: the handler also routes /me/* without /api, which skipped every token check.
before = len(table.items)
for path, method in (("/me/tokens", "POST"), ("/me/saved", "GET"), ("/me", "GET")):
    status, _ = call(path, method, live, {"permissions": {}} if method == "POST" else None)
    check(f"{method} {path} without /api is not found", status.startswith("404"), status)
check("and made no token", len(table.items) == before)

# Alerts and search preferences, for an AI agent working on the user's behalf.
status, body = call("/api/me/profile", "PUT", live, {"skills": ["Python", "Go"], "workplace": ["remote"], "cadence": "daily"})
check("a token saves the search preferences", status.startswith("200") and json.loads(body)["profile"]["skills"] == ["Python", "Go"], status)
status, body = call("/api/me/profile", auth=live)
check("and reads them back", status.startswith("200") and json.loads(body)["profile"]["cadence"] == "daily", status)
status, body = call("/api/me/alerts", "POST", live, {"filter": {"search": "devops"}})
check("a token made before tokens kept an email can't create an alert, and says to make a new one",
      status.startswith("400") and b"Make a new one" in body, status + body.decode()[:200])
mailer = tokens.create(table, "u-serve", "agent", 30, email="dana@example.com")["token"]
check("a token keeps the address it was made with, never shown in the list",
      tokens.verify(table, mailer)["email"] == "dana@example.com" and all("email" not in t for t in tokens.list_tokens(table, "u-serve")))
status, body = call("/api/me/alerts", "POST", mailer, {"filter": {"search": "devops"}})
made_alert = json.loads(body) if status.startswith("201") else {}
check("a token with an address creates an alert sent there", status.startswith("201") and made_alert.get("email") == "dana@example.com",
      status + body.decode()[:200])
status, body = call("/api/me/alerts", auth=mailer)
check("lists it", status.startswith("200") and [a["alert_id"] for a in json.loads(body)["alerts"]] == [made_alert.get("alert_id")], body.decode()[:200])
status, body = call(f"/api/me/alerts/{made_alert.get('alert_id')}", "PATCH", mailer, {"active": False})
check("pauses it", status.startswith("200") and json.loads(body)["active"] is False, status)
status, _ = call(f"/api/me/alerts/{made_alert.get('alert_id')}", "DELETE", mailer)
check("and deletes it", status.startswith("204") and ("u-serve", made_alert.get("alert_id")) not in table.items, status)
for row in ("#profile", "#apply_profile", "#token#abcd1234", "#saved#0123456789abcdef", "#agent#default"):
    table.items[("u-serve", row)] = {"user_id": "u-serve", "alert_id": row}
    for method, body in (("DELETE", None), ("PATCH", {"active": False})):
        status, _ = call("/api/me/alerts/" + row, method, mailer, body)
        check(f"the alert route can't {method} the row {row}", status.startswith("404") and table.items[("u-serve", row)].get("active") is None, status)

# Permissions, chosen per area when the token is made.
reader = tokens.create(table, "u-serve", "reader", 30, email="dana@example.com", permissions={"alerts": "read", "preferences": "write"})
check("the list shows each token's permissions, with none for an area left out",
      next(t for t in tokens.list_tokens(table, "u-serve") if t["id"] == reader["id"])["permissions"]
      == {**{a: "none" for a in tokens.AREAS}, "alerts": "read", "preferences": "write"})
status, _ = call("/api/me/alerts", auth=reader["token"])
check("a read permission lets a token list alerts", status.startswith("200"), status)
status, body = call("/api/me/alerts", "POST", reader["token"], {"filter": {"search": "devops"}})
check("but not create one, and it says which permission is missing",
      status.startswith("403") and b"can't change your alerts" in body and b"/account/settings" in body, status + body.decode()[:200])
status, _ = call("/api/me/alerts/0b6c3f2e-1d2a-4c5b-8e9f-0a1b2c3d4e5f", "DELETE", reader["token"])
check("or delete one", status.startswith("403"), status)
status, body = call("/api/me/saved", auth=reader["token"])
check("no access to saved jobs means it can't even list them", status.startswith("403") and b"can't see your saved jobs" in body, status)
status, _ = call("/api/me/apply/queue", auth=reader["token"])
check("or the queue", status.startswith("403"), status)
status, body = call("/api/me/hidden/company/wix.com", "PUT", reader["token"])
check("hiding needs the saved jobs permission too", status.startswith("403") and b"can't change your saved jobs" in body, status)
status, _ = call("/api/me/profile", "PUT", reader["token"], {"skills": ["Go"]})
check("a write permission lets it change preferences", status.startswith("200"), status)
table.items[("u-serve", "#token#" + "0" * 8)] = {"user_id": "u-serve", "alert_id": "#token#" + "0" * 8, "scope": "mcp"}
check("a token made before permissions keeps writing what it could, and gets nothing added since",
      any(t["id"] == "0" * 8 and t["permissions"] == ALL for t in tokens.list_tokens(table, "u-serve")))
del table.items[("u-serve", "#token#" + "0" * 8)]
for bad, why in (({"alerts": "admin"}, "a level that isn't one"), ({"tokens": "write"}, "an area that isn't one"),
                 ({a: "none" for a in tokens.AREAS}, "no access at all"), ("write", "not an object")):
    try:
        tokens.create(table, "u-perm", "x", 30, permissions=bad)
        check(f"permissions with {why} are refused", False)
    except ValueError:
        check(f"permissions with {why} are refused", True)
status, _ = call("/api/me/saved", auth=live[:-2] + "zz")
check("a wrong token is 401", status.startswith("401"), status)
status, _ = call("/api/me/apply/usage", auth=live)
check("an MCP token cannot reach the auto-apply routes", status.startswith("403"), status)
status, body = call("/api/me/apply/queue", auth=live)
check("an MCP token reads the auto-apply queue", status.startswith("200") and b'"queue"' in body, status)
for path in ("/api/me/apply/profile", "/api/me/apply/queuex", "/api/me/apply/attempts"):
    status, _ = call(path, auth=live)
    check(f"but not {path}", status.startswith("403"), status)
status, body = call("/api/me/apply/queue/0123456789abcdef", "PUT", live)
check("an MCP token cannot queue a job until the user turns on the MCP source",
      status.startswith("403") and b"aa-settings" in body, status + body.decode()[:200])
handler.apply.put_profile(table, "u-serve", {"settings": {"sources": ["board", "mcp"]}})
status, _ = call("/api/me/apply/queue/0123456789abcdef", "PUT", live)
check("and can once it is on", status.startswith("204") and ("u-serve", "#queue#0123456789abcdef") in table.items, status)
status, body = call("/api/me/apply/queue/97602f3e8d77ca9a", "PUT", live)
check("a job on a site the extension can't fill is refused, with the reason",
      status.startswith("422") and b"through Amazon Jobs yet" in body and ("u-serve", "#queue#97602f3e8d77ca9a") not in table.items, status + body.decode()[:200])
status, _ = call("/api/me/apply/queue/aaaaaaaaaaaaaaaa", "PUT", live)
check("and an unknown job is 404", status.startswith("404"), status)
status, _ = call("/api/me/apply/queue/0123456789abcdef", "DELETE", live)
check("and can take it off again", status.startswith("204") and ("u-serve", "#queue#0123456789abcdef") not in table.items, status)
check("a job an MCP token queued is from MCP", handler.apply.origins(table, "u-serve")["0123456789abcdef"]["source"] == "mcp")
# History and outcomes come under the queue permission.
table.items[("u-serve", "#applied#0123456789abcdef")] = {"user_id": "u-serve", "alert_id": "#applied#0123456789abcdef", "job_id": "0123456789abcdef",
                                                        "status": "submitted", "reason": "", "at": "2026-10-20T12:00:00+00:00"}
status, body = call("/api/me/apply/history", auth=live)
row = json.loads(body)["applied"][0] if status.startswith("200") else {}
check("an MCP token reads the history with source and outcome", row.get("source") == "mcp" and row.get("outcome") is None, status + repr(row))
status, body = call("/api/me/apply/history/0123456789abcdef", "PATCH", live, {"outcome": "interview"})
check("and marks an outcome", status.startswith("200") and json.loads(body)["outcome"] == "interview", status + body.decode()[:200])
queue_reader = tokens.create(table, "u-serve", "queue reader", 30, permissions={"queue": "read", "history": "read"})["token"]
status, _ = call("/api/me/apply/history", auth=queue_reader)
status2, body = call("/api/me/apply/history/0123456789abcdef", "PATCH", queue_reader, {"outcome": "none"})
check("history read sees the history but can't mark an outcome", status.startswith("200") and status2.startswith("403")
      and b"application history" in body, status + status2)
check("a token saved before history had its own permission takes the queue's",
      tokens.permissions_of({"permissions": {"queue": "read", "saved": "write"}})["history"] == "read")
status, _ = call("/api/me/apply/history", auth=reader["token"])
check("no queue permission, no history", status.startswith("403"), status)

# The permissions added 2026-11-24.
check("a read-only area can't be given write", tokens.clean_permissions({"matches": "write", "usage": "write"})["matches"] == "read")
for path, area in (("/api/me/dashboard", "matches"), ("/api/me/apply/summary", "usage"), ("/api/me/apply/needs", "needs"),
                   ("/api/me/apply/profile", "autoapply"), ("/api/me/apply/agent", "agent")):
    status, body = call(path, auth=reader["token"])
    check(f"without it, {path} is refused and says which permission", status.startswith("403") and b"give it that permission" in body, status)
asst = tokens.create(table, "u-new", "assistant", 30, permissions={a: "write" for a in tokens.AREAS})["token"]
for path in ("/api/me/apply/summary", "/api/me/apply/needs", "/api/me/apply/profile", "/api/me/apply/agent"):
    status, _ = call(path, auth=asst)
    check(f"with it, {path} answers", status.startswith("200"), status)
handler.apply.put_profile(table, "u-new", {"contact": {"first_name": "Dana"}, "settings": {"mode": "queue", "fill": "half", "sources": ["board"]},
                                             "answers": [{"question": "Why us?", "answer": "Kept", "job_id": ""}]})
status, body = call("/api/me/apply/profile", "PUT", asst, {"profile": {"work": {"notice_period": "30 days"},
                                                                       "settings": {"mode": "auto", "fill": "full", "sources": ["mcp"], "unknowns": "skip"}}})
saved = handler.apply.get_profile(table, "u-new")
check("an assistant changes auto apply settings, but not Full automatic, Auto-apply mode or MCP queuing",
      status.startswith("200") and saved["work"]["notice_period"] == "30 days" and saved["settings"]["unknowns"] == "skip"
      and (saved["settings"]["mode"], saved["settings"]["fill"], saved["settings"]["sources"]) == ("queue", "half", ["board"]), status + repr(saved["settings"]))
check("and what it leaves out stays as it was", saved["contact"]["first_name"] == "Dana" and [a["answer"] for a in saved["answers"]] == ["Kept"],
      repr(saved["contact"]) + repr(saved["answers"]))
ext = tokens.create(table, "u-new", "ext", 30, scope="extension")["token"]
status, _ = call("/api/me/apply/agent", "PUT", ext, {"version": 0})
check("the extension's token still can't change the AI agent", status.startswith("403"), status)
status, _ = call("/api/me/apply/agent", "PUT", asst, {"version": 0})
check("an assistant with the AI agent permission gets past the token check", not status.startswith("403"), status)
status, _ = call("/api/me/apply/historyx", auth=live)
check("and nothing beside it", status.startswith("403"), status)
ext = tokens.create(table, "u-ext", "Chrome extension", None, scope="extension")["token"]
status, body = call("/api/me/apply/usage", auth=ext)
check("an extension token reaches the auto-apply routes", status.startswith("200") and b'"plan": "free"' in body, status + body.decode()[:120])
status, _ = call("/api/me/saved", auth=ext)
check("and saved jobs", status.startswith("200"), status)
for path in ("/api/me/profile", "/api/me/tokens", "/api/me/alerts"):
    status, _ = call(path, auth=ext)
    check(f"but not {path}", status.startswith("403"), status)
check("an extension token carries no MCP permissions", "permissions" not in tokens.verify(table, ext))
# The token table failing for a moment is not a signed-out token: the
# extension forgets its connection on a 401, so this must be retryable.
_get = table.get_item
table.get_item = lambda **kw: (_ for _ in ()).throw(RuntimeError("throttled"))
status, _ = call("/api/me/apply/summary", auth=ext)
table.get_item = _get
check("a token check that fails on the table answers 503, not 401", status.startswith("503"), status)
status, _ = call("/api/me/apply/summary", auth="ooj_" + "x" * 20)
check("a token that isn't one is still 401", status.startswith("401"), status)

# The extension's whole round trip through serve.py and handler.route_apply.
status, body = call("/api/me/apply/profile", "PUT", ext, {"profile": {"contact": {"first_name": "Ada"}, "settings": {"mode": "auto"}}})
check("the extension can't turn on Apply automatically without a resume", status.startswith("400") and b"needs_resume" in body, status)
table.items[("u-ext", "#agent_resume#default")] = {"user_id": "u-ext", "alert_id": "#agent_resume#default", "text": "A resume."}
status, body = call("/api/me/apply/profile", "PUT", ext, {"profile": {"contact": {"first_name": "Ada"}, "settings": {"mode": "auto"}}})
check("the extension token saves the application profile", status.startswith("200") and json.loads(body)["profile"]["settings"]["mode"] == "auto", status)
status, body = call("/api/me/apply/profile", auth=ext)
got = json.loads(body)
check("and reads it back with the search preferences", got["profile"]["contact"]["first_name"] == "Ada" and "preferences" in got, repr(got)[:200])
status, _ = call("/api/me/apply/answers", "POST", ext, {"question": "Why us?", "answer": "Because"})
check("saves an answer", status.startswith("204"), status)
status, _ = call("/api/me/apply/claim", "POST", ext, {"job_id": "0123456789abcdef", "company": "Acme"})
check("the retired claim route is 404", status.startswith("404"), status)
# A submission made through the retired route, as its row still sits in the table.
table.put_item(Item={"user_id": "u-ext", "alert_id": handler.apply.APPLIED + "0123456789abcdef", "job_id": "0123456789abcdef",
                     "status": "submitted", "reason": "", "at": datetime.now(timezone.utc).isoformat()})
status, body = call("/api/me/apply/history", auth=ext)
check("the history shows it submitted", json.loads(body)["applied"][0]["status"] == "submitted", body.decode()[:200])
# Regression, bug 1: a submitted job can't be queued again by any caller,
# and a skip reported for it afterwards changes nothing.
status, body = call("/api/me/apply/queue/0123456789abcdef", "PUT", ext)
check("queuing a job already applied to is refused", status.startswith("409") and b"already applied" in body
      and ("u-ext", "#queue#0123456789abcdef") not in table.items, status + body.decode()[:200])
status, _ = call("/api/me/apply/result", "POST", ext, {"job_id": "0123456789abcdef", "status": "skipped", "reason": "already applied"})
status2, body = call("/api/me/apply/history", auth=ext)
check("a later skip leaves it submitted", status.startswith("204") and json.loads(body)["applied"][0]["status"] == "submitted", body.decode()[:200])
status, _ = call("/api/me/apply/queue/fedcba9876543210", "PUT", ext)
status2, body = call("/api/me/apply/queue", auth=ext)
check("queues and lists a job", status.startswith("204") and json.loads(body)["queue"][0]["job_id"] == "fedcba9876543210", status + status2)
status, _ = call("/api/me/apply", "DELETE", ext)
check("an extension token cannot wipe the auto-apply record", status.startswith("403"), status)
status, _ = call("/api/me/apply/", "DELETE", ext)
check("not with a trailing slash either", status.startswith("403") and ("u-ext", "#queue#fedcba9876543210") in table.items, status)
resp = handler.route_apply("u-ext", "DELETE", "", {}, {})
check("the signed-in account's delete removes the profile, history and queue",
      resp["statusCode"] == 204 and not any(k[0] == "u-ext" and k[1].startswith(("#apply_profile", "#applied#", "#queue#")) for k in table.items))

print()
# A never-expiring extension token reads the stored secrets, so only a
# fresh sign-in mints one. auth_time is the sign-in, kept across refreshes.
import time  # noqa: E402


def mint(auth_time, scope="extension"):
    claims = {"sub": "u-mint", "token_use": "id", "email": "m@example.com"}
    if auth_time is not None:
        claims["auth_time"] = str(int(auth_time))
    event = {"version": "2.0", "rawPath": "/api/me/tokens", "rawQueryString": "", "headers": {},
             "body": json.dumps({"name": "Chrome extension", "expires_in_days": None, "scope": scope}),
             "requestContext": {"http": {"method": "POST", "sourceIp": "1.2.3.4"}, "authorizer": {"jwt": {"claims": claims}}}}
    r = handler.lambda_handler(event, None)
    return r["statusCode"], json.loads(r["body"] or "null")


status, body = mint(time.time() - 3600)
check("a sign-in from an hour ago can't mint an extension token", status == 403 and body.get("code") == "reauth_required", repr((status, body)))
status, body = mint(None)
check("nor a session with no sign-in time", status == 403 and body.get("code") == "reauth_required", repr((status, body)))
status, body = mint(time.time() - 60)
check("a sign-in from a minute ago can", status == 201 and body.get("token", "").startswith("ooj_"), repr((status, body)))
status, body = mint(time.time() - 3600, scope="mcp")
check("an MCP token still needs no fresh sign-in", status == 201, repr((status, body)))

if failures:
    print("%d failed:" % len(failures))
    for f in failures:
        print("  - " + f)
    sys.exit(1)
print("all passed")
