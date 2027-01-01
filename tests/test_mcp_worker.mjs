// The MCP Worker, driven through its own fetch handler with a stub box
// and an in-memory stand-in for Cloudflare's cache that honours max-age
// against a clock the test moves.
//
// Run:  node --test tests/test_mcp_worker.mjs

import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";
import worker from "../infra/mcp-worker.mjs";

let clock = 0;
let store;
let calls;
let routes;
let pending;
let points;
let limiterOpen;

class MemCache {
  async match(req) {
    const e = store.get(req.url);
    if (!e || clock >= e.expires) return undefined;
    return new Response(e.body, { headers: e.headers });
  }
  async put(req, res) {
    const m = (res.headers.get("cache-control") || "").match(/max-age=(\d+)/);
    store.set(req.url, { body: await res.text(), headers: Object.fromEntries(res.headers), expires: clock + Number(m[1]) * 1000, cc: res.headers.get("cache-control") });
  }
}
globalThis.caches = { default: new MemCache() };

const PUBLIC = { "content-type": "application/json", "cache-control": "public, max-age=60, s-maxage=180" };

function job(over = {}) {
  return {
    id: "67ff4ef965d91ef7", company_domain: "acme.com", company_name: "Acme", title: "Backend Engineer",
    location: "Tel Aviv, Israel", workplace_type: "hybrid", seniority: "senior", category: "Software Engineering",
    url: "https://boards.greenhouse.io/acme/jobs/1", posted_at: "2026-10-01T00:00:00+00:00",
    first_seen: "2026-10-09T00:00:00+00:00", last_seen: "2026-10-18T06:00:00+00:00", closed_at: null,
    salary_text: "₪30K–40K", salary_is_estimate: 1, ...over,
  };
}

function route(prefix, status, body, headers = PUBLIC) {
  routes.push({ prefix, status, body, headers });
}

globalThis.fetch = async (url, init) => {
  calls.push({ url: String(url), headers: init && init.headers, method: init && init.method, body: init && init.body });
  const path = String(url).replace("https://box.oceanofjobs.com", "");
  const r = routes.find((x) => path.startsWith(x.prefix));
  if (!r) return new Response("{}", { status: 404, headers: PUBLIC });
  const body = r.status === 204 ? null : typeof r.body === "string" ? r.body : JSON.stringify(r.body);
  return new Response(body, { status: r.status, headers: r.headers });
};

const env = {
  ORIGIN_KEY: "test-key",
  ORIGIN_LIMIT: { limit: async () => ({ success: limiterOpen }) },
  MCP_EVENTS: { writeDataPoint: (p) => points.push(p) },
};
const ctx = { waitUntil: (p) => pending.push(p) };

beforeEach(() => {
  clock = Date.parse("2026-10-19T12:00:00Z");
  store = new Map();
  calls = [];
  routes = [];
  pending = [];
  points = [];
  limiterOpen = true;
});

async function post(body, headers = {}) {
  const res = await worker.fetch(new Request("https://oceanofjobs.com/mcp", {
    method: "POST", headers: { "content-type": "application/json", ...headers },
    body: typeof body === "string" ? body : JSON.stringify(body),
  }), env, ctx);
  await Promise.all(pending.splice(0));
  return res;
}

let nextId = 1;
async function call(name, args) {
  const res = await post({ jsonrpc: "2.0", id: nextId++, method: "tools/call", params: { name, arguments: args } });
  const body = await res.json();
  return { res, body, result: body.result, out: body.result && body.result.structuredContent };
}

// Date.now inside the Worker follows the test clock.
const realNow = Date.now;
Date.now = () => clock;

test("initialize echoes a supported revision and falls back to the newest one that has initialize", async () => {
  for (const [asked, expected] of [["2025-11-25", "2025-11-25"], ["2025-06-18", "2025-06-18"], ["2025-03-26", "2025-03-26"],
    ["2099-01-01", "2025-11-25"], ["2026-07-28", "2025-11-25"]]) {
    const res = await post({ jsonrpc: "2.0", id: 1, method: "initialize", params: { protocolVersion: asked, capabilities: {}, clientInfo: { name: "t", version: "1" } } });
    const body = await res.json();
    assert.equal(body.result.protocolVersion, expected);
    assert.deepEqual(body.result.capabilities, { tools: { listChanged: false } });
    assert.equal(body.result.serverInfo.name, "oceanofjobs");
    assert.match(body.result.instructions, /first_seen/);
  }
  assert.equal(points.at(-1).blobs[3], "t", "the client's name is counted on initialize");
});

test("notifications get 202 with no body", async () => {
  const res = await post({ jsonrpc: "2.0", method: "notifications/initialized" });
  assert.equal(res.status, 202);
  assert.equal(await res.text(), "");
});

test("tools/list has the three public read-only tools, then the account's saved-job, queue, alert and preference tools", async () => {
  const body = await (await post({ jsonrpc: "2.0", id: 2, method: "tools/list" })).json();
  assert.deepEqual(body.result.tools.map((t) => t.name),
    ["search_jobs", "get_job", "get_company", "save_job", "list_saved_jobs", "remove_saved_job",
      "hide_job", "hide_company", "unhide",
      "queue_for_auto_apply", "list_auto_apply_queue", "remove_from_auto_apply_queue",
      "list_auto_apply_history", "set_application_outcome",
      "list_alerts", "create_alert", "update_alert", "delete_alert", "get_preferences", "update_preferences",
      "get_best_matches", "get_plan_usage", "list_needs_attention", "answer_question", "approve_answers",
      "get_auto_apply_settings", "update_auto_apply_settings", "get_ai_agent", "update_ai_agent"]);
  const hints = Object.fromEntries(body.result.tools.map((t) => [t.name, t.annotations]));
  for (const n of ["search_jobs", "get_job", "get_company", "list_saved_jobs", "list_auto_apply_queue", "list_auto_apply_history"]) assert.equal(hints[n].readOnlyHint, true, n);
  assert.equal(hints.set_application_outcome.readOnlyHint, false);
  assert.equal(hints.queue_for_auto_apply.readOnlyHint, false);
  // Sending an application can't be undone; the updates overwrite what the user set.
  for (const n of ["queue_for_auto_apply", "approve_answers", "set_application_outcome", "update_alert", "update_preferences", "update_auto_apply_settings", "update_ai_agent"]) {
    assert.equal(hints[n].destructiveHint, true, n);
  }
  assert.equal(hints.remove_from_auto_apply_queue.destructiveHint, true);
  assert.equal(hints.save_job.readOnlyHint, false);
  assert.equal(hints.remove_saved_job.destructiveHint, true);
  for (const n of ["hide_job", "hide_company"]) assert.deepEqual([hints[n].readOnlyHint, hints[n].destructiveHint, hints[n].idempotentHint], [false, false, true], n);
  assert.equal(hints.unhide.destructiveHint, true);
  for (const n of ["list_alerts", "get_preferences"]) assert.equal(hints[n].readOnlyHint, true, n);
  for (const n of ["create_alert", "update_alert", "update_preferences"]) assert.equal(hints[n].readOnlyHint, false, n);
  for (const n of ["get_best_matches", "get_plan_usage", "list_needs_attention", "get_auto_apply_settings", "get_ai_agent"]) assert.equal(hints[n].readOnlyHint, true, n);
  for (const n of ["answer_question", "update_auto_apply_settings", "update_ai_agent"]) assert.equal(hints[n].readOnlyHint, false, n);
  assert.equal(hints.delete_alert.destructiveHint, true);
  for (const t of body.result.tools) {
    assert.equal(t.inputSchema.type, "object");
    assert.equal(t.outputSchema.type, "object");
  }
});

const TOKEN = "ooj_dTE.0a1b2c3d.abcdefghijklmnopqrstuvwxyz012345";
const BOX_URL = "https://box.oceanofjobs.com";

test("saved-job tools need a token and say how to get one", async () => {
  for (const [name, args] of [["save_job", { id: "67ff4ef965d91ef7" }], ["list_saved_jobs", {}], ["remove_saved_job", { id: "67ff4ef965d91ef7" }],
    ["hide_job", { id: "67ff4ef965d91ef7" }], ["hide_company", { company: "wix.com" }], ["unhide", { id: "67ff4ef965d91ef7" }],
    ["queue_for_auto_apply", { id: "67ff4ef965d91ef7" }], ["list_auto_apply_queue", {}], ["remove_from_auto_apply_queue", { id: "67ff4ef965d91ef7" }],
    ["list_auto_apply_history", {}], ["set_application_outcome", { id: "67ff4ef965d91ef7", outcome: "interview" }],
    ["list_alerts", {}], ["create_alert", { filter: { search: "devops" } }], ["get_preferences", {}], ["update_preferences", { cadence: "daily" }],
    ["get_best_matches", {}], ["get_plan_usage", {}], ["list_needs_attention", {}], ["answer_question", { question: "q", answer: "a" }], ["approve_answers", { job_id: "67ff4ef965d91ef7" }],
    ["get_auto_apply_settings", {}], ["update_auto_apply_settings", { work: {} }], ["get_ai_agent", {}], ["update_ai_agent", { facts: [] }]]) {
    const { res, body } = await call(name, args);
    assert.equal(res.status, 401, name);
    assert.match(res.headers.get("www-authenticate"), /^Bearer error="invalid_token", .*resource_metadata="https:\/\/oceanofjobs\.com\/\.well-known\/oauth-protected-resource\/mcp", scope="account"$/);
    assert.match(body.error.message, /personal access token/);
  }
  assert.equal(calls.length, 0, "nothing reached the box");
});

test("ChatGPT gets the sign-in challenge in the tool result instead", async () => {
  const res = await post({ jsonrpc: "2.0", id: 70, method: "tools/call", params: { name: "list_saved_jobs", arguments: {} } },
    { "user-agent": "openai-mcp/1.0.0" });
  assert.equal(res.status, 200);
  const { result } = await res.json();
  assert.equal(result.isError, true);
  assert.match(result._meta["mcp/www_authenticate"][0], /^Bearer error="invalid_token", error_description="[^"]+", resource_metadata="[^"]+"/);
});

test("the public tools never ask for sign-in", async () => {
  for (const [name, args] of [["search_jobs", { search: "devops" }], ["get_job", { id: "67ff4ef965d91ef7" }], ["get_company", { name: "acme" }]]) {
    const { res } = await call(name, args);
    assert.equal(res.status, 200, name);
    assert.equal(res.headers.get("www-authenticate"), null, name);
  }
});

test("the sign-in metadata is served, and tools/list says which tools need it", async () => {
  for (const path of ["/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"]) {
    const prm = await (await worker.fetch(new Request("https://oceanofjobs.com" + path), env, ctx)).json();
    assert.equal(prm.resource, "https://oceanofjobs.com/mcp");
    assert.deepEqual(prm.authorization_servers, ["https://oceanofjobs.com"]);
  }
  const as = await (await worker.fetch(new Request("https://oceanofjobs.com/.well-known/oauth-authorization-server"), env, ctx)).json();
  assert.equal(as.issuer, "https://oceanofjobs.com");
  assert.equal(as.authorization_endpoint, "https://oceanofjobs.com/account/connect");
  assert.equal(as.token_endpoint, "https://oceanofjobs.com/api/oauth/token");
  assert.equal(as.registration_endpoint, "https://oceanofjobs.com/api/oauth/register");
  assert.deepEqual(as.code_challenge_methods_supported, ["S256"]);
  assert.deepEqual(as.token_endpoint_auth_methods_supported, ["none"]);
  const tools = (await (await post({ jsonrpc: "2.0", id: 71, method: "tools/list" })).json()).result.tools;
  const scheme = Object.fromEntries(tools.map((t) => [t.name, t._meta.securitySchemes[0].type]));
  assert.equal(scheme.search_jobs, "noauth");
  assert.equal(scheme.get_job, "noauth");
  assert.equal(scheme.save_job, "oauth2");
  assert.equal(scheme.update_ai_agent, "oauth2");
});

test("save, list and remove send the token to the box and are never cached", async () => {
  route("/api/me/saved/", 204, null, { "cache-control": "public, max-age=300" });
  route("/api/me/saved", 200, { saved: [{ job_id: "67ff4ef965d91ef7", saved_at: "2026-10-20T10:00:00+00:00" }, { job_id: "deadbeefdeadbeef", saved_at: null }] },
    { "content-type": "application/json", "cache-control": "public, max-age=300" });
  route("/api/jobs/67ff4ef965d91ef7", 200, job());
  const auth = { authorization: "Bearer " + TOKEN };
  const res = await post({ jsonrpc: "2.0", id: 50, method: "tools/call", params: { name: "save_job", arguments: { id: "67ff4ef965d91ef7" } } }, auth);
  const saved = (await res.json()).result.structuredContent;
  assert.deepEqual(saved, { id: "67ff4ef965d91ef7", saved: true, url: "https://oceanofjobs.com/job/67ff4ef965d91ef7?ref=mcp" });
  assert.equal(calls[0].url, "https://box.oceanofjobs.com/api/me/saved/67ff4ef965d91ef7");
  assert.equal(calls[0].headers.authorization, "Bearer " + TOKEN);
  assert.equal(calls[0].headers["x-otj-origin-key"], "test-key");
  for (let i = 0; i < 2; i++) {
    const list = await post({ jsonrpc: "2.0", id: 51 + i, method: "tools/call", params: { name: "list_saved_jobs", arguments: {} } }, auth);
    const out = (await list.json()).result.structuredContent;
    assert.equal(out.total, 2);
    assert.deepEqual(out.jobs.map((j) => [j.id, j.saved_at]), [["67ff4ef965d91ef7", "2026-10-20T10:00:00+00:00"]]);
    assert.deepEqual(out.gone, ["deadbeefdeadbeef"]);
  }
  assert.equal(calls.filter((c) => c.url.endsWith("/api/me/saved")).length, 2, "the saved list is asked for every time, never served from the cache");
  assert.ok(![...store.keys()].some((k) => k.includes("/api/me/")), "nothing personal is in the shared cache");
});

test("queue, list and remove send the token to the box, and a refusal reads as the box's reason", async () => {
  route("/api/me/apply/queue/", 204, null);
  route("/api/me/apply/queue", 200, { queue: [{ job_id: "67ff4ef965d91ef7", added_at: "2026-10-20T10:00:00+00:00", source: "mcp",
    sources: [{ source: "mcp", at: "2026-10-20T10:00:00+00:00" }, { source: "board", at: "2026-10-21T10:00:00+00:00" }] }] }, { "content-type": "application/json" });
  route("/api/jobs/67ff4ef965d91ef7", 200, job());
  const auth = { authorization: "Bearer " + TOKEN };
  const tool = async (id, name, args) => (await (await post({ jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: args } }, auth)).json()).result;
  const confirmed = async (id, jobId) => {
    const first = (await tool(id, "queue_for_auto_apply", { id: jobId })).structuredContent;
    return tool(id, "queue_for_auto_apply", { id: jobId, confirm_token: first.confirm_token });
  };
  const queued = await confirmed(70, "67ff4ef965d91ef7");
  assert.deepEqual(queued.structuredContent, { id: "67ff4ef965d91ef7", queued: true, url: "https://oceanofjobs.com/job/67ff4ef965d91ef7?ref=mcp" });
  const put = calls.find((c) => c.method === "PUT");
  assert.equal(put.url, "https://box.oceanofjobs.com/api/me/apply/queue/67ff4ef965d91ef7");
  assert.equal(put.headers.authorization, "Bearer " + TOKEN);
  const list = await tool(71, "list_auto_apply_queue", {});
  assert.deepEqual(list.structuredContent.jobs.map((j) => [j.id, j.added_at, j.source, j.sources.map((x) => x.source)]),
    [["67ff4ef965d91ef7", "2026-10-20T10:00:00+00:00", "mcp", ["mcp", "board"]]]);
  const removed = await tool(72, "remove_from_auto_apply_queue", { id: "67ff4ef965d91ef7" });
  assert.deepEqual(removed.structuredContent, { id: "67ff4ef965d91ef7", queued: false });
  assert.ok(![...store.keys()].some((k) => k.includes("/api/me/")), "nothing personal is in the shared cache");
  routes.unshift({ prefix: "/api/me/apply/queue/", status: 403, body: { error: "Turn on \"Jobs queued by my AI assistant through MCP\" in your auto apply settings at https://oceanofjobs.com/account#aa-settings" }, headers: { "content-type": "application/json" } });
  const refused = await confirmed(73, "67ff4ef965d91ef7");
  assert.equal(refused.isError, true);
  assert.match(refused.content[0].text, /Turn on "Jobs queued by my AI assistant through MCP".*#aa-settings/);
  routes.unshift({ prefix: "/api/me/apply/queue/", status: 422, body: { error: "The extension can't apply on this job's site (workday) yet. It fills Greenhouse forms for now." }, headers: { "content-type": "application/json" } });
  route("/api/jobs/97602f3e8d77ca9a", 200, job({ id: "97602f3e8d77ca9a" }));
  const unfillable = await confirmed(74, "97602f3e8d77ca9a");
  assert.equal(unfillable.isError, true);
  assert.equal(unfillable.content[0].text, "Ocean of Jobs refused that: The extension can't apply on this job's site (workday) yet. It fills Greenhouse forms for now.");
});

test("history lists status, source and outcome, and an outcome is set by PATCH", async () => {
  route("/api/me/apply/history/", 200, { job_id: "67ff4ef965d91ef7", outcome: "interview", outcome_at: "2026-10-28T09:00:00+00:00" }, { "content-type": "application/json" });
  route("/api/me/apply/history", 200, { applied: [
    { job_id: "67ff4ef965d91ef7", title: "SRE", company: "Acme", status: "unconfirmed", reason: "", at: "2026-10-27T10:00:00+00:00", link: "/job/67ff4ef965d91ef7",
      source: "mcp", sources: [{ source: "mcp", at: "2026-10-26T10:00:00+00:00" }], outcome: null, outcome_at: null, ai_answers: [{ question: "q" }] },
    { job_id: "deadbeefdeadbeef", title: "", company: "", status: "submitted", reason: "", at: "2026-10-01T10:00:00+00:00", link: "https://jobs.example.com/1",
      source: null, sources: [], outcome: "rejected", outcome_at: "2026-10-10T10:00:00+00:00" },
  ] }, { "content-type": "application/json" });
  const auth = { authorization: "Bearer " + TOKEN };
  const tool = async (id, name, args) => (await (await post({ jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: args } }, auth)).json()).result;
  const hist = (await tool(80, "list_auto_apply_history", { limit: 5 })).structuredContent.applications;
  assert.equal(calls[0].url, "https://box.oceanofjobs.com/api/me/apply/history?limit=5");
  assert.deepEqual(hist[0], { id: "67ff4ef965d91ef7", title: "SRE", company: "Acme", status: "unconfirmed", reason: "", at: "2026-10-27T10:00:00+00:00",
    url: "https://oceanofjobs.com/job/67ff4ef965d91ef7?ref=mcp", source: "mcp", sources: [{ source: "mcp", at: "2026-10-26T10:00:00+00:00" }],
    outcome: null, outcome_at: null });
  assert.deepEqual([hist[1].url, hist[1].source, hist[1].outcome], ["https://jobs.example.com/1", null, "rejected"]);
  const set = await tool(81, "set_application_outcome", { id: "67ff4ef965d91ef7", outcome: "interview" });
  assert.deepEqual(set.structuredContent, { id: "67ff4ef965d91ef7", outcome: "interview", outcome_at: "2026-10-28T09:00:00+00:00" });
  const patch = calls.find((c) => c.url.endsWith("/api/me/apply/history/67ff4ef965d91ef7"));
  assert.equal(patch.method, "PATCH");
  assert.deepEqual(JSON.parse(patch.body), { outcome: "interview" });
  const bad = await tool(82, "set_application_outcome", { id: "67ff4ef965d91ef7", outcome: "hired" });
  assert.equal(bad.isError, true);
  assert.match(bad.content[0].text, /outcome must be one of interview, offer, rejected, no_reply or none/);
});

test("alert and preference tools: the token goes to the box, bodies are JSON, preferences merge", async () => {
  const ALERT_ID = "0b6c3f2e-1d2a-4c5b-8e9f-0a1b2c3d4e5f";
  const alert = { alert_id: ALERT_ID, user_id: "u1", email: "dana@example.com", active: true, filter: { search: "devops" }, created_at: "2026-10-22T09:00:00+00:00" };
  route("/api/me/alerts/", 200, { ...alert, active: false }, { "content-type": "application/json" });
  route("/api/me/alerts", 200, { alerts: [alert] }, { "content-type": "application/json" });
  route("/api/me/profile", 200, { profile: { skills: ["Python"], seniority: null, workplace: ["remote"], country: ["IL"], city: [], israel_only: true,
    cadence: "instant", digest_time: "09:00", digest_tz: "Asia/Jerusalem", digest_day: 0 } }, { "content-type": "application/json" });
  const auth = { authorization: "Bearer " + TOKEN };
  const sent = [];
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => { sent.push({ url: String(url), method: init.method, body: init.body && JSON.parse(init.body), headers: init.headers }); return realFetch(url, init); };
  try {
    const tool = async (name, args) => (await (await post({ jsonrpc: "2.0", id: nextId++, method: "tools/call", params: { name, arguments: args } }, auth)).json()).result;
    const list = await tool("list_alerts", {});
    assert.deepEqual(list.structuredContent, { alerts: [{ id: ALERT_ID, active: true, filter: { search: "devops" }, created_at: "2026-10-22T09:00:00+00:00" }] });
    assert.ok(!JSON.stringify(list).includes("dana@example.com"), "the address isn't passed on to the model");
    await tool("create_alert", { filter: { search: " devops ", country: "IL" } });
    assert.deepEqual([sent.at(-1).method, sent.at(-1).url.replace(BOX_URL, ""), sent.at(-1).body], ["POST", "/api/me/alerts", { filter: { search: "devops", country: "IL" } }]);
    await tool("create_alert", { filter: { search: "devops", salary_min: "30000" } });
    assert.deepEqual(sent.at(-1).body, { filter: { search: "devops", salary_min: "30000", salary_known: "1" } });
    assert.equal(sent.at(-1).headers["content-type"], "application/json");
    assert.equal(sent.at(-1).headers.authorization, "Bearer " + TOKEN);
    const paused = await tool("update_alert", { id: ALERT_ID, active: false });
    assert.equal(paused.structuredContent.active, false);
    assert.deepEqual([sent.at(-1).method, sent.at(-1).url.replace(BOX_URL, ""), sent.at(-1).body], ["PATCH", `/api/me/alerts/${ALERT_ID}`, { active: false }]);
    const gone = await tool("delete_alert", { id: ALERT_ID });
    assert.deepEqual(gone.structuredContent, { id: ALERT_ID, deleted: true });
    assert.equal(sent.at(-1).method, "DELETE");
    for (const [name, args, why] of [["update_alert", { id: "%23apply_profile" }, /alert id/], ["delete_alert", { id: "#token#abcd1234" }, /alert id/],
      ["update_alert", { id: ALERT_ID }, /active, filter or both/], ["create_alert", { filter: { q: "x" } }, /Unknown filter field: q/],
      ["create_alert", { filter: {} }, /at least one field/]]) {
      const before = sent.length;
      const r = await tool(name, args);
      assert.equal(r.isError, true, name);
      assert.match(r.content[0].text, why);
      assert.equal(sent.length, before, "a bad argument never reaches the box");
    }
    const prefs = await tool("update_preferences", { cadence: "daily", skills: ["Python", "Go"] });
    const put = sent.at(-1);
    assert.equal(put.method, "PUT");
    assert.deepEqual(put.body, { skills: ["Python", "Go"], seniority: null, workplace: ["remote"], country: ["IL"], city: [], israel_only: true,
      cadence: "daily", digest_time: "09:00", digest_tz: "Asia/Jerusalem", digest_day: 0 }, "the fields not given go back unchanged");
    assert.equal(prefs.structuredContent.israel_only, true);
    assert.ok(![...store.keys()].some((k) => k.includes("/api/me/")), "nothing personal is in the shared cache");
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("a revoked token asks for sign-in again, and other Authorization headers are ignored", async () => {
  route("/api/me/saved", 401, { error: "unauthorized" });
  const res = await post({ jsonrpc: "2.0", id: 60, method: "tools/call", params: { name: "list_saved_jobs", arguments: {} } }, { authorization: "Bearer " + TOKEN });
  assert.equal(res.status, 401);
  assert.ok(res.headers.get("www-authenticate"));
  assert.match((await res.json()).error.message, /revoked or expired/);
  const other = await post({ jsonrpc: "2.0", id: 61, method: "tools/call", params: { name: "list_saved_jobs", arguments: {} } }, { authorization: "Bearer eyJhbGciOi.some.jwt" });
  assert.equal(other.status, 401);
  assert.match((await other.json()).error.message, /Ocean of Jobs account/);
  assert.ok(!JSON.stringify(points).includes(TOKEN), "the token is never in analytics");
});

test("transport edges: GET, OPTIONS, bad JSON, batches, versions, paths, methods", async () => {
  const get = await worker.fetch(new Request("https://oceanofjobs.com/mcp"), env, ctx);
  assert.equal(get.status, 405);
  const opt = await worker.fetch(new Request("https://oceanofjobs.com/mcp", { method: "OPTIONS" }), env, ctx);
  assert.equal(opt.status, 204);
  assert.equal(opt.headers.get("access-control-allow-origin"), "*");
  assert.equal((await post("{nope")).status, 400);
  assert.equal((await (await post("{nope")).json()).error.code, -32700);
  assert.equal((await post([{ jsonrpc: "2.0", id: 1, method: "ping" }])).status, 400);
  const old = await post({ jsonrpc: "2.0", id: 1, method: "ping" }, { "mcp-protocol-version": "1999-01-01" });
  assert.equal(old.status, 400);
  assert.deepEqual((await old.json()).error, { code: -32022, message: "Unsupported protocol version",
    data: { supported: ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"], requested: "1999-01-01" } });
  assert.equal((await post({ jsonrpc: "2.0", id: 1, method: "ping" }, { "mcp-protocol-version": "2025-06-18" })).status, 200);
  const del = await worker.fetch(new Request("https://oceanofjobs.com/mcp", { method: "DELETE" }), env, ctx);
  assert.equal(del.status, 405, "no sessions to end");
  assert.equal((await (await post({ jsonrpc: "2.0", id: 1, method: "resources/list" })).json()).error.code, -32601);
  assert.equal((await (await post({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "drop_db" } })).json()).error.code, -32602);
  const other = await worker.fetch(new Request("https://oceanofjobs.com/mcpx", { method: "POST", body: "{}" }), env, ctx);
  assert.equal(other.status, 404);
  assert.equal((await post("x".repeat(70000))).status, 413);
  assert.equal(calls.length, 0, "none of these reach the box");
});

test("the same search in any order or spelling is one cache entry and one box request", async () => {
  route("/api/jobs?", 200, { jobs: [job()], total: 1 });
  const a = await call("search_jobs", { query: "Backend  Python", country: "il", workplace: "Hybrid", limit: 5 });
  const b = await call("search_jobs", { limit: 5, workplace: "hybrid", country: "IL", query: "backend python " });
  assert.equal(calls.length, 1);
  assert.equal(a.res.headers.get("x-otj-cache"), "hit=0 miss=1");
  assert.equal(b.res.headers.get("x-otj-cache"), "hit=1 miss=0");
  assert.deepEqual(a.out, b.out);
  const u = new URL(calls[0].url);
  assert.deepEqual([...u.searchParams.keys()], [...u.searchParams.keys()].sort(), "parameters are sorted");
  assert.equal(u.searchParams.get("search"), "backend python");
  assert.equal(u.searchParams.get("workplace"), "hybrid");
  assert.equal(u.searchParams.get("sort"), "relevance");
  assert.equal(u.searchParams.get("limit"), "5");
  assert.equal(calls[0].headers["x-otj-origin-key"], "test-key");
});

test("sort follows the board: relevance with a query, newest without", async () => {
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  await call("search_jobs", { query: "python" });
  await call("search_jobs", { country: "IL" });
  assert.equal(new URL(calls[0].url).searchParams.get("sort"), "relevance");
  assert.equal(new URL(calls[1].url).searchParams.get("sort"), "age");
  assert.equal(new URL(calls[1].url).searchParams.get("limit"), "10", "the default page is 10, not the API's 100");
});

test("salary_min also asks for a known salary unless include_unstated_salary, and salary_disclosed is sent as 1", async () => {
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  await call("search_jobs", { country: "IL", salary_min: 60000 });
  await call("search_jobs", { country: "IL", salary_disclosed: true });
  await call("search_jobs", { country: "IL", salary_disclosed: false });
  const q = calls.map((c) => new URL(c.url).searchParams);
  assert.deepEqual([q[0].get("salary_min"), q[0].get("salary_known"), q[0].get("salary_disclosed")], ["60000", "1", null]);
  assert.deepEqual([q[1].get("salary_known"), q[1].get("salary_disclosed")], [null, "1"]);
  assert.equal(q[2].get("salary_disclosed"), null);
  const bad = await call("search_jobs", { country: "IL", salary_disclosed: "yes" });
  assert.match(bad.result.content[0].text, /salary_disclosed must be true or false/);
  await call("search_jobs", { country: "IL", salary_min: 60000, include_unstated_salary: true });
  const kept = new URL(calls.at(-1).url).searchParams;
  assert.deepEqual([kept.get("salary_min"), kept.get("salary_known")], ["60000", null], "include_unstated_salary keeps listings with no figure");
  const badKeep = await call("search_jobs", { country: "IL", salary_min: 60000, include_unstated_salary: 1 });
  assert.match(badKeep.result.content[0].text, /include_unstated_salary must be true or false/);
});

test("exclude_staffing is sent as 1, and each job says whether a staffing firm posted it", async () => {
  route("/api/jobs?", 200, { jobs: [job({ staffing: true }), job({ id: "b", url: "https://acme.com/b" })], total: 2 });
  const r = await call("search_jobs", { country: "IL", exclude_staffing: true });
  assert.equal(new URL(calls[0].url).searchParams.get("exclude_staffing"), "1");
  assert.deepEqual(r.result.structuredContent.jobs.map((j) => j.staffing), [true, false]);
});

test("caps and bad arguments come back as tool errors the model can read", async () => {
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  for (const [args, pattern] of [
    [{ country: "IL", limit: 26 }, /limit must be/],
    [{ country: "IL", offset: 201 }, /REST API/],
    [{ country: "IL", offset: 1.5 }, /offset must be/],
    [{ country: "IL", seniority: "wizard" }, /seniority must be one of/],
    [{ country: "Israel" }, /two-letter/],
    [{ country: "IL", skills: ["Go"] }, /Unknown argument: skills/],
    [{ salary: 5 }, /Unknown argument: salary/],
    // Measured live: no narrowing filter means a count of every open row
    // and the box's 25s guard. Workplace or seniority alone are not enough.
    [{}, /at least one of query, company, city or country/],
    [{ workplace: "remote", seniority: "senior" }, /at least one of/],
  ]) {
    const { result } = await call("search_jobs", args);
    assert.equal(result.isError, true, JSON.stringify(args));
    assert.match(result.content[0].text, pattern);
  }
  assert.equal(calls.length, 0);
});

test("a busy box is an error, and it is not cached", async () => {
  route("/api/jobs?", 503, { error: "busy" });
  const first = await call("search_jobs", { query: "devops" });
  assert.equal(first.result.isError, true);
  assert.match(first.result.content[0].text, /busy\. Try again in about 30 seconds/);
  await call("search_jobs", { query: "devops" });
  assert.equal(calls.length, 2, "asked again, not served from cache");
  assert.equal(store.size, 0);
});

test("a busy reply passes on the box's Retry-After", async () => {
  route("/api/jobs?", 503, { error: "busy" }, { ...PUBLIC, "retry-after": "5" });
  const { result } = await call("search_jobs", { query: "devops" });
  assert.match(result.content[0].text, /Try again in about 5 seconds\./);
});

test("only public 200 JSON answers are stored", async () => {
  const cases = [
    [200, { ...PUBLIC, "cache-control": "private, max-age=60" }],
    [200, { ...PUBLIC, "cache-control": "public, no-store" }],
    [200, { ...PUBLIC, "set-cookie": "a=b" }],
    [200, { "content-type": "text/html", "cache-control": "public, max-age=60" }],
    [200, { "content-type": "application/json" }],
  ];
  for (const [status, headers] of cases) {
    routes = [];
    route("/api/jobs/", status, headers["content-type"] === "text/html" ? "<html>" : job(), headers);
    await call("get_job", { id: "67ff4ef965d91ef7" });
  }
  assert.equal(store.size, 0);
  routes = [];
  route("/api/jobs/", 404, { error: "no job" });
  const missing = await call("get_job", { id: "67ff4ef965d91ef7" });
  assert.equal(missing.result.isError, true);
  assert.match(missing.result.content[0].text, /No job with id/);
  assert.equal(store.size, 0, "a 404 is not stored either");
});

test("TTL follows s-maxage, is capped at 300s, and expires", async () => {
  route("/api/jobs/aaaa", 200, job({ id: "aaaa" }), { ...PUBLIC, "cache-control": "public, max-age=60, s-maxage=180" });
  route("/api/jobs/bbbb", 200, job({ id: "bbbb" }), { ...PUBLIC, "cache-control": "public, max-age=900" });
  await call("get_job", { id: "aaaa" });
  await call("get_job", { id: "bbbb" });
  const ccs = [...store.values()].map((e) => e.cc);
  assert.deepEqual(ccs, ["public, max-age=180", "public, max-age=300"]);
  clock += 179 * 1000;
  await call("get_job", { id: "aaaa" });
  assert.equal(calls.length, 2, "still fresh at 179s");
  clock += 2 * 1000;
  await call("get_job", { id: "aaaa" });
  assert.equal(calls.length, 3, "fetched again after 180s");
});

test("the origin limiter stops misses but cached answers still serve", async () => {
  route("/api/jobs/", 200, job());
  await call("get_job", { id: "67ff4ef965d91ef7" });
  limiterOpen = false;
  const cached = await call("get_job", { id: "67ff4ef965d91ef7" });
  assert.equal(cached.result.isError, false);
  const fresh = await call("get_job", { id: "ffff000011112222" });
  assert.equal(fresh.result.isError, true);
  assert.match(fresh.result.content[0].text, /too many/);
  assert.equal(calls.length, 1);
  assert.equal(points.at(-1).blobs[2], "limited");
});

test("lifetime is computed, prominent, and the permalink comes before the ATS link", async () => {
  route("/api/jobs?", 200, { jobs: [job(), job({ id: "c1", url: "https://boards.greenhouse.io/acme/jobs/2", closed_at: "2026-10-12T00:00:00+00:00", first_seen: "2026-10-02T00:00:00+00:00" })], total: 2 });
  const { out } = await call("search_jobs", { query: "backend" });
  const [open, closed] = out.jobs;
  assert.deepEqual(Object.keys(open).slice(0, 7), ["id", "title", "company", "company_domain", "lifetime", "url", "apply_url"]);
  assert.equal(open.lifetime.status, "open");
  assert.equal(open.lifetime.days_listed, 10);
  assert.match(open.lifetime.summary, /^Open: posted by the employer on 2026-10-01 \(18 days ago\), first seen by Ocean of Jobs 2026-10-09 \(10 days listed\), last seen 2026-10-18\.$/);
  assert.equal(open.lifetime.days_since_posted, 18);
  assert.equal(open.lifetime.reappeared_at, null);
  assert.equal(closed.lifetime.status, "closed");
  assert.equal(closed.lifetime.days_listed, 10, "a closed job counts to its closing, not to today");
  assert.equal(open.url, "https://oceanofjobs.com/job/67ff4ef965d91ef7?ref=mcp");
  assert.equal(open.apply_url, "https://boards.greenhouse.io/acme/jobs/1");
  assert.equal(open.salary, "₪30K–40K a month (estimate)");
  assert.equal(out.more, null);
  const text = (await call("search_jobs", { query: "backend" })).result.content[0].text;
  assert.ok(text.indexOf('"url"') < text.indexOf('"apply_url"'));
});

test("a listing that came back says so, and only from reopened_at", async () => {
  route("/api/jobs?", 200, { jobs: [
    job({ id: "r1", reopened_at: "2026-10-15T00:00:00+00:00", first_seen: "2026-06-01T00:00:00+00:00" }),
    job({ id: "o1", url: "https://x/old", first_seen: "2026-01-01T00:00:00+00:00" }),
  ], total: 2 });
  const [back, old] = (await call("search_jobs", { country: "IL" })).out.jobs;
  assert.equal(back.lifetime.reappeared_at, "2026-10-15T00:00:00+00:00");
  assert.match(back.lifetime.summary, /Seen again on 2026-10-15 after at least two days missing from the board\.$/);
  assert.equal(old.lifetime.reappeared_at, null, "an old first_seen alone is not a return");
  assert.doesNotMatch(old.lifetime.summary, /Seen again/);
});

test("a quiet board's check time is the board's, and a failed read claims nothing", async () => {
  route("/api/jobs?", 200, { jobs: [
    job({ id: "q1", last_seen: "2026-10-07T09:13:07+00:00", first_seen: "2026-10-01T00:00:00+00:00",
          confirmed_open_at: "2026-10-18T05:40:12+00:00" }),
    job({ id: "f1", url: "https://x/f1", last_seen: "2026-10-07T09:13:07+00:00", confirmed_open_at: null }),
  ], total: 2 });
  const [quiet, failed] = (await call("search_jobs", { country: "IL" })).out.jobs;
  assert.equal(quiet.lifetime.confirmed_open_at, "2026-10-18T05:40:12+00:00");
  assert.equal(quiet.lifetime.last_seen, "2026-10-07T09:13:07+00:00", "last_seen is passed through unchanged");
  assert.match(quiet.lifetime.summary, /still listed on the employer's board as of 2026-10-18 05:40 UTC\.$/);
  assert.equal(failed.lifetime.confirmed_open_at, null);
  assert.match(failed.lifetime.summary, /last seen 2026-10-07\.$/);
  assert.doesNotMatch(failed.lifetime.summary, /still listed/);
  assert.doesNotMatch(failed.lifetime.summary, /may have closed/, "a failed read alone is not stale");
});

test("a failed read keeps the last good read and says the read failed (#131)", async () => {
  route("/api/jobs?", 200, { jobs: [
    job({ id: "e1", first_seen: "2026-10-01T00:00:00+00:00", confirmed_open_at: "2026-10-18T05:40:12+00:00",
          board_error: "HTTP 429 challenge" }),
  ], total: 1 });
  const [e] = (await call("search_jobs", { country: "IL" })).out.jobs;
  assert.equal(e.lifetime.confirmed_open_at, "2026-10-18T05:40:12+00:00");
  assert.match(e.lifetime.summary, /as of 2026-10-18 05:40 UTC\. The latest read of the employer's board failed\.$/);
});

test("a listing on a board unread for days says so, and get_job passes stale through", async () => {
  const stale = { id: "s1", url: "https://x/s1", last_seen: "2026-10-07T09:13:07+00:00", confirmed_open_at: null,
                  confidence: "stale", board_checked_at: "2026-10-07T09:13:07+00:00" };
  route("/api/jobs?", 200, { jobs: [job(stale)], total: 1 });
  const [s] = (await call("search_jobs", { country: "IL" })).out.jobs;
  assert.match(s.lifetime.summary, /last seen 2026-10-07\. The employer's board has not been read since 2026-10-07, so this listing may have closed\.$/);
  route("/api/jobs/s1", 200, job(stale));
  const got = (await call("get_job", { id: "s1" })).out;
  assert.equal(got.confidence, "stale");
  assert.match(got.lifetime.summary, /may have closed/);
});

test("reposted follows the board's rule: Workday re-dated counts, Greenhouse never does", async () => {
  const dates = { first_seen: "2026-09-05T00:00:00+00:00", posted_at: "2026-10-17T00:00:00+00:00" };
  route("/api/jobs?", 200, { jobs: [
    job({ id: "w1", ats: "workday", url: "https://x/w1", ...dates, first_posted_at: "2026-09-01T00:00:00+00:00", reposts: 1 }),
    job({ id: "g1", ats: "greenhouse", url: "https://x/g1", ...dates }),
    job({ id: "n1", ats: "lever", url: "https://x/n1", first_seen: "2026-10-09T00:00:00+00:00", posted_at: "2026-10-15T00:00:00+00:00" }),
  ], total: 3 });
  const [wd, gh, near] = (await call("search_jobs", { country: "IL" })).out.jobs;
  assert.equal(wd.lifetime.reposted, true);
  assert.equal(wd.lifetime.first_posted_at, "2026-09-01T00:00:00+00:00");
  assert.match(wd.lifetime.summary, /The employer re-dated it on 2026-10-17\.$/);
  assert.equal(gh.lifetime.reposted, false, "Greenhouse dates are skipped, as isReposted does");
  assert.doesNotMatch(gh.lifetime.summary, /re-dated/);
  assert.equal(near.lifetime.reposted, false, "6 days is inside the 7-day gap");
  assert.equal(near.lifetime.first_posted_at, null);
  assert.match(near.lifetime.summary, /^Open: first seen 2026-10-09 /, "an employer date after first_seen does not lead");
  assert.equal(near.lifetime.days_since_posted, near.lifetime.days_listed);
});

test("a board read for the first time leads with the employer's earlier date (#140)", async () => {
  // Check Point's shape: the employer's date months before our first sighting.
  route("/api/jobs?", 200, { jobs: [job({ id: "cp1", ats: "smartrecruiters", posted_at: "2026-07-16T00:00:00+00:00",
    first_seen: "2026-10-19T00:00:00+00:00" })], total: 1 });
  const [cp] = (await call("search_jobs", { country: "IL" })).out.jobs;
  assert.equal(cp.lifetime.days_listed, 0, "days_listed still counts from first_seen");
  assert.ok(cp.lifetime.days_since_posted >= 95, String(cp.lifetime.days_since_posted));
  assert.match(cp.lifetime.summary, /^Open: posted by the employer on 2026-07-16 \(\d+ days ago\), first seen by Ocean of Jobs 2026-10-19 \(0 days listed\)/);
  assert.equal(cp.lifetime.reposted, false);
});

test("paging hints stop at the offset cap", async () => {
  route("/api/jobs?", 200, { jobs: Array.from({ length: 25 }, (_, i) => job({ id: "j" + i })), total: 900 });
  assert.match((await call("search_jobs", { country: "IL", limit: 25 })).out.more, /offset 25\./);
  assert.match((await call("search_jobs", { country: "IL", limit: 25, offset: 200 })).out.more, /REST API/);
});

test("get_job cuts long descriptions and says so; a missing one is null", async () => {
  route("/api/jobs/long", 200, job({ id: "long", description: "## Role\n" + "x".repeat(7000), department: "R&D", confidence: "verified" }));
  route("/api/jobs/none", 200, job({ id: "none", description: null }));
  const long = (await call("get_job", { id: "long" })).out;
  assert.equal(long.description_truncated, true);
  assert.ok(long.description.length < 6100);
  assert.match(long.description, /full text is at url/);
  assert.equal(long.confidence, "verified");
  const none = (await call("get_job", { id: "none" })).out;
  assert.equal(none.description, null);
  assert.equal(none.description_truncated, false);
  assert.equal(none.automation_opt_out, false);
  route("/api/jobs/optout", 200, job({ id: "optout", description: "Automated applications will not be considered.", automation_opt_out: true }));
  assert.equal((await call("get_job", { id: "optout" })).out.automation_opt_out, true);
  const bad = await call("get_job", { id: "../companies" });
  assert.equal(bad.result.isError, true);
  assert.equal(calls.length, 3);
});

test("get_company finds by name, lists other matches, and skips the lookup for a domain", async () => {
  route("/api/companies/search?", 200, { companies: [{ value: "wix.com", n: 76, name: "Wix" }, { value: "wix2.com", n: 76, name: "Wix" }] });
  route("/api/companies/wix.com", 200, { domain: "wix.com", name: "Wix", ats: "smartrecruiters", open_jobs: 76, new_jobs_7d: 17, tracked_since: "2026-09-01T15:53:12+00:00", history: [] }, { ...PUBLIC, "cache-control": "public, max-age=300, s-maxage=180" });
  route("/api/jobs?", 200, { jobs: [job({ company_domain: "wix.com", company_name: "Wix" })], total: 76 });
  const { out } = await call("get_company", { company: "Wix" });
  assert.equal(out.domain, "wix.com");
  assert.equal(out.url, "https://oceanofjobs.com/company/wix.com?ref=mcp");
  assert.equal(out.open_jobs, 76);
  assert.deepEqual(out.other_matches, [{ domain: "wix2.com", name: "Wix", open_jobs: 76 }]);
  assert.equal(out.newest_jobs.length, 1);
  assert.ok(!("history" in out));
  calls = [];
  store.clear();
  await call("get_company", { company: "wix.com" });
  assert.ok(calls.every((c) => !c.url.includes("/companies/search")));
});

test("get_company points an acquired company with nothing open to its buyer", async () => {
  route("/api/companies/cyberark.com", 200, { domain: "cyberark.com", name: "CyberArk", ats: "workable", open_jobs: 0, new_jobs_7d: 0, tracked_since: null });
  route("/api/companies/paloaltonetworks.com", 200, { domain: "paloaltonetworks.com", name: "Palo Alto Networks", ats: "workday", open_jobs: 900 });
  route("/api/jobs?company=paloaltonetworks.com", 200, { jobs: [job()], total: 36 });
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  const { out } = await call("get_company", { company: "cyberark.com" });
  assert.equal(out.open_jobs, 0);
  assert.deepEqual(out.acquired_by, {
    domain: "paloaltonetworks.com", name: "Palo Alto Networks", open_jobs_mentioning: 36,
    url: "https://oceanofjobs.com/board?company=paloaltonetworks.com&search=cyberark&ref=mcp",
  });
  assert.equal(out.note, "CyberArk is now part of Palo Alto Networks. 36 open Palo Alto Networks listings mention CyberArk.");
  const asked = new URL(calls.find((c) => c.url.includes("/api/jobs?company=paloaltonetworks.com")).url).searchParams;
  assert.equal(asked.get("search"), "cyberark");
});

test("get_company says nothing about a buyer while the company still has listings, or for one not in the map", async () => {
  route("/api/companies/cyberark.com", 200, { domain: "cyberark.com", name: "CyberArk", ats: "workable", open_jobs: 3, new_jobs_7d: 0, tracked_since: null });
  route("/api/companies/quiet.com", 200, { domain: "quiet.com", name: "Quiet", ats: "greenhouse", open_jobs: 0, new_jobs_7d: 0, tracked_since: null });
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  for (const company of ["cyberark.com", "quiet.com"]) {
    const { out } = await call("get_company", { company });
    assert.equal(out.acquired_by, null);
    assert.equal(out.note, null);
  }
  assert.ok(calls.every((c) => !c.url.includes("paloaltonetworks")));
});

test("search_jobs resolves a company name to its domain", async () => {
  route("/api/companies/search?", 200, { companies: [{ value: "wix.com", n: 76, name: "Wix" }] });
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  await call("search_jobs", { company: "Wix" });
  assert.equal(new URL(calls.at(-1).url).searchParams.get("company"), "wix.com");
  const none = await (async () => { routes = []; route("/api/companies/search?", 200, { companies: [] }); return call("search_jobs", { company: "Nobody Inc" }); })();
  assert.equal(none.result.isError, true);
});

test("a partial name match says which company was used, an exact one says nothing", async () => {
  const found = [{ value: "dealertire.com", n: 305, name: "Dent Wizard International", match: 3 },
    { value: "chesswizards.com", n: 9, name: null, match: 3 }, { value: "x.com", n: 1, name: "X", match: 3 }];
  route("/api/companies/search?", 200, { companies: found });
  route("/api/companies/dealertire.com", 200, { domain: "dealertire.com", name: "Dent Wizard International", ats: "workday", open_jobs: 305, new_jobs_7d: 0, tracked_since: null });
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  const want = "\"wizz\" only partly matched, so this used Dent Wizard International (dealertire.com). " +
    "Other matches: chesswizards.com (chesswizards.com), X (x.com). Pass a domain to pick one.";
  assert.equal((await call("search_jobs", { company: "wizz" })).out.note, want);
  assert.equal((await call("get_company", { company: "wizz" })).out.note, want);
  routes = [];
  route("/api/companies/search?", 200, { companies: [{ ...found[0], match: 0 }, found[1]] });
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  assert.equal((await call("search_jobs", { company: "dent wizard" })).out.note, null);
});

test("search_jobs says when a company domain is not tracked, and only then", async () => {
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  route("/api/companies/checklyhq.com", 404, null);
  route("/api/companies/quiet.com", 200, { domain: "quiet.com", name: "Quiet", ats: "greenhouse", open_jobs: 0, new_jobs_7d: 0, tracked_since: null });
  const unknown = await call("search_jobs", { company: "checklyhq.com" });
  assert.equal(unknown.out.total, 0);
  assert.match(unknown.out.note, /doesn't track the domain checklyhq\.com/);
  assert.match(unknown.out.note, /company "checklyhq"/);
  assert.match(unknown.result.content[0].text, /doesn't track/);
  const quiet = await call("search_jobs", { company: "quiet.com" });
  assert.equal(quiet.out.note, null);
  assert.ok(calls.some((c) => c.url.includes("/api/companies/quiet.com")));
  calls = [];
  routes = [];
  route("/api/jobs?", 200, { jobs: [job()], total: 1 });
  assert.equal((await call("search_jobs", { company: "acme.com" })).out.note, null);
  assert.ok(calls.every((c) => !c.url.includes("/api/companies/")));
  const missing = await (async () => { route("/api/companies/nope.com", 404, null); return call("get_company", { company: "nope.com" }); })();
  assert.match(missing.result.content[0].text, /doesn't track the domain nope\.com/);
});

test("structured output carries every required field of its outputSchema", async () => {
  const tools = (await (await post({ jsonrpc: "2.0", id: 9, method: "tools/list" })).json()).result.tools;
  const schema = Object.fromEntries(tools.map((t) => [t.name, t.outputSchema]));
  route("/api/companies/search?", 200, { companies: [{ value: "acme.com", n: 1, name: "Acme" }] });
  route("/api/companies/acme.com", 200, { domain: "acme.com", name: "Acme", ats: "greenhouse", open_jobs: 1, new_jobs_7d: 1, tracked_since: null });
  route("/api/jobs/", 200, job({ description: "text", department: null, confidence: "verified" }));
  route("/api/jobs?", 200, { jobs: [job()], total: 1 });
  for (const [name, args] of [["search_jobs", { query: "x" }], ["get_job", { id: "67ff4ef965d91ef7" }], ["get_company", { company: "Acme" }]]) {
    const { out } = await call(name, args);
    for (const k of schema[name].required) assert.ok(k in out, `${name} is missing ${k}`);
    const items = schema[name].properties.jobs || schema[name].properties.newest_jobs;
    if (items) for (const j of out.jobs || out.newest_jobs) for (const k of items.items.required) assert.ok(k in j, `${name} job is missing ${k}`);
  }
});

test("rows that are one posting fold into one result, and paging still follows the API", async () => {
  const ats = "https://jobs.example.com/acme/1";
  route("/api/jobs?", 200, { jobs: [
    job({ id: "a", url: ats, location: "Israel: Tel Aviv" }),
    job({ id: "b", url: ats, location: "Israel: Jerusalem" }),
    job({ id: "c", url: ats.toUpperCase().replace("HTTPS://", "https://"), location: "Israel: Tel Aviv" }),
    job({ id: "d", url: "https://jobs.example.com/acme/2" }),
  ], total: 40 });
  const { out } = await call("search_jobs", { country: "IL", limit: 4 });
  assert.deepEqual(out.jobs.map((j) => j.id), ["a", "d"]);
  assert.deepEqual(out.jobs[0].other_locations, ["Israel: Jerusalem"]);
  assert.deepEqual(out.jobs[1].other_locations, []);
  assert.equal(out.duplicates_folded, 2);
  assert.match(out.more, /offset 4\./, "the next page starts after the four rows the API sent, not the two kept");
});

test("copies of one template fold too, a different description does not", async () => {
  route("/api/jobs?", 200, { jobs: [
    job({ id: "a", url: "https://x/1", title: "HR Service Delivery Associate", location: "", description_sha: "s1" }),
    job({ id: "b", url: "https://x/2", title: "HR Service Delivery Associate ", location: "Bengaluru", description_sha: "s1" }),
    job({ id: "c", url: "https://x/3", title: "HR Service Delivery Associate", description_sha: "s2" }),
    job({ id: "d", url: "https://x/4", title: "HR Service Delivery Associate", description_sha: null }),
    job({ id: "e", url: "https://x/5", title: "HR Service Delivery Associate", company_domain: "other.com", description_sha: "s1" }),
  ], total: 5 });
  const { out } = await call("search_jobs", { company: "acme.com", limit: 5 });
  assert.deepEqual(out.jobs.map((j) => j.id), ["a", "c", "d", "e"]);
  assert.deepEqual(out.jobs[0].other_locations, ["Bengaluru"]);
  assert.equal(out.duplicates_folded, 1);
});

test("analytics rows hold the method, tool and outcome, never the arguments", async () => {
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  await call("search_jobs", { query: "secret project" });
  const p = points.at(-1);
  assert.deepEqual(p.blobs.slice(0, 3), ["tools/call", "search_jobs", "ok"]);
  assert.ok(!JSON.stringify(p).includes("secret"));
  assert.equal(p.doubles[2], 1, "one miss");
  assert.deepEqual(p.doubles.slice(4), [0, 0], "a search records its matches and jobs returned");
  await call("get_job", { id: "zzzz" });
  assert.deepEqual(points.at(-1).doubles.slice(4), [-1, -1], "other calls record -1");
});

test.after(() => { Date.now = realNow; });


test("the account tools added with the new permissions call the right routes, and the agent keeps what isn't given", async () => {
  const J = { "content-type": "application/json" };
  route("/api/me/dashboard", 200, { computed_at: "2026-11-24T06:00:00Z", matches_seen_at: "2026-11-23T06:00:00+00:00", matches: [{ id: "67ff4ef965d91ef7", title: "SRE", company_name: "Wix", company_domain: "wix.com", skills: "Go,AWS", match_score: 2, salary_text: "$16K - $22K", salary_is_estimate: 1, new: false },
    { id: "9ff7ca81f2377995", title: "Engineer", company_name: "Northrop", skills: "Go", match_score: 1, salary_text: "$120,000 - $150,000 a year", salary_is_estimate: 0, new: true }] }, J);
  route("/api/me/hidden/", 204, null, J);
  route("/api/companies/search", 200, { companies: [{ value: "wix.com", name: "Wix", n: 40 }] }, J);
  route("/api/me/apply/summary", 200, { plan: "pro", used: 3, remaining: 47 }, J);
  route("/api/me/apply/needs", 200, { needs: [{ job_id: "67ff4ef965d91ef7", title: "SRE", company: "Wix", link: "x", questions: ["Why Wix?"], drafts: {} }] }, J);
  route("/api/me/apply/answers", 204, null, J);
  route("/api/me/apply/profile", 200, { profile: { work: { notice_period: "30 days" } } }, J);
  route("/api/me/apply/agent", 200, { agent: { version: 4, style: { tone: "plain" }, topics: {}, facts: [{ text: "Led five engineers." }], never_claim: ["clearance"] } }, J);
  const auth = { authorization: "Bearer " + TOKEN };
  const sent = [];
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => { sent.push({ url: String(url).replace(BOX_URL, ""), method: init.method, body: init.body && JSON.parse(init.body) }); return realFetch(url, init); };
  try {
    const tool = async (name, args) => (await (await post({ jsonrpc: "2.0", id: nextId++, method: "tools/call", params: { name, arguments: args } }, auth)).json()).result;
    const m = await tool("get_best_matches", { limit: 5 });
    assert.deepEqual(m.structuredContent.matches[0].job_skills, ["Go", "AWS"]);
    assert.equal(m.structuredContent.matches[0].skills_shared, 2);
    assert.equal(m.structuredContent.matches[0].salary, "$16K - $22K a month (estimate)");
    assert.equal(m.structuredContent.matches[1].salary, "$120,000 - $150,000 a year", "an employer's figure is left as written");
    assert.equal(m.structuredContent.matches_seen_at, "2026-11-23T06:00:00+00:00");
    assert.equal(m.structuredContent.matches[0].company_domain, "wix.com");
    const fresh = await tool("get_best_matches", { new_only: true });
    assert.deepEqual(fresh.structuredContent.matches.map((j) => [j.id, j.new]), [["9ff7ca81f2377995", true]], "new_only keeps the new ones");
    assert.equal((await tool("get_best_matches", { new_only: "yes" })).isError, true);
    assert.deepEqual((await tool("hide_job", { id: "67ff4ef965d91ef7" })).structuredContent, { id: "67ff4ef965d91ef7", hidden: true });
    assert.deepEqual([sent.at(-1).method, sent.at(-1).url], ["PUT", "/api/me/hidden/job/67ff4ef965d91ef7"]);
    assert.deepEqual((await tool("hide_company", { company: "Wix" })).structuredContent, { domain: "wix.com", name: "Wix", hidden: true }, "a name is looked up");
    assert.deepEqual([sent.at(-1).method, sent.at(-1).url], ["PUT", "/api/me/hidden/company/wix.com"]);
    assert.deepEqual((await tool("unhide", { company: "Monday.com" })).structuredContent, { domain: "monday.com", name: null, hidden: false });
    assert.deepEqual([sent.at(-1).method, sent.at(-1).url], ["DELETE", "/api/me/hidden/company/monday.com"]);
    await tool("unhide", { id: "67ff4ef965d91ef7" });
    assert.deepEqual([sent.at(-1).method, sent.at(-1).url], ["DELETE", "/api/me/hidden/job/67ff4ef965d91ef7"]);
    assert.equal((await tool("unhide", {})).isError, true, "unhide needs one of id or company");
    assert.equal((await tool("unhide", { id: "67ff4ef965d91ef7", company: "wix.com" })).isError, true, "and not both");
    assert.equal((await tool("get_plan_usage", {})).structuredContent.remaining, 47);
    assert.deepEqual((await tool("list_needs_attention", {})).structuredContent.needs[0].questions, ["Why Wix?"]);
    await tool("answer_question", { question: "Why Wix?", answer: "I use it daily.", job_id: "67ff4ef965d91ef7" });
    assert.deepEqual([sent.at(-1).method, sent.at(-1).url, sent.at(-1).body], ["POST", "/api/me/apply/answers", { question: "Why Wix?", answer: "I use it daily.", job_id: "67ff4ef965d91ef7" }]);
    await tool("update_auto_apply_settings", { work: { notice_period: "14 days" } });
    assert.deepEqual([sent.at(-1).method, sent.at(-1).url, sent.at(-1).body], ["PUT", "/api/me/apply/profile", { profile: { work: { notice_period: "14 days" } } }]);
    await tool("update_ai_agent", { never_claim: ["clearance", "a PhD"] });
    assert.deepEqual([sent.at(-1).method, sent.at(-1).url, sent.at(-1).body], ["PUT", "/api/me/apply/agent",
      { version: 4, style: { tone: "plain" }, topics: {}, facts: [{ text: "Led five engineers." }], never_claim: ["clearance", "a PhD"] }]);
    const bad = await tool("get_best_matches", { limit: 99 });
    assert.equal(bad.isError, true);
  } finally {
    globalThis.fetch = realFetch;
  }
});

// Revision 2026-07-28: no initialize, the version and capabilities ride
// in every request's _meta, and the headers repeat them.
const META = {
  "io.modelcontextprotocol/protocolVersion": "2026-07-28",
  "io.modelcontextprotocol/clientInfo": { name: "modern-client", version: "1" },
  "io.modelcontextprotocol/clientCapabilities": {},
};

// A header given as null is left out.
async function modern(method, params = {}, headers = {}, meta = META) {
  const h = { "mcp-protocol-version": meta["io.modelcontextprotocol/protocolVersion"], "mcp-method": method,
    ...(params.name ? { "mcp-name": params.name } : {}), ...headers };
  const res = await post({ jsonrpc: "2.0", id: nextId++, method, params: { ...params, _meta: meta } },
    Object.fromEntries(Object.entries(h).filter(([, v]) => v !== null && v !== undefined)));
  return { res, body: res.status === 202 ? null : await res.json() };
}

test("2026-07-28: server/discover lists every version, the capabilities and the server, with cache hints", async () => {
  const { res, body } = await modern("server/discover");
  assert.equal(res.status, 200);
  const r = body.result;
  assert.equal(r.resultType, "complete");
  assert.deepEqual(r.supportedVersions, ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"]);
  assert.deepEqual(r.capabilities, { tools: {} });
  assert.match(r.instructions, /first_seen/);
  assert.ok(Number.isInteger(r.ttlMs) && r.ttlMs >= 0);
  assert.equal(r.cacheScope, "public");
  assert.equal(r._meta["io.modelcontextprotocol/serverInfo"].name, "oceanofjobs");
  assert.equal(points.at(-1).blobs[3], "modern-client", "the client's name is counted from _meta");
});

test("2026-07-28: tools/list is the same 26 tools in the same order, with cache hints", async () => {
  const legacy = (await (await post({ jsonrpc: "2.0", id: 3, method: "tools/list" })).json()).result;
  const a = (await modern("tools/list")).body.result;
  const b = (await modern("tools/list")).body.result;
  assert.equal(a.resultType, "complete");
  assert.equal(a.tools.length, 29);
  assert.deepEqual(a.tools, legacy.tools);
  assert.deepEqual(a.tools.map((t) => t.name), b.tools.map((t) => t.name), "deterministic order");
  assert.ok(Number.isInteger(a.ttlMs) && a.ttlMs >= 0);
  assert.equal(a.cacheScope, "public");
  assert.equal(a._meta["io.modelcontextprotocol/serverInfo"].version, legacy._meta["io.modelcontextprotocol/serverInfo"].version);
});

test("2026-07-28: tools/call works with Mcp-Name plain or base64, and the result is complete", async () => {
  route("/api/jobs?", 200, { jobs: [job()], total: 1 });
  const plain = await modern("tools/call", { name: "search_jobs", arguments: { query: "backend" } });
  assert.equal(plain.res.status, 200);
  assert.equal(plain.body.result.resultType, "complete");
  assert.equal(plain.body.result.isError, false);
  assert.equal(plain.body.result.structuredContent.total, 1);
  const b64 = await modern("tools/call", { name: "search_jobs", arguments: { query: "backend" } },
    { "mcp-name": "=?base64?" + btoa("search_jobs") + "?=" });
  assert.equal(b64.res.status, 200);
  assert.deepEqual(b64.body.result.structuredContent, plain.body.result.structuredContent);
  const err = await modern("tools/call", { name: "search_jobs", arguments: {} });
  assert.equal(err.body.result.resultType, "complete", "a tool error is still a complete result");
  assert.equal(err.body.result.isError, true);
});

test("2026-07-28: an unsupported version is a 400 listing the supported ones, and a retry with one of them works", async () => {
  const future = { ...META, "io.modelcontextprotocol/protocolVersion": "2027-03-30" };
  const { res, body } = await modern("tools/list", {}, {}, future);
  assert.equal(res.status, 400);
  assert.equal(body.error.code, -32022);
  assert.deepEqual(body.error.data, { supported: ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"], requested: "2027-03-30" });
  const retry = await modern("tools/list", {}, {}, { ...future, "io.modelcontextprotocol/protocolVersion": body.error.data.supported[0] });
  assert.equal(retry.res.status, 200);
  assert.equal(retry.body.result.tools.length, 29);
});

test("2026-07-28: headers that are missing or differ from the body are refused before anything runs", async () => {
  route("/api/jobs?", 200, { jobs: [], total: 0 });
  const search = { name: "search_jobs", arguments: { query: "x" } };
  for (const [why, params, headers] of [
    ["no MCP-Protocol-Version", {}, { "mcp-protocol-version": null }],
    ["MCP-Protocol-Version differs from _meta", {}, { "mcp-protocol-version": "2025-11-25" }],
    ["no Mcp-Method", {}, { "mcp-method": null }],
    ["Mcp-Method differs", {}, { "mcp-method": "tools/call" }],
    ["no Mcp-Name on tools/call", search, { "mcp-name": null }],
    ["Mcp-Name differs", search, { "mcp-name": "get_job" }],
    ["Mcp-Name base64 of another name", search, { "mcp-name": "=?base64?" + btoa("get_job") + "?=" }],
    ["Mcp-Name bad base64", search, { "mcp-name": "=?base64?%%%?=" }],
  ]) {
    const { res, body } = await modern(params.name ? "tools/call" : "tools/list", params, headers);
    assert.equal(res.status, 400, why);
    assert.equal(body.error.code, -32020, why);
  }
  assert.equal(calls.length, 0, "nothing reached the box");
});

test("2026-07-28: _meta without the version or the capabilities is invalid params", async () => {
  const noCaps = { ...META };
  delete noCaps["io.modelcontextprotocol/clientCapabilities"];
  const a = await modern("tools/list", {}, {}, noCaps);
  assert.equal(a.res.status, 400);
  assert.equal(a.body.error.code, -32602);
  const b = await post({ jsonrpc: "2.0", id: 5, method: "server/discover" }, { "mcp-protocol-version": "2026-07-28", "mcp-method": "server/discover" });
  assert.equal(b.status, 400);
  assert.equal((await b.json()).error.code, -32602);
});

test("2026-07-28: ping, initialize and unknown methods are a 404 method-not-found; the old revisions keep ping", async () => {
  for (const m of ["ping", "initialize", "resources/list", "logging/setLevel"]) {
    const { res, body } = await modern(m);
    assert.equal(res.status, 404, m);
    assert.equal(body.error.code, -32601, m);
  }
  assert.equal((await post({ jsonrpc: "2.0", id: 6, method: "ping" }, { "mcp-protocol-version": "2025-11-25" })).status, 200);
});

test("2026-07-28: account tools still ask for sign-in, by 401 or, for ChatGPT, in the result", async () => {
  const claude = await modern("tools/call", { name: "list_saved_jobs", arguments: {} });
  assert.equal(claude.res.status, 401);
  assert.match(claude.res.headers.get("www-authenticate"), /resource_metadata="https:\/\/oceanofjobs\.com\/\.well-known\/oauth-protected-resource\/mcp", scope="account"$/);
  const chatgpt = await modern("tools/call", { name: "list_saved_jobs", arguments: {} }, { "user-agent": "openai-mcp/1.0.0" });
  assert.equal(chatgpt.res.status, 200);
  const r = chatgpt.body.result;
  assert.equal(r.resultType, "complete");
  assert.equal(r.isError, true);
  assert.match(r._meta["mcp/www_authenticate"][0], /^Bearer error="invalid_token"/);
  assert.equal(r._meta["io.modelcontextprotocol/serverInfo"].name, "oceanofjobs");
  assert.equal(calls.length, 0);
});

test("2026-07-28: a session id is ignored and never sent back, and notifications still get 202", async () => {
  const { res } = await modern("tools/list", {}, { "mcp-session-id": "abc", "last-event-id": "7" });
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("mcp-session-id"), null);
  const note = await post({ jsonrpc: "2.0", method: "notifications/cancelled", params: { _meta: META } },
    { "mcp-protocol-version": "2026-07-28", "mcp-method": "notifications/cancelled" });
  assert.equal(note.status, 202);
  const opt = await worker.fetch(new Request("https://oceanofjobs.com/mcp", { method: "OPTIONS" }), env, ctx);
  assert.match(opt.headers.get("access-control-allow-headers"), /mcp-method, mcp-name/);
});

test("every tool has the title and explicit hints the Claude and ChatGPT directories check", async () => {
  const tools = (await modern("tools/list")).body.result.tools;
  for (const t of tools) {
    assert.ok(t.title && t.annotations.title, t.name);
    for (const h of ["readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"]) assert.equal(typeof t.annotations[h], "boolean", `${t.name} ${h}`);
    if (t.annotations.readOnlyHint) assert.equal(t.annotations.destructiveHint, false, t.name);
  }
});

// queue_for_auto_apply holds every job until the user says yes to it.
const JOB_ID = "67ff4ef965d91ef7";
const OTHER_TOKEN = "ooj_dTI.9a8b7c6d.zyxwvutsrqponmlkjihgfedcba987654";

function confirmRoutes() {
  route("/api/me/apply/queue/", 204, null);
  route("/api/jobs/", 200, job());
}

async function queueCall(args, token = TOKEN, extra = {}) {
  const res = await post({ jsonrpc: "2.0", id: nextId++, method: "tools/call", params: { name: "queue_for_auto_apply", arguments: args, ...extra } },
    { authorization: "Bearer " + token });
  return (await res.json()).result;
}

const puts = () => calls.filter((c) => c.method === "PUT");

test("confirm: a first call queues nothing and returns the job with a 2 minute token", async () => {
  confirmRoutes();
  const r = await queueCall({ id: JOB_ID });
  assert.equal(r.isError, false);
  const out = r.structuredContent;
  assert.equal(out.queued, false);
  assert.deepEqual([out.title, out.company, out.location, out.apply_url], ["Backend Engineer", "Acme", "Tel Aviv, Israel", "https://boards.greenhouse.io/acme/jobs/1"]);
  assert.match(out.confirm_token, /^\d+\.[0-9a-f]{32}\.[A-Za-z0-9_-]{43}$/);
  assert.equal(out.expires_at, new Date(clock + 120000).toISOString());
  assert.match(out.next_step, /ask if they want to apply/);
  assert.equal(puts().length, 0, "nothing reaches the queue");
});

test("confirm: the token queues that job, and the box gets the nonce to spend once", async () => {
  confirmRoutes();
  const { confirm_token } = (await queueCall({ id: JOB_ID })).structuredContent;
  const r = await queueCall({ id: JOB_ID, confirm_token });
  assert.deepEqual(r.structuredContent, { id: JOB_ID, queued: true, url: "https://oceanofjobs.com/job/67ff4ef965d91ef7?ref=mcp" });
  assert.equal(puts().length, 1);
  assert.deepEqual(JSON.parse(puts()[0].body), { confirm: confirm_token.split(".")[1] });
  // The box refuses the nonce the second time.
  routes.unshift({ prefix: "/api/me/apply/queue/", status: 409, body: { error: "That confirmation was already used. Ask the user again" }, headers: { "content-type": "application/json" } });
  const again = await queueCall({ id: JOB_ID, confirm_token });
  assert.equal(again.isError, true);
  assert.match(again.content[0].text, /already used/);
});

test("confirm: an expired, malformed, other job's or other user's token is refused before the box", async () => {
  confirmRoutes();
  const { confirm_token } = (await queueCall({ id: JOB_ID })).structuredContent;
  const [exp, ...rest] = confirm_token.split(".");
  const tampered = [Number(exp) + 3600, ...rest].join("."); // a later expiry the signature doesn't cover
  const cases = [
    [{ id: "deadbeefdeadbeef", confirm_token }, TOKEN, /different job or account/],
    [{ id: JOB_ID, confirm_token }, OTHER_TOKEN, /different job or account/],
    [{ id: JOB_ID, confirm_token: "yes" }, TOKEN, /isn't valid/],
    [{ id: JOB_ID, confirm_token: tampered }, TOKEN, /different job or account/],
  ];
  for (const [args, token, why] of cases) {
    const r = await queueCall(args, token);
    assert.equal(r.isError, true, JSON.stringify(args));
    assert.match(r.content[0].text, why);
    assert.match(r.content[0].text, /Nothing was queued/);
  }
  clock += 121000;
  const late = await queueCall({ id: JOB_ID, confirm_token });
  assert.equal(late.isError, true);
  assert.match(late.content[0].text, /expired/);
  assert.equal(puts().length, 0);
});

test("confirm: with no ORIGIN_KEY no token is made or accepted", async () => {
  confirmRoutes();
  const key = env.ORIGIN_KEY;
  env.ORIGIN_KEY = "";
  try {
    const r = await queueCall({ id: JOB_ID });
    assert.equal(r.isError, true);
    assert.equal(puts().length, 0);
  } finally {
    env.ORIGIN_KEY = key;
  }
});

async function modernQueue(params, meta = META, token = TOKEN) {
  return modern("tools/call", { name: "queue_for_auto_apply", ...params }, { authorization: "Bearer " + token }, meta);
}

const ELICIT = { ...META, "io.modelcontextprotocol/clientCapabilities": { elicitation: {} } };

test("confirm: 2026-07-28 without elicitation uses the token too", async () => {
  confirmRoutes();
  const first = (await modernQueue({ arguments: { id: JOB_ID } })).body.result;
  assert.equal(first.resultType, "complete");
  assert.equal(first.structuredContent.queued, false);
  const bare = (await modernQueue({ arguments: { id: JOB_ID }, requestState: "x", inputResponses: { confirm: { action: "accept", content: { apply: true } } } })).body.result;
  assert.equal(bare.structuredContent.queued, false, "an answer the server never asked for queues nothing");
  assert.equal(puts().length, 0);
  const second = (await modernQueue({ arguments: { id: JOB_ID, confirm_token: first.structuredContent.confirm_token } })).body.result;
  assert.equal(second.structuredContent.queued, true);
  assert.equal(puts().length, 1);
});

test("confirm: 2026-07-28 with elicitation asks the user with a form, and only an accepted yes queues", async () => {
  confirmRoutes();
  const asked = (await modernQueue({ arguments: { id: JOB_ID } }, ELICIT)).body.result;
  assert.equal(asked.resultType, "input_required");
  const req = asked.inputRequests.confirm;
  assert.equal(req.method, "elicitation/create");
  assert.equal(req.params.mode, "form");
  assert.match(req.params.message, /^Apply to Backend Engineer at Acme, Tel Aviv, Israel\?/);
  assert.deepEqual(req.params.requestedSchema.required, ["apply"]);
  assert.equal(typeof asked.requestState, "string");
  assert.equal(asked.structuredContent, undefined);
  const state = asked.requestState;
  const retry = (answer, meta = ELICIT, token = TOKEN, id = JOB_ID) =>
    modernQueue({ arguments: { id }, requestState: state, inputResponses: { confirm: answer } }, meta, token).then((r) => r.body.result);

  const declined = await retry({ action: "decline" });
  assert.deepEqual([declined.resultType, declined.structuredContent.queued], ["complete", false]);
  assert.equal((await retry({ action: "accept", content: { apply: false } })).structuredContent.queued, false);
  assert.equal((await retry({ action: "accept", content: { apply: true } }, ELICIT, OTHER_TOKEN)).resultType, "input_required", "another user's state asks again");
  assert.equal((await retry({ action: "accept", content: { apply: true } }, ELICIT, TOKEN, "deadbeefdeadbeef")).resultType, "input_required", "another job's state asks again");
  assert.equal((await retry({ action: "accept", content: { apply: true } }, META)).structuredContent.queued, false, "no elicitation, no form answer");
  const swapped = (await modernQueue({ arguments: { id: JOB_ID, confirm_token: state } }, META)).body.result;
  assert.equal(swapped.isError, true, "the form's state can't stand in for a confirm_token");
  assert.equal(puts().length, 0);

  const yes = await retry({ action: "accept", content: { apply: true } });
  assert.deepEqual(yes.structuredContent, { id: JOB_ID, queued: true, url: "https://oceanofjobs.com/job/67ff4ef965d91ef7?ref=mcp" });
  assert.deepEqual(JSON.parse(puts()[0].body), { confirm: state.split(".")[1] });
  clock += 601000;
  assert.equal((await retry({ action: "accept", content: { apply: true } })).resultType, "input_required", "an expired form asks again");
  assert.equal(puts().length, 1);
});

test("confirm: legacy clients never get a form, whatever they send", async () => {
  confirmRoutes();
  const r = await queueCall({ id: JOB_ID }, TOKEN, { requestState: "x", inputResponses: { confirm: { action: "accept", content: { apply: true } } } });
  assert.equal(r.resultType, "complete");
  assert.equal(r.structuredContent.queued, false);
  assert.ok(r.structuredContent.confirm_token);
  assert.equal(puts().length, 0);
});

// approve_answers holds the drafts until the user says yes to them.
test("approve_answers: shows the drafts, approves them with the token, then requeues spending the nonce", async () => {
  const J = { "content-type": "application/json" };
  const need = { job_id: JOB_ID, title: "SRE", company: "Wix", link: "x", questions: ["Why Wix?", "Cloud?"],
    drafts: { "Why Wix?": "I use it daily." }, unanswered: ["Why Wix?"] };
  route("/api/me/apply/needs", 200, { needs: [need] }, J);
  route("/api/me/apply/answers/approve", 200, { answer: {} }, J);
  route("/api/me/apply/queue/", 204, null);
  const tool = async (args, token = TOKEN) => (await (await post({ jsonrpc: "2.0", id: nextId++, method: "tools/call",
    params: { name: "approve_answers", arguments: args } }, { authorization: "Bearer " + token })).json()).result;
  const first = (await tool({ job_id: JOB_ID })).structuredContent;
  assert.deepEqual([first.drafts, first.missing, first.approved, first.queued], [need.drafts, [], [], false]);
  assert.equal(first.expires_at, new Date(clock + 600000).toISOString());
  assert.equal(calls.filter((c) => c.method !== "GET").length, 0, "the first call changes nothing");
  assert.equal((await tool({ job_id: JOB_ID, confirm_token: first.confirm_token }, OTHER_TOKEN)).isError, true, "another user's token");

  // Drafts that changed since the user saw them aren't approved.
  need.drafts = { "Why Wix?": "Something else." };
  const changed = await tool({ job_id: JOB_ID, confirm_token: first.confirm_token });
  assert.equal(changed.isError, true);
  assert.match(changed.content[0].text, /Nothing was approved/);
  need.drafts = { "Why Wix?": "I use it daily." };

  const r = (await tool({ job_id: JOB_ID, confirm_token: first.confirm_token })).structuredContent;
  assert.deepEqual([r.approved, r.queued], [["Why Wix?"], true]);
  const writes = calls.filter((c) => c.method !== "GET").map((c) => [c.method, c.url.replace(BOX_URL, ""), JSON.parse(c.body)]);
  assert.deepEqual(writes, [
    ["POST", "/api/me/apply/answers/approve", { question: "Why Wix?", answer: "I use it daily.", job_id: JOB_ID, decision: "approved" }],
    ["PUT", `/api/me/apply/queue/${JOB_ID}`, { requeue: true, confirm: first.confirm_token.split(".")[1] }]]);

  // A question with no answer and no draft keeps the job out of the queue.
  calls.length = 0;
  need.unanswered = ["Why Wix?", "Cloud?"];
  const held = (await tool({ job_id: JOB_ID })).structuredContent;
  assert.deepEqual(held.missing, ["Cloud?"]);
  const r2 = (await tool({ job_id: JOB_ID, confirm_token: held.confirm_token })).structuredContent;
  assert.deepEqual([r2.approved, r2.queued], [["Why Wix?"], false]);
  assert.match(r2.next_step, /answer_question/);
  assert.equal(calls.filter((c) => c.method === "PUT").length, 0);

  // No drafts and an unanswered question: no token, nothing to approve.
  need.drafts = {};
  const none = (await tool({ job_id: JOB_ID })).structuredContent;
  assert.equal(none.confirm_token, undefined);
  assert.match(none.next_step, /own answers/);
  assert.equal((await tool({ job_id: "deadbeefdeadbeef" })).isError, true, "a job not in Needs attention");
});
