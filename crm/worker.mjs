// The CRM at crm.oceanofjobs.com: one owner, behind Cloudflare Access.
//
// Every request, page or API, needs Access's signed token for OWNER_EMAIL
// (lib/access.mjs); without it the answer is a 403 with nothing in it.
// API writes also need the X-CRM header, which a page on another site
// can't send without a CORS preflight this Worker never answers.
// Sending to members needs SENDING=on as well: until the owner says so,
// only test emails to the owner go out.
import ASSETS from "./assets.mjs";
import { owner } from "./lib/access.mjs";
import { s3Put, sesSend } from "./lib/aws.mjs";
import { message, reply } from "./lib/mail.mjs";
import { address, decodeWords, readMessage } from "./lib/mime.mjs";
import { waitlistChange } from "./lib/admin.mjs";
import * as A from "./lib/auto.mjs";
import * as S from "./lib/store.mjs";
import * as U from "./lib/usage.mjs";
import * as Social from "./lib/social.mjs";

const SECURITY = {
  "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; media-src 'self' blob: https://oceanofjobs.com; font-src 'self' data:; "
    + "connect-src 'self' https://oceanofjobs.com; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'",
  "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "X-Frame-Options": "DENY",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
  "X-Robots-Tag": "noindex, nofollow",
};
const BATCH = 15; // recipients per send call: two subrequests each, under a free Worker's 50
const REPO = "guyvolvo/oceanofjobs";
const SOCIAL_CRON = "2-59/5 * * * *"; // its own run, so posting and the flows each get a free Worker's 50 subrequests

const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { ...SECURITY, "Content-Type": "application/json", "Cache-Control": "no-store" } });
const fail = (status, error) => json(status, { error });

function asset(path) {
  const file = ASSETS[path] || (!path.includes(".") ? ASSETS["/index.html"] : null);
  if (!file) return new Response("Not found", { status: 404, headers: SECURITY });
  const body = file.base64 ? Uint8Array.from(atob(file.body), (c) => c.charCodeAt(0)) : file.body;
  const immutable = path.startsWith("/assets/");
  return new Response(body, { headers: { ...SECURITY, "Content-Type": file.type, "Cache-Control": immutable ? "private, max-age=31536000, immutable" : "no-store" } });
}

async function body(request) {
  try { return await request.json(); } catch { return {}; }
}

// Who gets a campaign: the members picked by hand, or the segment's, and
// of those only the ones with the newsletter on. An account notice (terms
// and privacy updates) goes to every member, newsletter or not.
async function recipients(env, campaign) {
  const { contacts, complete } = await S.contacts(env);
  if (!complete) throw Object.assign(new Error("Not every member loaded, so this can't be sent yet. Try again in a few minutes."), { status: 409 });
  if (campaign.kind === "notice") return contacts.filter((c) => c.enabled && c.email).sort((a, b) => a.id.localeCompare(b.id));
  const picked = campaign.to && campaign.to.length ? new Set(campaign.to) : null;
  const seg = !picked && campaign.segment ? await S.get(env, "segment", campaign.segment) : null;
  return contacts.filter((c) => c.newsletter && c.enabled && c.email && (picked ? picked.has(c.id) : S.matches(c, seg ? seg.filter : {})))
    .sort((a, b) => a.id.localeCompare(b.id));
}

async function dispatchChangelog(env, entry) {
  if (!env.GITHUB_TOKEN) throw Object.assign(new Error("Publishing to the website isn't set up yet."), { status: 503 });
  const res = await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/publish-changelog.yml/dispatches`, {
    method: "POST",
    headers: { Authorization: `Bearer ${env.GITHUB_TOKEN}`, Accept: "application/vnd.github+json", "User-Agent": "ooj-crm", "Content-Type": "application/json" },
    body: JSON.stringify({ ref: "main", inputs: { id: entry.sk, date: entry.date, title: entry.title, body: entry.body } }),
  });
  if (res.status !== 204) throw Object.assign(new Error(`GitHub refused the publish (${res.status}).`), { status: 502 });
}

const CSV_COLS = ["email", "created", "provider", "plan", "newsletter", "newsletter_source", "waitlist", "tags", "agreed_version"];
const csvCell = (v) => {
  const s = Array.isArray(v) ? v.join(" ") : v === null || v === undefined ? "" : String(v);
  // A leading = + - @ would run as a formula when the file is opened.
  const safe = /^[=+\-@]/.test(s) ? "'" + s : s;
  return /[",\n]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe;
};

// The overview's applications, from the attempt rows (api/attempts.py).
// Each state is in at most one count: submitted (the site confirmed) is
// Confirmed, unconfirmed is Unconfirmed, failed is Failed, and
// not_sent_disputed is Disputed, counted on its own and in no chart.
// Open (reserved, submission_started), skipped, needs_input, abandoned,
// and filled are in none. sent is the user pressing the site's own Submit,
// receipt not confirmed: its own category, never added to confirmed. An
// attempt counts at its settlement, or its start while it's still open.
const OUTCOMES = ["submitted", "unconfirmed", "sent", "failed"];
const WEEK = 7 * 864e5;
// The seven busiest systems, then the rest added up as Other.
function topSystems(rows) {
  const sum = (r) => r.slice(1).reduce((t, n) => t + n, 0);
  rows.sort((a, b) => sum(b) - sum(a));
  if (rows.length <= 8) return rows;
  const rest = rows.slice(7).reduce((t, r) => t.map((n, i) => (i ? n + r[i] : n)), ["Other", 0, 0, 0, 0]);
  return [...rows.slice(0, 7), rest];
}
export function applications(attempts, start, now, span, buckets, key) {
  const inRange = attempts.filter((a) => a.at >= start);
  const split = (list) => OUTCOMES.map((s) => list.filter((a) => a.state === s).length);
  const [confirmed, unconfirmed, sent, failed] = split(inRange);
  const disputed = inRange.filter((a) => a.state === "not_sent_disputed").length;
  const systems = {};
  for (const a of inRange) if (OUTCOMES.includes(a.state)) (systems[a.system] ||= []).push(a);
  // Whole weeks back from now, at least one, so 24h and 7d show the last week.
  // The one definition of an active user, the line under the overview's
  // tiles: at least one application started or settled that week, so every
  // confirmation in the numerator has its user in that week's denominator.
  // A fill the user never sent (filled) isn't an application: not counted.
  const weeks = Math.max(1, Math.floor(span / WEEK));
  let ok = 0, unsure = 0, own = 0, active = 0;
  for (let w = 0; w < weeks; w++) {
    const from = new Date(now - (w + 1) * WEEK).toISOString(), to = new Date(now - w * WEEK).toISOString();
    const within = (t) => t >= from && t < to;
    active += new Set(attempts.filter((a) => (within(a.started) || within(a.at)) && a.state !== "filled").map((a) => a.user)).size;
    ok += attempts.filter((a) => a.state === "submitted" && within(a.at)).length;
    unsure += attempts.filter((a) => a.state === "unconfirmed" && within(a.at)).length;
    own += attempts.filter((a) => a.state === "sent" && within(a.at)).length;
  }
  const perUser = (n) => (active ? Math.round((n / active) * 100) / 100 : null);
  return {
    confirmed, unconfirmed, sent, failed, disputed,
    by_time: buckets.map((b) => [b, ...split(inRange.filter((a) => key(a.at) === b))]),
    by_system: topSystems(Object.entries(systems).map(([name, list]) => [name, ...split(list)])),
    weeks, active_user_weeks: active,
    per_user_week: perUser(ok), unconfirmed_per_user_week: perUser(unsure), sent_per_user_week: perUser(own),
  };
}

async function api(request, env, who, path) {
  const method = request.method;
  const url = new URL(request.url);
  const q = Object.fromEntries(url.searchParams);
  const parts = path.split("/").filter(Boolean); // ["api", ...]
  const [, area, sub, more, last] = parts;

  if (area === "me" && method === "GET") return json(200, { email: who, sending: env.SENDING === "on" });

  // The Usage page. Each source answers on its own, so one failing leaves the others.
  if (area === "usage" && method === "GET") {
    const days = Math.min(U.MAX_DAYS, Math.max(1, Number(q.days) || 7));
    if (!env.CF_ANALYTICS_TOKEN) return fail(503, "Add CLOUDFLARE_ANALYTICS_TOKEN to .env and deploy the CRM again.");
    const settle = (p) => p.then((v) => v, (e) => ({ error: e.message || "Couldn't load this." }));
    const [mcp, apiUse, { contacts }] = await Promise.all([settle(U.mcp(env, days)), settle(U.api(env, days)), S.contacts(env)]);
    return json(200, { days, mcp, api: apiUse, connections: U.connections(contacts) });
  }

  if (area === "dashboard" && method === "GET") {
    const { contacts, attempts, older, complete } = await S.contacts(env, { fresh: q.fresh === "1" });
    // The range picked on the overview: hourly buckets for a day, daily ones otherwise.
    const RANGES = { "24h": [24, 36e5], "7d": [7, 864e5], "30d": [30, 864e5], "90d": [90, 864e5] };
    const range = RANGES[q.range] ? q.range : "30d";
    const [n, step] = RANGES[range];
    const now = Date.now();
    const start = new Date(now - n * step).toISOString();
    const key = (t) => (step < 864e5 ? t.slice(0, 13) : t.slice(0, 10));
    const buckets = Array.from({ length: n }, (_, i) => key(new Date(now - (n - 1 - i) * step).toISOString()));
    const cohort = contacts.filter((c) => c.created && c.created >= start);
    const count = (list, f) => list.filter(f).length;
    const tally = (list, k) => list.reduce((m, c) => ({ ...m, [c[k]]: (m[c[k]] || 0) + 1 }), {});
    const confirmedBy = new Set(attempts.filter((a) => a.state === "submitted" && a.at >= start).map((a) => a.user));
    return json(200, {
      complete, range,
      members: contacts.length,
      new: cohort.length,
      newsletter: count(contacts, (c) => c.newsletter),
      waitlist: { basic: count(contacts, (c) => c.waitlist.includes("basic")), pro: count(contacts, (c) => c.waitlist.includes("pro")) },
      mcp: count(contacts, (c) => c.tokens.some((t) => t.scope === "mcp")),
      signups: buckets.map((b) => [b, count(cohort, (c) => key(c.created) === b)]),
      total: buckets.map((b) => [b, count(contacts, (c) => c.created && key(c.created) <= b)]),
      // The rest are about who signed up in the range.
      funnel: [
        ["Signed up", cohort.length],
        ["Extension", count(cohort, (c) => c.tokens.some((t) => t.scope === "extension"))],
        ["Resume", count(cohort, (c) => c.resume)],
        // At least one confirmed application in the range (attempt state submitted).
        ["Applied (confirmed)", count(cohort, (c) => confirmedBy.has(c.id))],
        ["Paid", count(cohort, (c) => c.paid && ["active", "trialing", "past_due"].includes(c.paid.status))],
      ],
      providers: tally(cohort, "provider"),
      plans: tally(cohort, "plan"),
      applications: { ...applications(attempts, start, now, n * step, buckets, key), older: older.filter((t) => t >= start).length },
    });
  }

  if (area === "contacts.csv" && method === "GET") {
    const { contacts } = await S.contacts(env);
    const rows = contacts.filter((c) => S.matches(c, q));
    await S.audit(env, who, "export", { count: rows.length, filter: q });
    const csv = [CSV_COLS.join(","), ...rows.map((c) => CSV_COLS.map((k) => csvCell(c[k])).join(","))].join("\n");
    return new Response(csv, { headers: { ...SECURITY, "Content-Type": "text/csv; charset=utf-8", "Cache-Control": "no-store",
      "Content-Disposition": `attachment; filename="ocean-of-jobs-contacts-${new Date().toISOString().slice(0, 10)}.csv"` } });
  }

  if (area === "contacts" && sub === "bulk" && method === "POST") {
    // One change for many users at once, ten per call (the page loops).
    const b = await body(request);
    const ids = (Array.isArray(b.ids) ? b.ids : []).map(String).slice(0, 10);
    const ops = ["tag_add", "tag_remove", "license", "license_remove", "waitlist_remove"];
    if (!ids.length || !ops.includes(b.op)) return fail(400, "Pick users and a change.");
    const tag = String(b.tag || "").trim().toLowerCase().slice(0, 40);
    if (b.op.startsWith("tag_") && !tag) return fail(400, "Name the tag.");
    const { contacts } = await S.contacts(env);
    const flows = b.op === "tag_add" ? await A.flowsFor(env, "tag_added") : [];
    let changed = 0;
    for (const id of ids) {
      const c = contacts.find((x) => x.id === id);
      if (!c) continue;
      if (b.op === "tag_add" || b.op === "tag_remove") {
        const tags = new Set(c.tags);
        const had = tags.has(tag);
        b.op === "tag_add" ? tags.add(tag) : tags.delete(tag);
        if (had === (b.op === "tag_add")) continue;
        c.tags = await S.setTags(env, id, [...tags]);
        if (b.op === "tag_add" && flows.length) await A.fire(env, "tag_added", c, { tag }, { flows });
      } else if (b.op === "license") {
        await S.setLicense(env, id, { plan: b.plan === "basic" ? "basic" : "pro", until: String(b.until || ""), note: "Bulk" }, who);
      } else if (b.op === "license_remove") {
        if (!c.license) continue;
        await S.setLicense(env, id, { plan: "free" }, who);
      } else {
        const plans = Object.keys(c.waiting || {}).filter((p) => !b.plan || p === b.plan);
        if (!plans.length) continue;
        for (const p of plans) await waitlistChange(env, { op: "remove", user_id: id, plan: p });
      }
      changed++;
    }
    S.dropCache();
    await S.audit(env, who, "bulk " + b.op, { people: ids, tag, plan: b.plan || "", until: b.until || "", changed });
    return json(200, { changed });
  }

  if (area === "contacts") {
    if (!sub && method === "GET") {
      const { contacts, complete } = await S.contacts(env, { fresh: q.fresh === "1" });
      const filter = { ...q, newsletter: q.newsletter === "yes" ? true : q.newsletter === "no" ? false : undefined };
      return json(200, { complete, contacts: contacts.filter((c) => S.matches(c, filter)) });
    }
    if (sub && !more && method === "GET") {
      const { contacts } = await S.contacts(env);
      const c = contacts.find((x) => x.id === sub);
      if (!c) return fail(404, "No user with that id.");
      const [activity, notes, billing, emails] = await Promise.all([S.activity(env, sub), S.list(env, "note#" + sub),
        S.billing(env, sub), S.list(env, "direct#" + sub, { limit: 20 })]);
      await S.audit(env, who, "view contact", { contact: sub });
      return json(200, { contact: c, activity, notes, billing, emails, billing_url: env.BILLING_URL || "" });
    }
    if (sub && more === "license" && method === "PUT") {
      const row = await S.setLicense(env, sub, await body(request), who);
      await S.audit(env, who, row.plan === "free" ? "remove license" : "license", { contact: sub, plan: row.plan, until: row.until });
      return json(200, { billing: await S.billing(env, sub) });
    }
    if (sub && more === "credits" && method === "POST") {
      const b = await body(request);
      await S.resetCredits(env, sub, String(b.key || ""), b.charged, who);
      await S.audit(env, who, "reset credits", { contact: sub, period: b.key, freed: Number(b.charged) });
      return json(200, { billing: await S.billing(env, sub) });
    }
    if (sub && more === "email" && method === "POST") {
      // One email to one member, about their account: not a promotion, so
      // it doesn't need the newsletter on, but it does need SENDING.
      const b = await body(request);
      const subject = String(b.subject || "").trim().slice(0, 150);
      const md = String(b.body || "").slice(0, 50000);
      const image = typeof b.image === "string" ? b.image.slice(0, 300) : "";
      if (!subject || !md.trim()) return fail(400, "Write a subject and a message first.");
      const { contacts } = await S.contacts(env);
      const c = contacts.find((x) => x.id === sub);
      if (!c || !c.email) return fail(404, "No user with that id.");
      if (b.test) {
        const me = contacts.find((x) => x.email === who);
        await sesSend(env, await message(env, { to: who, userId: me ? me.id : "owner-test", subject: "[Test] " + subject, md, image }));
        await S.audit(env, who, "test email", { contact: sub });
        return json(200, { sent_to: who });
      }
      if (env.SENDING !== "on") return fail(403, "Sending to users is turned off. Only test emails go out.");
      await sesSend(env, await message(env, { to: c.email, userId: c.id, subject, md, kind: "account", image }));
      const rec = { pk: "direct#" + sub, sk: S.now() + "#" + S.id(), subject, body: md, to: c.email };
      await S.put(env, rec);
      await S.audit(env, who, "email member", { contact: sub, subject });
      return json(200, { email: rec });
    }
    if (sub && more === "tags" && method === "PUT") {
      const { contacts } = await S.contacts(env);
      const before = new Set((contacts.find((x) => x.id === sub) || {}).tags || []);
      const tags = await S.setTags(env, sub, (await body(request)).tags);
      await S.audit(env, who, "tags", { contact: sub, tags });
      const c = contacts.find((x) => x.id === sub);
      for (const t of tags.filter((x) => !before.has(x))) if (c) await A.fire(env, "tag_added", { ...c, tags }, { tag: t });
      return json(200, { tags });
    }
    if (sub && more === "notes" && method === "POST") {
      const note = await S.addNote(env, sub, (await body(request)).text);
      await S.audit(env, who, "note", { contact: sub });
      return json(200, { note });
    }
    if (sub && more === "notes" && last && method === "DELETE") {
      await S.deleteNote(env, sub, decodeURIComponent(last));
      await S.audit(env, who, "delete note", { contact: sub });
      return json(200, { ok: true });
    }
  }

  if (area === "segments") {
    if (!sub && method === "GET") return json(200, { segments: await S.list(env, "segment", { newest: false }) });
    if (!sub && method === "POST") {
      const seg = await S.saveSegment(env, await body(request));
      await S.audit(env, who, "segment", { segment: seg.sk, name: seg.name });
      return json(200, { segment: seg });
    }
    if (sub && method === "DELETE") {
      await S.deleteSegment(env, sub);
      await S.audit(env, who, "delete segment", { segment: sub });
      return json(200, { ok: true });
    }
  }

  if (area === "campaigns") {
    if (!sub && method === "GET") return json(200, { campaigns: await S.list(env, "campaign") });
    if (!sub && method === "POST") {
      const c = await S.saveCampaign(env, await body(request));
      await S.audit(env, who, "save campaign", { campaign: c.sk });
      return json(200, { campaign: c });
    }
    const c = sub ? await S.get(env, "campaign", sub) : null;
    if (sub && !c) return fail(404, "No email with that id.");
    if (sub && !more && method === "DELETE") {
      if (c.status !== "draft") return fail(409, "A sent email stays in the record.");
      await S.deleteCampaign(env, sub);
      await S.audit(env, who, "delete campaign", { campaign: sub });
      return json(200, { ok: true });
    }
    if (sub && more === "recipients" && method === "GET") {
      const list = await recipients(env, c);
      return json(200, { count: list.length, sample: list.slice(0, 10).map((r) => r.email) });
    }
    if (sub && more === "test" && method === "POST") {
      if (!c.subject || !c.body) return fail(400, "Write a subject and a message first.");
      const { contacts } = await S.contacts(env);
      const me = contacts.find((x) => x.email === who);
      await sesSend(env, await message(env, { to: who, userId: me ? me.id : "owner-test", subject: "[Test] " + c.subject, md: c.body, image: c.image,
        kind: c.kind === "notice" ? "account" : "newsletter" }));
      await S.audit(env, who, "test email", { campaign: sub });
      return json(200, { sent_to: who });
    }
    if (sub && more === "send" && method === "POST") {
      if (env.SENDING !== "on") return fail(403, "Sending to users is turned off. Only test emails go out.");
      if (!c.subject || !c.body) return fail(400, "Write a subject and a message first.");
      const b = await body(request);
      const list = await recipients(env, c);
      if (Number(b.confirm) !== list.length) return fail(409, `Type ${list.length}, the number of people this goes to, to send it.`);
      const cap = Number(env.DAILY_CAP || 500);
      const today = new Date().toISOString().slice(0, 10);
      const day = (await S.get(env, "sent-day", today)) || { pk: "sent-day", sk: today, count: 0 };
      const start = list.findIndex((r) => r.id > String(b.cursor || ""));
      const batch = start < 0 ? [] : list.slice(start, start + BATCH);
      let sent = 0;
      let last = null;
      for (const r of batch) {
        if (day.count + sent >= cap) break;
        last = r;
        // One email per member per campaign, whatever retries happen.
        try {
          await S.put(env, { pk: "sent#" + sub, sk: r.id, at: S.now() }, true);
        } catch (e) {
          if (e.type && e.type.includes("ConditionalCheckFailed")) continue;
          throw e;
        }
        try {
          await sesSend(env, await message(env, { to: r.email, userId: r.id, subject: c.subject, md: c.body, image: c.image,
            kind: c.kind === "notice" ? "account" : "newsletter" }));
        } catch (e) {
          // Not sent: free the member for the retry, and keep the count of the ones that went.
          await S.del(env, "sent#" + sub, r.id).catch(() => {});
          day.count += sent;
          await S.put(env, day).catch(() => {});
          if (sent) await S.putCampaign(env, { ...c, status: "sending", sent: (c.sent || 0) + sent }).catch(() => {});
          throw e;
        }
        sent++;
      }
      day.count += sent;
      await S.put(env, day);
      const cursor = last ? last.id : String(b.cursor || "");
      const done = !batch.length || (last && last.id === list[list.length - 1].id);
      await S.putCampaign(env, { ...c, status: done ? "sent" : "sending", sent: (c.sent || 0) + sent, sent_at: done ? S.now() : c.sent_at || "" });
      await S.audit(env, who, "send batch", { campaign: sub, sent });
      return json(200, { sent, cursor, done: !!done, capped: day.count >= cap, total: list.length });
    }
  }

  if (area === "changelog") {
    if (!sub && method === "GET") return json(200, { entries: await S.list(env, "changelog") });
    if (!sub && method === "POST") {
      const b = await body(request);
      const entry = { pk: "changelog", sk: S.id(), date: String(b.date || "").slice(0, 10), title: String(b.title || "").trim().slice(0, 120),
        body: String(b.body || "").trim().slice(0, 20000), created: S.now(), published_at: "" };
      if (!/^\d{4}-\d{2}-\d{2}$/.test(entry.date) || !entry.title || !entry.body) return fail(400, "Add a date, a title and what changed.");
      await dispatchChangelog(env, entry);
      entry.published_at = S.now();
      await S.put(env, entry);
      await S.audit(env, who, "publish changelog", { entry: entry.sk, title: entry.title });
      return json(200, { entry, actions: `https://github.com/${REPO}/actions/workflows/publish-changelog.yml` });
    }
    if (sub && more === "email" && method === "POST") {
      const entry = await S.get(env, "changelog", sub);
      if (!entry) return fail(404, "No entry with that id.");
      const c = await S.saveCampaign(env, { subject: entry.title, changelog: entry.sk,
        body: `${entry.body}\n\n[See every change](https://oceanofjobs.com/docs/changelog)` });
      await S.audit(env, who, "changelog to email", { entry: sub, campaign: c.sk });
      return json(200, { campaign: c });
    }
  }

  if (area === "images" && method === "GET") return json(200, { images: await S.list(env, "image", { limit: 100 }) });
  if (area === "images" && sub && method === "DELETE") {
    // Off the list only: emails already sent with it still load it.
    await S.del(env, "image", sub);
    return json(200, { ok: true });
  }
  if (area === "images" && method === "POST") {
    // A cropped header image (the page crops it to 1104x280, twice the
    // email's 552x140), stored on the site so mail clients can load it.
    const b = await body(request);
    let bytes;
    try { bytes = Uint8Array.from(atob(String(b.data || "")), (ch) => ch.charCodeAt(0)); } catch { return fail(400, "That isn't an image."); }
    if (bytes.length < 100 || bytes.length > 1_500_000 || bytes[0] !== 0xff || bytes[1] !== 0xd8) return fail(400, "Send a JPEG under 1.5 MB.");
    const key = `mail/${S.id()}${S.id()}.jpg`;
    await s3Put(env, key, bytes, "image/jpeg");
    const url = `https://oceanofjobs.com/${key}`;
    await S.put(env, { pk: "image", sk: S.now() + "#" + S.id(), url });
    await S.audit(env, who, "image", { key });
    return json(200, { url });
  }

  if (area === "flows") {
    if (!sub && method === "GET") {
      const flows = (await S.list(env, "flow", { newest: false })).map(({ pk, ...f }) => ({ ...f, id: f.sk }));
      return json(200, { flows, sending: env.SENDING === "on",
        triggers: A.TRIGGERS.map((t) => ({ id: t.id, group: t.group, name: t.name, help: t.help || "", days: t.days ?? null, event: !!t.event })),
        actions: A.ACTIONS });
    }
    if (sub === "run" && method === "POST") return json(200, await A.run(env));
    if (sub === "builtin" && more && method === "GET") {
      // What's already recorded about the emails that aren't flows, as { at, to, what }.
      const out = [];
      if (more === "direct") {
        const { contacts } = await S.contacts(env);
        for (const a of await S.list(env, "audit", { limit: 1000 })) {
          if (a.action !== "email member") continue;
          const c = contacts.find((x) => x.id === (a.detail || {}).contact);
          out.push({ at: a.sk.split("#")[0], to: c ? c.email : (a.detail || {}).contact || "", what: (a.detail || {}).subject || "" });
        }
      } else if (more === "signin") {
        // github_auth_handler.py writes one row per code asked for; Cognito sends it.
        for (const r of await S.list(env, "signin", { limit: 50 })) out.push({ at: r.at, to: r.email, what: "Code requested" });
      } else if (more === "replies") {
        for (const m of await S.list(env, "inbox", { limit: 500 })) if (m.dir === "out") out.push({ at: m.sk.split("#")[0], to: m.email, what: m.subject });
      } else if (more === "notices") {
        for (const c of await S.list(env, "campaign")) {
          if (c.kind === "notice" && c.status !== "draft") out.push({ at: c.sent_at || c.updated, to: `${c.sent || 0} members`, what: c.subject });
        }
      } else if (more === "alerts") {
        for (const a of await S.alertDigests(env)) out.push({ at: a.last_digest_at, to: a.email || a.user_id, what: a.active ? "Alert on" : "Alert off" });
      } else return fail(404, "No such log.");
      return json(200, { entries: out.sort((a, b) => String(b.at).localeCompare(String(a.at))).slice(0, 50) });
    }
    if (!sub && method === "POST") {
      const b = await body(request);
      const old = b.id ? await S.get(env, "flow", String(b.id)) : null;
      const f = A.clean(b);
      if (f.enabled && !f.actions.length) return fail(400, "Add a step before turning it on.");
      if (f.enabled && f.trigger === "tag_added" && !f.tag) return fail(400, "Name the tag that starts it.");
      const flow = { pk: "flow", sk: old ? old.sk : S.id(), ...f, runs: old ? old.runs || 0 : 0, created: old ? old.created : S.now(), updated: S.now(),
        // Turning it on, or changing what starts it, takes a new baseline on the next run.
        baseline_at: old && old.enabled && f.enabled && old.trigger === f.trigger && old.days === f.days
          && JSON.stringify(old.conditions || {}) === JSON.stringify(f.conditions) ? old.baseline_at || "" : "" };
      await S.put(env, Object.fromEntries(Object.entries(flow).filter(([, v]) => v !== undefined)));
      await S.audit(env, who, f.enabled ? "flow on" : "flow saved", { flow: flow.sk, name: flow.name });
      return json(200, { flow: { ...flow, id: flow.sk } });
    }
    const f = sub ? await S.get(env, "flow", sub) : null;
    if (sub && !f) return fail(404, "No such flow.");
    if (sub && !more && method === "DELETE") {
      await S.del(env, "flow", sub);
      await S.audit(env, who, "delete flow", { flow: sub, name: f.name });
      return json(200, { ok: true });
    }
    if (sub && more === "test" && method === "POST") {
      // Messages only, about you: emails go to you, Slack, Discord and webhooks
      // get a test post; steps that change data are skipped.
      const { contacts } = await S.contacts(env);
      const me = contacts.find((x) => x.email === who) || { id: "owner", email: who, plan: "free", waiting: {}, tags: [] };
      const log = await A.runLogged(env, f, me, A.vars(me, await S.waitlistCounts(env), { tag: f.tag || "", from: who, subject: "Test", message: "A test message." }), { test: true });
      return json(200, { log });
    }
    if (sub && more === "log" && method === "GET") return json(200, { entries: await S.list(env, "flowlog#" + sub, { limit: 50 }) });
    if (sub && more === "preview" && method === "GET") {
      const { contacts } = await S.contacts(env);
      const list = A.matches(f, contacts);
      return json(200, { count: list.length, sample: list.slice(0, 5).map((m) => m.contact.email) });
    }
  }

  if (area === "waitlist") {
    if (!sub && method === "GET") {
      const [{ contacts }, counts] = await Promise.all([S.contacts(env, { fresh: q.fresh === "1" }), S.waitlistCounts(env)]);
      const people = contacts.flatMap((c) => Object.entries(c.waiting || {}).map(([plan, w]) => ({
        id: c.id, email: c.email, waitlist: plan, joined_at: w.joined_at, status: w.status,
        newsletter: c.newsletter, plan: c.plan, license: c.license })))
        .sort((a, b) => (a.joined_at || "").localeCompare(b.joined_at || ""));
      return json(200, { counts, people });
    }
    if (!sub && method === "POST") {
      const b = await body(request);
      if (!["remove", "move", "cap"].includes(b.op)) return fail(400, "Unknown change.");
      const out = await waitlistChange(env, { op: b.op, user_id: String(b.user_id || ""), plan: String(b.plan || ""),
        ...(b.op === "cap" ? { cap: Number(b.cap) } : {}) });
      S.dropCache();
      await S.audit(env, who, "waitlist " + b.op, { contact: b.user_id || "", plan: b.plan || "", cap: b.cap ?? "" });
      return json(200, out);
    }
    if (sub === "approve" && method === "POST") {
      // Gives each their waitlist's plan as a license until the date, marks
      // them approved and runs the "Approved from the waitlist" flows now
      // rather than on the next scheduled run (the key they leave keeps that
      // run from starting them again). Six at a time: with a flow log row
      // each, eight could pass a free Worker's 50 subrequests.
      const b = await body(request);
      const people = (Array.isArray(b.people) ? b.people : []).slice(0, 6);
      const until = String(b.until || "");
      if (!people.length) return fail(400, "Pick someone to approve.");
      const flows = await A.flowsFor(env, "waitlist_approved");
      const { contacts } = flows.length ? await S.contacts(env) : { contacts: [] };
      const counts = flows.length ? await S.waitlistCounts(env) : null;
      const done = [];
      let ran = 0;
      for (const p of people) {
        const plan = p.plan === "basic" ? "basic" : "pro";
        await S.setLicense(env, String(p.id), { plan, until, note: "Waitlist" }, who);
        await waitlistChange(env, { op: "mark", user_id: String(p.id), plan, status: "approved" });
        done.push(p.id);
        const c = contacts.find((x) => x.id === p.id);
        if (c) {
          ran += await A.fire(env, "waitlist_approved", { ...c, grant: { plan, until, at: S.now() }, waiting: { ...c.waiting, [plan]: { ...(c.waiting[plan] || {}), status: "approved" } } },
            {}, { key: plan, flows, counts });
        }
      }
      S.dropCache();
      await S.audit(env, who, "waitlist approve", { people: done, until, flows: ran });
      return json(200, { approved: done, flows: ran });
    }
  }

  if (area === "inbox") {
    if (!sub && method === "GET") return json(200, { messages: await S.list(env, "inbox", { limit: 500 }) });
    if (sub === "sent" && method === "GET") {
      // Everything the CRM sent, read from where each kind is already kept:
      // inbox replies, emails to one member (direct#<user>), campaigns, and
      // the email steps in each flow's log. Newest 100.
      const out = [];
      for (const m of await S.list(env, "inbox", { limit: 500 })) {
        if (m.dir === "out") out.push({ at: m.sk.split("#")[0], to: m.email, subject: m.subject, body: m.text, source: "Reply" });
      }
      const members = [...new Set((await S.list(env, "audit", { limit: 1000 })).filter((a) => a.action === "email member")
        .map((a) => (a.detail || {}).contact).filter(Boolean))].slice(0, 25);
      for (const id of members) {
        for (const d of await S.list(env, "direct#" + id, { limit: 20 })) {
          out.push({ at: d.sk.split("#")[0], to: d.to, subject: d.subject, body: d.body, source: "To one member" });
        }
      }
      for (const c of await S.list(env, "campaign")) {
        if (c.status !== "draft" && c.sent) {
          out.push({ at: c.sent_at || c.updated, to: `${c.sent} member${c.sent === 1 ? "" : "s"}`, subject: c.subject, body: c.body,
            source: c.kind === "notice" ? "Account notice" : "Product update" });
        }
      }
      for (const f of await S.list(env, "flow", { newest: false })) {
        if (!(f.actions || []).some((a) => a.type === "email")) continue;
        for (const r of await S.list(env, "flowlog#" + f.sk, { limit: 50 })) {
          if (r.test) continue;
          (r.steps || []).forEach(([type, result], i) => {
            const a = f.actions[(r.from || 0) + i];
            if (type === "email" && result === "done" && a) {
              out.push({ at: r.at, to: r.email, subject: a.subject, body: a.body, source: `Flow: ${f.name}` });
            }
          });
        }
      }
      return json(200, { sent: out.sort((a, b) => String(b.at).localeCompare(String(a.at))).slice(0, 100) });
    }
    if (sub === "read" && method === "POST") {
      const sks = ((await body(request)).sk || []).slice(0, 100).map(String);
      for (const sk of sks) {
        const m = await S.get(env, "inbox", sk);
        if (m && !m.read) await S.put(env, { ...m, read: true });
      }
      return json(200, { ok: true });
    }
    if (sub === "reply" && method === "POST") {
      if (env.SENDING !== "on") return fail(403, "Sending is turned off.");
      const b = await body(request);
      const m = await S.get(env, "inbox", String(b.sk || ""));
      if (!m || m.dir !== "in") return fail(404, "No message to reply to.");
      const md = String(b.body || "").slice(0, 50000);
      if (!md.trim()) return fail(400, "Write a reply first.");
      await sesSend(env, reply(env, { to: m.email, subject: m.subject, md, inReplyTo: m.message_id, references: m.references }));
      const out = { pk: "inbox", sk: S.now() + "#" + S.id(), dir: "out", email: m.email, name: m.name, subject: m.subject,
        text: md, contact: m.contact, read: true, reply_to: m.sk, by: who };
      await S.put(env, out);
      await S.audit(env, who, "reply", { to: m.email, contact: m.contact });
      return json(200, { message: out });
    }
  }

  if (area === "social") {
    const origin = url.origin;
    const key = more ? decodeURIComponent(more) : "";
    if (sub === "accounts" && method === "GET") return json(200, { accounts: await Social.accounts(env), key: !!env.SOCIAL_KEY, callback: Social.callback(origin, "") });
    if (sub === "accounts" && key && method === "DELETE") { await Social.disconnect(env, key, who); return json(200, { ok: true }); }
    if (sub === "connect" && key && method === "POST") return json(200, { url: await Social.connectUrl(env, key, origin) });
    if (sub === "callback" && key && method === "GET") {
      // The network sends the browser back here; the page reads the outcome from the query.
      let to = `/?social=${encodeURIComponent(key)}#social`;
      try { await Social.finishConnect(env, key, q, origin, who); } catch (e) {
        console.log("social connect failed", key, e && e.message);
        to = `/?social_error=${encodeURIComponent(e.status && e.status < 500 || e.net ? e.message : "Couldn't connect. Try again.")}#social`;
      }
      return new Response(null, { status: 302, headers: { ...SECURITY, Location: to, "Cache-Control": "no-store" } });
    }
    if (sub === "media" && method === "POST") return json(200, await Social.upload(env, request, who));
    if (sub === "overview" && method === "GET") return json(200, await Social.overview(env));
    if (sub === "comments" && method === "GET") return json(200, { media: await Social.comments(env) });
    if (sub === "comments" && method === "POST") return json(200, await Social.commentAction(env, await body(request), who));
    if (sub === "posts" && !key && method === "GET") return json(200, { posts: await S.list(env, "social_post", { limit: 300 }) });
    if (sub === "posts" && !key && method === "POST") return json(200, { post: await Social.save(env, await body(request), who) });
    if (sub === "posts" && key) {
      const post = await S.get(env, "social_post", key);
      if (!post) return fail(404, "That post is gone.");
      if (!last && method === "DELETE") {
        // Off the CRM only: whatever was posted stays up on the network.
        await S.del(env, "social_post", key);
        await S.audit(env, who, "social delete", { post: key });
        return json(200, { ok: true });
      }
      if (last === "advance" && method === "POST") {
        if (post.status !== "publishing") return json(200, { post });
        return json(200, { post: (await Social.advance(env, post, { only: q.network || undefined })).post });
      }
      if (last === "retry" && method === "POST") return json(200, { post: await Social.retry(env, key, q.network || "", who) });
      if (last === "stats" && method === "GET") return json(200, { stats: await Social.postStats(env, post) });
    }
  }

  if (area === "audit" && method === "GET") return json(200, { entries: await S.list(env, "audit", { limit: 200 }) });
  return fail(404, "No such route.");
}

// The message as a binary string, one char per byte, read up to `max`.
async function rawText(stream, max = 2_000_000) {
  const reader = stream.getReader();
  let out = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done || out.length > max) break;
    for (let i = 0; i < value.length; i += 0x8000) out += String.fromCharCode(...value.subarray(i, i + 0x8000));
  }
  return out;
}

// Mail to info@ (Cloudflare Email Routing sends it here): forwarded to the
// owner's own inbox first, so nothing is lost if saving it fails, then
// saved for the Inbox tab, matched to a member by address.
export async function receive(msg, env) {
  if (env.FORWARD_TO) {
    try { await msg.forward(env.FORWARD_TO); } catch (e) { console.log("forward failed", e && e.message); }
  }
  try {
    // The contact form sends from our own address with the writer in
    // Reply-To: file it under the writer, so a reply reaches them.
    const sender = msg.headers.get("from") || msg.from;
    const replyTo = msg.headers.get("reply-to");
    const from = address(replyTo && /@oceanofjobs\.com>?\s*$/i.test(sender) ? replyTo : sender);
    const { text, attachments } = readMessage(await rawText(msg.raw));
    const { contacts } = await S.contacts(env);
    const c = contacts.find((x) => x.email === from.email);
    const subject = decodeWords(msg.headers.get("subject") || "").slice(0, 300);
    await S.put(env, { pk: "inbox", sk: S.now() + "#" + S.id(), dir: "in", email: from.email, name: from.name.slice(0, 200),
      subject, text: text.slice(0, 30000), attachments,
      message_id: (msg.headers.get("message-id") || "").slice(0, 500), references: (msg.headers.get("references") || "").slice(0, 2000),
      to: String(msg.to || "").slice(0, 200), contact: c ? c.id : "", read: false });
    // An auto-reply never starts a flow (an auto-answering flow would loop
    // with it), and a Reply-To address is only what someone typed into the
    // contact form, so it runs as a stranger, not as the member it names.
    const auto = (msg.headers.get("auto-submitted") || "no").trim().toLowerCase();
    if (auto !== "no") return;
    const member = c && !(replyTo && from.email !== address(sender).email) ? c : null;
    await A.fire(env, "inbox_received", member || { email: from.email, tags: [], waiting: {} },
      { from: from.name ? `${from.name} <${from.email}>` : from.email, subject, message: text.slice(0, 3000) });
  } catch (e) {
    console.log("saving mail failed", e && e.message);
  }
}

export { SOCIAL_CRON };

export default {
  email: (msg, env) => receive(msg, env),
  scheduled: (event, env, ctx) => ctx.waitUntil(event.cron === SOCIAL_CRON
    ? Social.run(env).catch((e) => console.log("social run failed", e && e.message))
    : A.run(env).catch((e) => console.log("automatic emails failed", e && e.message))),
  async fetch(request, env) {
    const url = new URL(request.url);
    const who = await owner(request, env);
    if (!who) return new Response("Forbidden", { status: 403, headers: { ...SECURITY, "Content-Type": "text/plain", "Cache-Control": "no-store" } });
    if (!url.pathname.startsWith("/api/")) {
      if (request.method !== "GET") return new Response("Method not allowed", { status: 405, headers: SECURITY });
      return asset(url.pathname === "/" ? "/index.html" : url.pathname);
    }
    if (request.method !== "GET" && request.headers.get("X-CRM") !== "1") return fail(403, "Missing the CRM header.");
    try {
      return await api(request, env, who, url.pathname);
    } catch (e) {
      if (e.status && e.status < 500) return fail(e.status, e.message);
      console.log("crm error", e && e.message);
      return fail(e.status || 500, e.status === 503 || e.status === 502 ? e.message : "Something went wrong. Try again.");
    }
  },
};
