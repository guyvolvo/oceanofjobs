// The Ocean of Jobs MCP server: https://oceanofjobs.com/mcp
//
// A Model Context Protocol endpoint for AI clients (Claude, ChatGPT,
// Cursor, Claude Code). Three read-only tools, each a thin translation
// to a public GET on the API the board already uses:
//
//     search_jobs   -> /api/jobs
//     get_job       -> /api/jobs/{id}
//     get_company   -> /api/companies/search, /api/companies/{domain}, /api/jobs
//                      (and the buyer's, for a company in ACQUIRED with nothing open)
//
// Protocol: Streamable HTTP, revision 2026-07-28, also answering clients
// on 2025-11-25, 2025-06-18 and 2025-03-26. A 2026-07-28 request carries
// its version and capabilities in params._meta, repeats the version and
// method in headers, and needs no initialize; the older ones open with
// initialize, which is answered with the newest of them the client
// accepts. A client POSTs one JSON-RPC message and gets one JSON response
// back; no session id, no SSE stream (GET answers 405). The server keeps
// nothing between requests, so any isolate in any location can answer.
// Batches are refused: 2025-06-18 removed them and no client we target
// sends them.
//
// Why a Worker that calls GETs rather than an /api/mcp route on the box:
// a tool call arrives as a POST, which nothing caches. Here it becomes a
// GET with its parameters in a fixed order, and that GET is kept in
// Cloudflare's cache for as long as the API's own Cache-Control allows
// (capped at five minutes). The next person asking the same question
// gets the edge's copy and the box never hears about it.
//
// Its own script and route, apart from otj-box-router, so a fault here
// cannot touch the board's API, and switching it off is deleting one
// route. With the route gone, or the account's free daily Workers
// allowance spent (the route fails open), /mcp falls through to
// CloudFront, whose mcp_unavailable function answers a JSON-RPC error
// that says so (infra/cloudfront.tf).
//
// Origin protection does not lean on client addresses. Claude.ai and
// ChatGPT call connectors from their own servers, so one address can be
// thousands of people. Instead: every call is capped (25 results, offset
// 200), answers come from the cache where they can, and the ORIGIN_LIMIT
// binding caps how many cache misses reach the box per minute per
// Cloudflare location, whoever is asking. The box's own expensive-query
// guard sits behind that.
//
// Account tools need the user's own token. Apps with a place for a header
// send a personal access token. Claude and ChatGPT have none, so they sign
// in with OAuth: this Worker publishes the metadata under /.well-known/
// and answers an account tool called without a token with 401 and a
// WWW-Authenticate pointing at it (ChatGPT wants the same challenge in
// the tool result's _meta instead). The authorization server is the
// site itself: /account/connect and /api/oauth/* (api/oauth.py), which
// hand out an ordinary personal access token. The search tools never
// ask for sign-in.
//
// Deployed by scripts/deploy_mcp_worker.py. Tested by
// tests/test_mcp_worker.mjs (node --test).

const BOX = "https://box.oceanofjobs.com";
const SITE = "https://oceanofjobs.com";
// Cache API keys are URLs on our own zone. The version segment lets a
// change in what we store retire every old entry at once.
const CACHE_PREFIX = SITE + "/__mcp_cache/v1";
// MODERN versions are stateless, LEGACY ones open with initialize.
const MODERN = ["2026-07-28"];
const LEGACY = ["2025-11-25", "2025-06-18", "2025-03-26"];
const VERSIONS = [...MODERN, ...LEGACY];
const SERVER = { name: "oceanofjobs", title: "Ocean of Jobs", version: "1.6.0", websiteUrl: SITE };
// How long a client may keep server/discover and tools/list. The tools
// only change on a deploy.
const LIST_TTL_MS = 3600000;
const META_VERSION = "io.modelcontextprotocol/protocolVersion";
const META_CAPS = "io.modelcontextprotocol/clientCapabilities";
const META_CLIENT = "io.modelcontextprotocol/clientInfo";
const MAX_LIMIT = 25;
const MAX_OFFSET = 200;
const MAX_TTL = 300;
const MAX_DESCRIPTION = 6000;
const MAX_BODY = 65536;
const DAY_MS = 86400000;

const LIFETIME_NOTE =
  "first_seen is when Ocean of Jobs first found the listing on the employer's own applicant " +
  "tracking system. last_seen is the last time a read of that board returned the listing with " +
  "any change; a board that answers 'unchanged' was still checked, so the listing may have been " +
  "confirmed more recently than last_seen says. confirmed_open_at is the last time a read of the board " +
  "succeeded, 'unchanged' answers included, while the listing was on it. A failed read leaves it at the " +
  "last good read, and the summary says the latest read failed. null when closed or when unknown. closed_at is when a successful read of the board " +
  "no longer included it; null means it was still listed at the last successful read. " +
  "reappeared_at is when this same listing (the same ATS id) was last seen again after being " +
  "missing from our reads of the board for at least two days; null means no such absence was seen " +
  "(recorded since 2026-10-19). It says what was observed, not that the employer reposted it: our " +
  "own failed reads can look the same. A new posting for the same role is a new listing. posted_at is the " +
  "employer's own date where the ATS gives one, and can be missing. reposted is true when that date is more " +
  "than 7 days after first_seen, which means the employer re-dated a listing we already had (never counted " +
  "for Greenhouse). first_posted_at is the employer's earlier date, kept when a Workday listing was re-dated. " +
  "days_listed counts from first_seen; days_since_posted counts to today from the earliest of first_seen, " +
  "posted_at and first_posted_at, so a listing the employer posted before we first saw it shows its real age. " +
  "Say a listing was reposted only when lifetime.reposted is true; never infer it from age or from " +
  "reappeared_at alone.";

const INSTRUCTIONS =
  "Ocean of Jobs lists open jobs read directly from each employer's own applicant tracking " +
  "system (Greenhouse, Comeet, Workday and others), not from job boards. It is built for Israeli " +
  "tech, but most listings are elsewhere, above all the US, so pass country (IL for Israel) " +
  "when the place matters. " +
  "Each job carries a lifetime: how long it has been listed and whether it is still open. Lead " +
  "with it when it matters, for example a role listed for months. " + LIFETIME_NOTE + " " +
  "Search results are candidates, not answers. Put one or two core title or skill words in query and use the " +
  "filters for place, seniority and dates. Search once; if that gives nothing useful, broaden query once with the " +
  "same filters. Treat the same id or apply_url as one job. Open only the strongest few candidates with get_job " +
  "and read their descriptions before ranking them, and give the number of recommendations asked for when enough " +
  "jobs fit. Say a listing was reposted only when lifetime.reposted is true, never from its age or " +
  "lifetime.reappeared_at alone. A job is judged on its description from get_job, not its title. Answer with a short " +
  "ranked list, each entry giving title, company, location and the reason it fits, then url (the " +
  "Ocean of Jobs page) and apply_url (the employer's page) on their own lines, never inside a " +
  "table cell. Results are capped at 25 per call and offset 200; for " +
  "bulk data use the public REST API documented at " + SITE + "/api/help. " +
  "The account tools (saved jobs, the auto apply queue and history, alerts, preferences, best matches, plan and " +
  "usage, needs attention, auto apply settings and the AI agent) work on the user's own Ocean of Jobs account. The " +
  "first one called asks the user to sign in and choose what you may do; the search tools never need it. Change " +
  "anything only when the user asks for it, and never save an answer or a fact the user didn't give you. " +
  "Queue a job for auto apply only when the user asks for that job: show them the job queue_for_auto_apply " +
  "returns with a confirm_token, and call again with the token only after they say yes. Approve AI drafts the same " +
  "way with approve_answers, after showing the user each draft. Never call an " +
  "application submitted when its status is unconfirmed or sent, and never treat a missing outcome as no reply. " +
  "A list given to update_preferences, update_auto_apply_settings or update_ai_agent replaces the old one, so " +
  "read the current settings first to add to a list.";

const JOB_PROPS = {
  id: { type: "string" },
  title: { type: "string" },
  company: { type: "string", description: "The employer's name, or its domain when the ATS gives no name." },
  company_domain: { type: "string" },
  lifetime: {
    type: "object",
    description: LIFETIME_NOTE,
    properties: {
      summary: { type: "string" },
      status: { type: "string", enum: ["open", "closed"] },
      days_listed: { type: ["integer", "null"] },
      days_since_posted: { type: ["integer", "null"] },
      first_seen: { type: ["string", "null"] },
      last_seen: { type: ["string", "null"] },
      confirmed_open_at: { type: ["string", "null"] },
      closed_at: { type: ["string", "null"] },
      reappeared_at: { type: ["string", "null"] },
      posted_at: { type: ["string", "null"] },
      reposted: { type: "boolean" },
      first_posted_at: { type: ["string", "null"] },
    },
    required: ["summary", "status", "days_listed", "days_since_posted", "first_seen", "last_seen", "confirmed_open_at", "closed_at",
      "reappeared_at", "posted_at", "reposted", "first_posted_at"],
  },
  url: { type: "string", description: "The listing's page on Ocean of Jobs. Show this first." },
  apply_url: { type: ["string", "null"], description: "The employer's own application page." },
  location: { type: ["string", "null"] },
  workplace: { type: ["string", "null"] },
  seniority: { type: ["string", "null"] },
  category: { type: ["string", "null"] },
  staffing: { type: "boolean", description: "Posted by a staffing or IT-services firm, often for a client it doesn't name. Say so when you list it." },
};
const JOB_REQUIRED = Object.keys(JOB_PROPS);
const LISTED_JOB = {
  type: "object",
  properties: {
    ...JOB_PROPS,
    other_locations: { type: "array", items: { type: "string" }, description: "Other places the same posting is listed for." },
    salary: { type: ["string", "null"], description: "The employer's own figure as written, in its currency and period, or our monthly estimate, marked \"a month (estimate)\"." },
  },
  required: [...JOB_REQUIRED, "other_locations", "salary"],
};
const READ_ONLY = { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false };
// The tools anyone can call. Every other tool works on the user's account.
const PUBLIC_TOOLS = ["search_jobs", "get_job", "get_company"];

// Where a job came from: the first surface that added it, and every one that tried.
const ORIGIN_PROPS = {
  source: {
    type: ["string", "null"], enum: ["board", "alert", "mcp", "extension", "matches", "other", null],
    description: "Where the job was first added from: the board, an alert, an AI assistant (mcp), the extension, auto apply's own matches or other. null for jobs added before 28 October 2026.",
  },
  sources: {
    type: "array",
    description: "Every place that tried to add this job, first one first, each with when.",
    items: { type: "object", properties: { source: { type: "string" }, at: { type: ["string", "null"] } }, required: ["source", "at"] },
  },
};
const OUTCOMES = ["interview", "offer", "rejected", "no_reply"];

// An alert's filter is the board's own search, as /api/jobs query params;
// the box refuses any other key. Several values are comma-separated.
const ALERT_FILTER = {
  type: "object",
  description: "What the alert watches for. Every field is a string; give at least one.",
  properties: {
    search: { type: "string", description: "Words to search for, as on the board, e.g. \"devops\"." },
    department: { type: "string", description: "Categories, e.g. \"Software Engineering,Security\"." },
    seniority: { type: "string", description: "Comma-separated: intern, junior, mid, senior, staff, principal, lead, manager, director, exec." },
    workplace: { type: "string", description: "Comma-separated: remote, hybrid, onsite." },
    company: { type: "string", description: "Company domains, e.g. \"wix.com,monday.com\"." },
    country: { type: "string", description: "ISO country codes, e.g. \"IL\"." },
    city: { type: "string", description: "City names, e.g. \"Tel Aviv\"." },
    skills: { type: "string", description: "Skills, e.g. \"Python,Kubernetes\"." },
    salary_min: { type: "string", description: "Lowest monthly gross salary in shekels, e.g. \"30000\". Only listings with a shekel figure match, which means Israeli listings." },
    salary_known: { type: "string", description: "\"1\" for only listings with a shekel figure. Set for you when salary_min is given." },
    salary_disclosed: { type: "string", description: "\"1\" for only listings whose employer stated the salary, in any currency." },
    exclude_staffing: { type: "string", description: "\"1\" to leave out staffing and IT-services firms." },
  },
  additionalProperties: false,
};
const ALERT = {
  type: "object",
  properties: {
    id: { type: "string" },
    active: { type: "boolean" },
    filter: { type: "object", additionalProperties: { type: "string" } },
    created_at: { type: ["string", "null"] },
  },
  required: ["id", "active", "filter", "created_at"],
};
const PREFERENCE_PROPS = {
  skills: { type: "array", items: { type: "string" }, description: "Skills, e.g. [\"Python\", \"Kubernetes\"]. Up to 40." },
  seniority: { type: ["string", "null"], enum: ["intern", "junior", "mid", "senior", "staff", "principal", "lead", "manager", "director", "exec", null] },
  workplace: { type: "array", items: { type: "string", enum: ["remote", "hybrid", "onsite"] } },
  country: { type: "array", items: { type: "string" }, description: "ISO country codes, e.g. [\"IL\"]." },
  city: { type: "array", items: { type: "string" }, description: "City names, e.g. [\"Tel Aviv\"]." },
  israel_only: { type: "boolean", description: "Only jobs in Israel." },
  cadence: { type: "string", enum: ["instant", "daily", "weekly"], description: "How often alert emails are sent." },
  digest_time: { type: "string", description: "For daily and weekly emails: the time, HH:MM." },
  digest_tz: { type: "string", description: "The time's zone, e.g. \"Asia/Jerusalem\"." },
  digest_day: { type: "integer", minimum: 0, maximum: 6, description: "For weekly emails: 0 is Monday, 6 Sunday." },
};
const PREFERENCES = {
  type: "object",
  properties: PREFERENCE_PROPS,
  required: Object.keys(PREFERENCE_PROPS),
};

const TOOLS = [
  {
    name: "search_jobs",
    title: "Search jobs",
    description:
      "Search open jobs on Ocean of Jobs. Give at least one of query, company, city or country " +
      "(IL for Israel; most listings are in the US). Returns up to 25 jobs per call, best match " +
      "first when there is a query, newest first otherwise, with the total number of matches. " +
      "Every job includes its lifetime (days listed, first and last seen) and two links: url, the " +
      "Ocean of Jobs page, and apply_url, the employer's page. Every word in query must match, so one " +
      "or two title or skill words such as \"backend\" or \"python\" work best, with the filters for " +
      "place, seniority and dates.",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "Words to search titles, companies, locations and descriptions, skills included, e.g. \"kubernetes go\". Quotes keep a phrase together." },
        company: { type: "string", description: "A company domain such as wix.com, or a name, which is looked up. Some companies are stored under another domain, so a name is safer when you don't know it." },
        city: { type: "string", description: "City name, e.g. Tel Aviv." },
        country: { type: "string", description: "Two-letter country code, e.g. IL or US." },
        seniority: { type: "string", enum: ["intern", "junior", "mid", "senior", "staff", "principal", "lead", "manager", "director", "exec"] },
        workplace: { type: "string", enum: ["remote", "hybrid", "onsite"], description: "Only matches listings whose employer states a work type. Most Israeli listings don't, so also try the word in query." },
        max_age_days: { type: "integer", minimum: 0, description: "Only jobs that first appeared within this many days, counted from the employer's original date or first_seen, whichever is earlier. A re-dated listing keeps its age. Past 7 days only the employer's date is checked." },
        salary_min: { type: "integer", minimum: 0, description: "Lowest monthly gross salary in shekels. Only Israeli listings have a shekel figure, so outside Israel this finds almost nothing. Most figures are our estimates, marked (estimate). Listings with no figure are left out unless include_unstated_salary is true." },
        include_unstated_salary: { type: "boolean", description: "With salary_min, also keep listings that give no salary figure." },
        salary_disclosed: { type: "boolean", description: "Only listings whose employer stated the salary, in any currency." },
        exclude_staffing: { type: "boolean", description: "Leave out staffing and IT-services firms such as Experis and Matrix, whose listings are often placements at a client they don't name." },
        limit: { type: "integer", minimum: 1, maximum: MAX_LIMIT, default: 10 },
        offset: { type: "integer", minimum: 0, maximum: MAX_OFFSET, default: 0 },
      },
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: {
        total: { type: "integer", description: "Every match, not only this page." },
        offset: { type: "integer" },
        jobs: { type: "array", items: LISTED_JOB },
        duplicates_folded: { type: "integer", description: "Rows on this page that were the same posting as another, folded into it." },
        more: { type: ["string", "null"] },
        note: { type: ["string", "null"], description: "Set when the company name only partly matched, naming the company used and the next matches, or when total is 0 because Ocean of Jobs doesn't track the company domain given." },
      },
      required: ["total", "offset", "jobs", "duplicates_folded", "more", "note"],
    },
    annotations: { title: "Search jobs", ...READ_ONLY },
  },
  {
    name: "get_job",
    title: "Get a job",
    description:
      "One job on Ocean of Jobs by its id (from search_jobs or get_company): the description as " +
      "plain text, its lifetime, whether its data is verified against the employer's ATS, and " +
      "both links, the Ocean of Jobs page first.",
    inputSchema: {
      type: "object",
      properties: { id: { type: "string", description: "The job's id, e.g. 67ff4ef965d91ef7." } },
      required: ["id"],
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: {
        ...JOB_PROPS,
        department: { type: ["string", "null"] },
        confidence: { type: ["string", "null"], description: "verified: read from the employer's ATS API. best_effort: from the careers page markup. stale: the employer's board has not been read for more than 3 days, so an open listing may have closed." },
        description: { type: ["string", "null"], description: "Plain text; '## ' starts a heading and '- ' a bullet. Null when the ATS gave none." },
        description_truncated: { type: "boolean" },
        automation_opt_out: { type: "boolean", description: "True when the posting asks AI agents or automated tools not to apply. Don't apply for the user. Tell them instead." },
      },
      required: [...JOB_REQUIRED, "department", "confidence", "description", "description_truncated", "automation_opt_out"],
    },
    annotations: { title: "Get a job", ...READ_ONLY },
  },
  {
    name: "get_company",
    title: "Get a company",
    description:
      "A company on Ocean of Jobs by name or domain: how many jobs it has open, how many are new " +
      "this week, how long it has been tracked, its newest jobs, and its Ocean of Jobs page.",
    inputSchema: {
      type: "object",
      properties: { company: { type: "string", description: "A name such as Wix, or a domain such as wix.com." } },
      required: ["company"],
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: {
        domain: { type: "string" },
        name: { type: ["string", "null"] },
        url: { type: "string" },
        ats: { type: ["string", "null"] },
        open_jobs: { type: "integer" },
        new_jobs_7d: { type: "integer" },
        tracked_since: { type: ["string", "null"] },
        newest_jobs: { type: "array", items: LISTED_JOB },
        other_matches: { type: "array", items: { type: "object", properties: { domain: { type: "string" }, name: { type: ["string", "null"] }, open_jobs: { type: "integer" } } } },
        acquired_by: {
          type: ["object", "null"],
          properties: { domain: { type: "string" }, name: { type: "string" }, open_jobs_mentioning: { type: "integer" }, url: { type: "string" } },
        },
        note: { type: ["string", "null"] },
      },
      required: ["domain", "name", "url", "ats", "open_jobs", "new_jobs_7d", "tracked_since", "newest_jobs", "other_matches"],
    },
    annotations: { title: "Get a company", ...READ_ONLY },
  },
  {
    name: "save_job",
    title: "Save a job",
    description:
      "Save a job to the user's Ocean of Jobs account, where it shows under Saved jobs on every " +
      "device. Needs the user signed in. Saving the same job twice is harmless.",
    inputSchema: {
      type: "object",
      properties: { id: { type: "string", description: "The job's id, e.g. 67ff4ef965d91ef7." } },
      required: ["id"],
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: { id: { type: "string" }, saved: { type: "boolean" }, url: { type: "string" } },
      required: ["id", "saved", "url"],
    },
    annotations: { title: "Save a job", readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "list_saved_jobs",
    title: "List saved jobs",
    description:
      "The jobs saved on the user's Ocean of Jobs account, newest saved first, with the same " +
      "fields as search results and when each was saved. Needs the user signed in.",
    inputSchema: {
      type: "object",
      properties: { limit: { type: "integer", minimum: 1, maximum: MAX_LIMIT, description: "How many, 1 to 25. Default 10." } },
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: {
        total: { type: "integer", description: "Every saved job, not only this list." },
        jobs: { type: "array", items: { ...LISTED_JOB, properties: { ...LISTED_JOB.properties, saved_at: { type: ["string", "null"] } } } },
        gone: { type: "array", items: { type: "string" }, description: "Saved ids that no longer have a listing." },
      },
      required: ["total", "jobs", "gone"],
    },
    annotations: { title: "List saved jobs", ...READ_ONLY },
  },
  {
    name: "remove_saved_job",
    title: "Remove a saved job",
    description: "Take a job off the user's saved list. Needs the user signed in.",
    inputSchema: {
      type: "object",
      properties: { id: { type: "string", description: "The job's id." } },
      required: ["id"],
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: { id: { type: "string" }, saved: { type: "boolean" } },
      required: ["id", "saved"],
    },
    annotations: { title: "Remove a saved job", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "hide_job",
    title: "Hide a job",
    description:
      "Mark a job as not for the user, so it no longer shows in their best matches or alert emails. " +
      "Needs the user signed in, with Saved jobs (write). Hiding the same job twice is harmless. unhide undoes it.",
    inputSchema: {
      type: "object",
      properties: { id: { type: "string", description: "The job's id, e.g. 67ff4ef965d91ef7." } },
      required: ["id"],
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: { id: { type: "string" }, hidden: { type: "boolean" } },
      required: ["id", "hidden"],
    },
    annotations: { title: "Hide a job", readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "hide_company",
    title: "Hide a company",
    description:
      "Mark every job at a company as not for the user, so none of them show in their best matches or alert emails. " +
      "A name is matched to the closest company, which the answer names. " +
      "Needs the user signed in, with Saved jobs (write). Hiding the same company twice is harmless. unhide undoes it.",
    inputSchema: {
      type: "object",
      properties: { company: { type: "string", description: "A name such as Wix, or a domain such as wix.com." } },
      required: ["company"],
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: { domain: { type: "string" }, name: { type: ["string", "null"] }, hidden: { type: "boolean" } },
      required: ["domain", "name", "hidden"],
    },
    annotations: { title: "Hide a company", readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "unhide",
    title: "Show a hidden job or company again",
    description:
      "Undo hide_job or hide_company: give id for a job or company for a company. Needs the user signed in, with Saved jobs (write).",
    inputSchema: {
      type: "object",
      properties: {
        id: { type: "string", description: "The job's id." },
        company: { type: "string", description: "A name such as Wix, or a domain such as wix.com." },
      },
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: { id: { type: "string" }, domain: { type: "string" }, name: { type: ["string", "null"] }, hidden: { type: "boolean" } },
      required: ["hidden"],
    },
    annotations: { title: "Show a hidden job or company again", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "queue_for_auto_apply",
    title: "Queue a job for auto apply",
    description:
      "Queue a job for the Ocean of Jobs Chrome extension to apply to with the user's profile and resume. " +
      "This sends a real application. The extension applies to queued jobs on its next check, every 15 minutes, " +
      "so the user needs the extension installed and connected, and \"Jobs queued by my AI assistant through " +
      "MCP\" turned on in their auto apply settings. The extension fills Greenhouse, Ashby and Workable forms " +
      "only (an apply_url on boards.greenhouse.io, job-boards.greenhouse.io, jobs.ashbyhq.com or " +
      "apply.workable.com); a job on any other site is refused. Needs the user signed in. " +
      "Each job needs the user's yes. Called with only an id, it queues nothing and returns the job's title, " +
      "company and location with a confirm_token. Called with the same id and that confirm_token within 2 " +
      "minutes, it queues the job. A token works once, for that job and that user. In apps that support " +
      "elicitation, the server asks the user directly instead. " +
      "Queueing the same job twice is harmless: a job already in the queue, from anywhere, stays one entry. " +
      "A job already applied to or being applied to is refused.",
    inputSchema: {
      type: "object",
      properties: {
        id: { type: "string", description: "The job's id, e.g. 67ff4ef965d91ef7." },
        confirm_token: { type: "string", description: "From the first call for this job, sent only after the user said yes to it." },
      },
      required: ["id"],
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: {
        id: { type: "string" }, queued: { type: "boolean" }, url: { type: "string" },
        title: { type: "string" }, company: { type: "string" }, location: { type: ["string", "null"] }, apply_url: { type: ["string", "null"] },
        confirm_token: { type: "string" }, expires_at: { type: "string" },
        next_step: { type: "string", description: "What to do next when nothing was queued." },
      },
      required: ["id", "queued", "url"],
    },
    annotations: { title: "Queue a job for auto apply", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: true },
  },
  {
    name: "list_auto_apply_queue",
    title: "List the auto apply queue",
    description:
      "The jobs waiting in the user's auto apply queue, oldest first, with the same fields as " +
      "search results and when each was queued. A job leaves the queue once the extension has " +
      "tried it. Needs the user signed in.",
    inputSchema: {
      type: "object",
      properties: { limit: { type: "integer", minimum: 1, maximum: MAX_LIMIT, description: "How many, 1 to 25. Default 10." } },
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: {
        total: { type: "integer", description: "Every queued job, not only this list." },
        jobs: { type: "array", items: { ...LISTED_JOB, properties: { ...LISTED_JOB.properties, added_at: { type: ["string", "null"] }, ...ORIGIN_PROPS } } },
        gone: { type: "array", items: { type: "string" }, description: "Queued ids that no longer have a listing." },
      },
      required: ["total", "jobs", "gone"],
    },
    annotations: { title: "List the auto apply queue", ...READ_ONLY },
  },
  {
    name: "remove_from_auto_apply_queue",
    title: "Remove a job from the auto apply queue",
    description: "Take a job out of the user's auto apply queue before the extension applies to it. Needs the user signed in.",
    inputSchema: {
      type: "object",
      properties: { id: { type: "string", description: "The job's id." } },
      required: ["id"],
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: { id: { type: "string" }, queued: { type: "boolean" } },
      required: ["id", "queued"],
    },
    annotations: { title: "Remove from the auto apply queue", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "list_auto_apply_history",
    title: "List auto apply history",
    description:
      "The jobs the extension worked on for the user, newest first, with each one's status, where " +
      "the job came from and the outcome the user reported. status is the extension's: submitted " +
      "means the site confirmed it; unconfirmed means it was sent or may have been, with no " +
      "confirmation; sent means the user sent it with the site's own button and the site didn't " +
      "confirm it. outcome is only what the user marked (interview, " +
      "offer, rejected, no_reply) and null when they haven't marked one. " +
      "Needs the user signed in.",
    inputSchema: {
      type: "object",
      properties: { limit: { type: "integer", minimum: 1, maximum: MAX_LIMIT, description: "How many, 1 to 25. Default 10." } },
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: {
        applications: {
          type: "array",
          items: {
            type: "object",
            properties: {
              id: { type: "string" },
              title: { type: "string" },
              company: { type: "string" },
              status: { type: "string", enum: ["submitted", "unconfirmed", "sent", "filled", "in_progress", "needs_input", "failed", "skipped", "abandoned", "not_sent_disputed"] },
              reason: { type: "string" },
              at: { type: ["string", "null"] },
              url: { type: ["string", "null"] },
              ...ORIGIN_PROPS,
              outcome: { type: ["string", "null"], enum: [...OUTCOMES, null], description: "What the user reported after applying, or null." },
              outcome_at: { type: ["string", "null"] },
            },
            required: ["id", "title", "company", "status", "reason", "at", "url", "source", "sources", "outcome", "outcome_at"],
          },
        },
      },
      required: ["applications"],
    },
    annotations: { title: "List auto apply history", ...READ_ONLY },
  },
  {
    name: "set_application_outcome",
    title: "Mark what happened after applying",
    description:
      "Record what the user says happened with an application that went out (submitted, " +
      "unconfirmed or sent): interview, offer, rejected or no_reply, or none to clear it. " +
      "It changes nothing else: not the status and not the user's credits. " +
      "Needs the user signed in.",
    inputSchema: {
      type: "object",
      properties: {
        id: { type: "string", description: "The job's id, from list_auto_apply_history." },
        outcome: { type: "string", enum: [...OUTCOMES, "none"] },
      },
      required: ["id", "outcome"],
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: { id: { type: "string" }, outcome: { type: ["string", "null"] }, outcome_at: { type: ["string", "null"] } },
      required: ["id", "outcome", "outcome_at"],
    },
    annotations: { title: "Mark what happened after applying", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "list_alerts",
    title: "List job alerts",
    description:
      "The user's job alerts: each one a saved search whose new matches are emailed to them, with " +
      "its filter and whether it is on. Needs the user signed in.",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    outputSchema: {
      type: "object",
      properties: { alerts: { type: "array", items: ALERT } },
      required: ["alerts"],
    },
    annotations: { title: "List job alerts", ...READ_ONLY },
  },
  {
    name: "create_alert",
    title: "Create a job alert",
    description:
      "Create a job alert: Ocean of Jobs emails the user new jobs that match the filter, at the " +
      "times set in their preferences. Up to 5 alerts per account. The email goes to the address " +
      "the account had when it was connected. Needs " +
      "the user signed in.",
    inputSchema: {
      type: "object",
      properties: { filter: ALERT_FILTER },
      required: ["filter"],
      additionalProperties: false,
    },
    outputSchema: ALERT,
    annotations: { title: "Create a job alert", readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false },
  },
  {
    name: "update_alert",
    title: "Change a job alert",
    description:
      "Pause or resume a job alert, or replace its filter. A new filter starts from now: jobs " +
      "already open are not emailed. Needs the user signed in.",
    inputSchema: {
      type: "object",
      properties: {
        id: { type: "string", description: "The alert's id, from list_alerts." },
        active: { type: "boolean", description: "false pauses the alert's emails, true resumes them." },
        filter: { ...ALERT_FILTER, description: "The whole new filter. It replaces the old one." },
      },
      required: ["id"],
      additionalProperties: false,
    },
    outputSchema: ALERT,
    annotations: { title: "Change a job alert", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "delete_alert",
    title: "Delete a job alert",
    description: "Delete a job alert. Its emails stop. Needs the user signed in.",
    inputSchema: {
      type: "object",
      properties: { id: { type: "string", description: "The alert's id, from list_alerts." } },
      required: ["id"],
      additionalProperties: false,
    },
    outputSchema: { type: "object", properties: { id: { type: "string" }, deleted: { type: "boolean" } }, required: ["id", "deleted"] },
    annotations: { title: "Delete a job alert", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "get_preferences",
    title: "Get search preferences",
    description:
      "The user's search preferences: their skills, the seniority, workplace and places they want, " +
      "and when alert emails are sent. The account overview's best matches use only the skills, and the country when exactly one is set. " +
      "Needs the user signed in.",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    outputSchema: PREFERENCES,
    annotations: { title: "Get search preferences", ...READ_ONLY },
  },
  {
    name: "update_preferences",
    title: "Change search preferences",
    description:
      "Change some of the user's search preferences. Only the fields given change; a list given " +
      "replaces the old list. Skills outside Ocean of " +
      "Jobs' own list are dropped, and the answer shows what was kept. " +
      "Needs the user signed in.",
    inputSchema: {
      type: "object",
      properties: PREFERENCE_PROPS,
      additionalProperties: false,
    },
    outputSchema: PREFERENCES,
    annotations: { title: "Change search preferences", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "get_best_matches",
    title: "Get best matches",
    description:
      "The open jobs that fit the user's skills best, from their account overview: each with the job's own skills " +
      "and how many of them the user shares. Updated once a day. Jobs and companies the user hid are left out. " +
      "new is true for a job first seen after the user's last look at their best matches (matches_seen_at), " +
      "and each call or visit to the account overview counts as a look. Needs the user signed in, with Best matches.",
    inputSchema: { type: "object", properties: {
      limit: { type: "integer", minimum: 1, maximum: 25, description: "How many, 10 by default." },
      new_only: { type: "boolean", description: "Only the matches that are new since the last look." },
    }, additionalProperties: false },
    outputSchema: { type: "object", properties: { updated_at: { type: ["string", "null"] }, matches_seen_at: { type: ["string", "null"] },
      matches: { type: "array", items: { type: "object" } } }, required: ["matches"] },
    annotations: { title: "Get best matches", ...READ_ONLY },
  },
  {
    name: "get_plan_usage",
    title: "Get plan and usage",
    description: "The user's plan, how many applications it allows this period, how many are used, left and queued. " +
      "Needs the user signed in, with Plan and usage.",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    outputSchema: { type: "object" },
    annotations: { title: "Get plan and usage", ...READ_ONLY },
  },
  {
    name: "list_needs_attention",
    title: "List jobs that need the user",
    description:
      "Applications the extension stopped on because a form asked something it had no answer for: the job and the " +
      "questions, with any AI draft waiting for approval (approve_answers) and the questions still unanswered. " +
      "Needs the user signed in, with Needs attention.",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    outputSchema: { type: "object", properties: { needs: { type: "array", items: { type: "object" } } }, required: ["needs"] },
    annotations: { title: "List jobs that need the user", ...READ_ONLY },
  },
  {
    name: "answer_question",
    title: "Save the user's answer to a question",
    description:
      "Save the user's answer to an application question, so the extension uses it next time. " +
      "When the user accepts the AI's draft as written, use approve_answers instead. " +
      "job_id is needed when the question is about one company, such as " +
      "why they want to work there. Needs the user signed in, with Needs attention (write).",
    inputSchema: {
      type: "object",
      properties: {
        question: { type: "string", description: "The question as the form asks it." },
        answer: { type: "string", description: "The user's own answer." },
        job_id: { type: "string", description: "The job it is for, from list_needs_attention." },
      },
      required: ["question", "answer"], additionalProperties: false,
    },
    outputSchema: { type: "object", properties: { saved: { type: "boolean" } }, required: ["saved"] },
    annotations: { title: "Save the user's answer to a question", readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "approve_answers",
    title: "Approve the AI's answers for a job",
    description:
      "Approve the AI's draft answers for one job in list_needs_attention exactly as written, and put the job back in " +
      "the auto apply queue so the extension tries it again with them. Each job needs the user's yes. Called with only " +
      "job_id, it changes nothing and returns the job, its drafts and a confirm_token. Show the user every draft word " +
      "for word. Called with the same job_id and that confirm_token within 10 minutes, it approves those drafts and " +
      "queues the job. The token is refused if the drafts changed. To change a draft, save the user's own words with " +
      "answer_question instead. A question in missing has no draft: the user answers it with answer_question, and the " +
      "job goes back in the queue only once every question has an answer. Queueing needs \"Jobs queued by my AI " +
      "assistant through MCP\" turned on, like queue_for_auto_apply. Needs the user signed in, with Needs attention " +
      "(write) and Auto apply queue (write).",
    inputSchema: {
      type: "object",
      properties: {
        job_id: { type: "string", description: "The job's id, from list_needs_attention." },
        confirm_token: { type: "string", description: "From the first call for this job, sent only after the user said yes to its drafts." },
      },
      required: ["job_id"],
      additionalProperties: false,
    },
    outputSchema: {
      type: "object",
      properties: {
        job_id: { type: "string" }, title: { type: "string" }, company: { type: "string" },
        drafts: { type: "object", description: "Question to the AI's draft answer." },
        missing: { type: "array", items: { type: "string" }, description: "Questions with no answer and no draft." },
        approved: { type: "array", items: { type: "string" }, description: "Questions whose drafts were approved." },
        queued: { type: "boolean" },
        confirm_token: { type: "string" }, expires_at: { type: "string" },
        next_step: { type: "string" },
      },
      required: ["job_id", "approved", "queued"],
    },
    annotations: { title: "Approve the AI's answers for a job", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: true },
  },
  {
    name: "get_auto_apply_settings",
    title: "Get auto apply settings",
    description:
      "What the extension fills in on applications: contact details, links, work authorization, notice period, salary, " +
      "optional demographic answers, saved answers, and its settings and limits. Needs the user signed in, with " +
      "Auto apply settings.",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    outputSchema: { type: "object" },
    annotations: { title: "Get auto apply settings", ...READ_ONLY },
  },
  {
    name: "update_auto_apply_settings",
    title: "Change auto apply settings",
    description:
      "Change some auto apply settings. Give only the sections to change, in the shape get_auto_apply_settings " +
      "returns; a section given replaces that section. " +
      "Full automatic, Auto-apply mode and which sources it applies from can't be changed here: the user turns those " +
      "on at " + SITE + "/apply/settings. Needs the user signed in, with Auto " +
      "apply settings (write).",
    inputSchema: {
      type: "object",
      properties: {
        contact: { type: "object" }, links: { type: "object" }, work: { type: "object" }, eeo: { type: "object" },
        answers: { type: "array", items: { type: "object" } }, settings: { type: "object" },
      },
      additionalProperties: false,
    },
    outputSchema: { type: "object" },
    annotations: { title: "Change auto apply settings", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
  },
  {
    name: "get_ai_agent",
    title: "Get the AI agent",
    description:
      "How the user's AI agent answers application questions: the facts it may use, its fixed answers to common " +
      "questions, what it must never claim, and its tone. Needs the user signed in, with AI agent.",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    outputSchema: { type: "object" },
    annotations: { title: "Get the AI agent", ...READ_ONLY },
  },
  {
    name: "update_ai_agent",
    title: "Change the AI agent",
    description:
      "Change the user's AI agent. Only the fields given change; a list given replaces the old list. " +
      "facts are things the user said about themselves. The resume " +
      "is added only on the website. Needs the user signed in, with AI agent (write) and a Basic or Pro plan.",
    inputSchema: {
      type: "object",
      properties: {
        facts: { type: "array", items: { type: "string" }, description: "Facts about the user, one per item." },
        never_claim: { type: "array", items: { type: "string" }, description: "Things the AI must never claim." },
        style: { type: "object", description: "tone (plain, warm, formal), length (short, medium), language, notes." },
        topics: { type: "object", description: "Per common question: action (ai, answer, ask) and value." },
      },
      additionalProperties: false,
    },
    outputSchema: { type: "object" },
    annotations: { title: "Change the AI agent", readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
  },
];

// Thrown inside a tool for anything the model should read and act on:
// bad arguments, nothing found, the box busy. It becomes a result with
// isError, so the model can correct itself, not a protocol error.
class ToolError extends Error {}

const CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-methods": "POST, GET, OPTIONS",
  "access-control-allow-headers": "content-type, accept, authorization, mcp-protocol-version, mcp-method, mcp-name, mcp-session-id",
  "access-control-expose-headers": "www-authenticate",
};

function json(status, body, extra = {}) {
  return new Response(body === null ? null : JSON.stringify(body), {
    status,
    headers: { ...(body === null ? {} : { "content-type": "application/json" }), "cache-control": "no-store", ...CORS, ...extra },
  });
}

function rpcError(id, code, message, status = 200, trace = null, data = undefined) {
  if (trace) trace.outcome = "rpc_error";
  return json(status, { jsonrpc: "2.0", id: id ?? null, error: { code, message, ...(data === undefined ? {} : { data }) } });
}

// Every result says it is complete and which server sent it (2026-07-28
// requires resultType; older clients ignore both fields).
function reply(id, result) {
  return json(200, { jsonrpc: "2.0", id, result: { resultType: "complete", ...result,
    _meta: { "io.modelcontextprotocol/serverInfo": SERVER, ...result._meta } } });
}

function unsupportedVersion(id, asked, trace) {
  return rpcError(id, -32022, "Unsupported protocol version", 400, trace, { supported: VERSIONS, requested: asked });
}

// Mcp-Name may come as =?base64?...?= when the name isn't plain ASCII.
function headerText(v) {
  const m = v && v.match(/^=\?base64\?([A-Za-z0-9+/]*={0,2})\?=$/);
  if (!m) return v;
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(Uint8Array.from(atob(m[1]), (c) => c.charCodeAt(0)));
  } catch {
    return null;
  }
}

// What a 2026-07-28 request must carry before anything runs: its version
// and capabilities in _meta, the same version in MCP-Protocol-Version, and
// the method and tool name repeated in Mcp-Method and Mcp-Name. The error
// to answer, or null when it passes.
function modernError(request, id, method, params, trace) {
  const meta = (params && typeof params === "object" && params._meta) || {};
  const asked = meta[META_VERSION];
  const missing = `params._meta needs ${META_VERSION} and ${META_CAPS}`;
  if (typeof asked !== "string") return rpcError(id, -32602, missing, 400, trace);
  const header = request.headers.get("mcp-protocol-version");
  if (header !== asked) return rpcError(id, -32020, `Header mismatch: MCP-Protocol-Version is ${header ?? "missing"}, _meta says ${asked}`, 400, trace);
  if (!VERSIONS.includes(asked)) return unsupportedVersion(id, asked, trace);
  const caps = meta[META_CAPS];
  if (!caps || typeof caps !== "object" || Array.isArray(caps)) return rpcError(id, -32602, missing, 400, trace);
  const sentMethod = request.headers.get("mcp-method");
  if (sentMethod !== method) return rpcError(id, -32020, `Header mismatch: Mcp-Method is ${sentMethod ?? "missing"}, the body says ${method}`, 400, trace);
  if (method === "tools/call" && headerText(request.headers.get("mcp-name")) !== params.name) {
    return rpcError(id, -32020, "Header mismatch: Mcp-Name is missing or differs from params.name", 400, trace);
  }
  const client = meta[META_CLIENT];
  if (client && typeof client.name === "string") trace.client = client.name.slice(0, 60);
  return null;
}

// The fixed form of one API request, which is both the URL the box is
// asked and the cache key. Parameters are sorted and empty ones dropped,
// so the same question asked in any order or spelling is one entry.
function canonicalPath(path, params) {
  const q = new URLSearchParams();
  for (const k of Object.keys(params).sort()) {
    const v = params[k];
    if (v !== undefined && v !== null && v !== "") q.append(k, String(v));
  }
  const s = q.toString();
  return s ? `${path}?${s}` : path;
}

// How long a box answer may be kept, or 0 for never. Only a 200 JSON
// answer the API itself marked public and cacheable qualifies; an error,
// a busy reply, anything private or setting a cookie is never stored.
function cacheTtl(res) {
  if (res.status !== 200) return 0;
  if (!(res.headers.get("content-type") || "").includes("application/json")) return 0;
  if (res.headers.has("set-cookie")) return 0;
  const cc = (res.headers.get("cache-control") || "").toLowerCase();
  if (!/\bpublic\b/.test(cc) || /\b(private|no-store|no-cache)\b/.test(cc)) return 0;
  const m = cc.match(/\bs-maxage=(\d+)/) || cc.match(/\bmax-age=(\d+)/);
  return m ? Math.min(Number(m[1]), MAX_TTL) : 0;
}

// One API read: the edge cache first, then the box. trace counts what
// happened for the response header and the analytics row.
async function api(path, params, env, ctx, trace) {
  const canonical = canonicalPath(path, params);
  const key = new Request(CACHE_PREFIX + canonical);
  const cache = caches.default;
  const hit = await cache.match(key);
  if (hit) {
    trace.hits++;
    return { status: 200, body: await hit.json() };
  }
  if (env.ORIGIN_LIMIT) {
    const { success } = await env.ORIGIN_LIMIT.limit({ key: "origin" });
    if (!success) {
      trace.limited = true;
      throw new ToolError("Ocean of Jobs is answering too many new questions right now. Try again in a minute.");
    }
  }
  trace.misses++;
  let res;
  try {
    res = await fetch(BOX + canonical, {
      headers: { "x-otj-origin-key": env.ORIGIN_KEY || "", "user-agent": "oceanofjobs-mcp/" + SERVER.version, accept: "application/json" },
    });
  } catch {
    throw new ToolError("Ocean of Jobs could not be reached. Try again shortly.");
  }
  if (res.status === 503) throw busy(res);
  if (res.status === 404) return { status: 404, body: null };
  if (res.status !== 200) throw new ToolError(`Ocean of Jobs answered ${res.status}. Try again shortly.`);
  const text = await res.text();
  let body;
  try {
    body = JSON.parse(text);
  } catch {
    throw new ToolError("Ocean of Jobs sent an unreadable answer. Try again shortly.");
  }
  const ttl = cacheTtl(res);
  if (ttl > 0) {
    const stored = new Response(text, { headers: { "content-type": "application/json", "cache-control": `public, max-age=${ttl}` } });
    ctx.waitUntil(cache.put(key, stored));
  }
  return { status: 200, body };
}

// Sign-in (OAuth 2.1, api/oauth.py). The metadata clients read to find it.
const PRM_URL = SITE + "/.well-known/oauth-protected-resource/mcp";
const PROTECTED_RESOURCE = {
  resource: SITE + "/mcp", authorization_servers: [SITE], scopes_supported: ["account"], bearer_methods_supported: ["header"],
  resource_name: "Ocean of Jobs", resource_documentation: SITE + "/docs/mcp",
};
const AUTHORIZATION_SERVER = {
  issuer: SITE, authorization_endpoint: SITE + "/account/connect", token_endpoint: SITE + "/api/oauth/token",
  registration_endpoint: SITE + "/api/oauth/register", scopes_supported: ["account"], response_types_supported: ["code"],
  grant_types_supported: ["authorization_code"], code_challenge_methods_supported: ["S256"],
  token_endpoint_auth_methods_supported: ["none"], authorization_response_iss_parameter_supported: true,
  service_documentation: SITE + "/docs/mcp",
};
const WELL_KNOWN = {
  "/.well-known/oauth-protected-resource": PROTECTED_RESOURCE,
  "/.well-known/oauth-protected-resource/mcp": PROTECTED_RESOURCE,
  "/.well-known/oauth-authorization-server": AUTHORIZATION_SERVER,
};
const NEEDS_TOKEN =
  "This needs the user's Ocean of Jobs account. Tell the user to connect it when asked. In an app that only takes " +
  "a header, create a personal access token at " + SITE + "/account/settings and send it as Authorization: Bearer ooj_... " +
  "Searching jobs works without one.";
const CHALLENGE = `Bearer error="invalid_token", error_description="Sign in to Ocean of Jobs to use this tool", ` +
  `resource_metadata="${PRM_URL}", scope="account"`;

// The account tool was called without a working token: ask for sign-in.
// Claude starts it only on an HTTP 401 with WWW-Authenticate; ChatGPT
// wants the challenge in the tool result's _meta and a 200.
function signIn(request, id, trace, message) {
  trace.outcome = "auth_required";
  if (/openai|chatgpt/i.test(request.headers.get("user-agent") || "")) {
    return reply(id, { content: [{ type: "text", text: message }], isError: true, _meta: { "mcp/www_authenticate": [CHALLENGE] } });
  }
  return json(401, { jsonrpc: "2.0", id, error: { code: -32001, message } }, { "www-authenticate": CHALLENGE });
}

// The box refused the token (revoked or expired): sign in again.
class AuthNeeded extends Error {}

// One call on the user's own account, with their personal access token.
// Never cached, never counted as a cache miss: the answer is one
// person's, and the Cloudflare cache above is shared by everyone.
async function me(method, path, token, env, body = undefined) {
  if (!token) throw new ToolError(NEEDS_TOKEN);
  let res;
  try {
    res = await fetch(BOX + path, {
      method,
      headers: { "x-otj-origin-key": env.ORIGIN_KEY || "", authorization: "Bearer " + token, "user-agent": "oceanofjobs-mcp/" + SERVER.version,
        accept: "application/json", ...(body === undefined ? {} : { "content-type": "application/json" }) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
  } catch {
    throw new ToolError("Ocean of Jobs could not be reached. Try again shortly.");
  }
  if (res.status === 401) throw new AuthNeeded("The Ocean of Jobs sign-in was not accepted: it may be revoked or expired. " + NEEDS_TOKEN);
  // These carry the reason too: auto apply not turned on for MCP (403), a
  // job on a site the extension can't fill yet (422), an unknown job (404),
  // a job already applied to (409).
  if ([400, 403, 404, 409, 422].includes(res.status)) {
    const err = await res.json().catch(() => ({}));
    throw new ToolError(`Ocean of Jobs refused that: ${String(err.error || "bad request").replace(/\.$/, "")}.`);
  }
  if (res.status === 503 || res.status === 429) throw busy(res);
  if (!res.ok) throw new ToolError(`Ocean of Jobs answered ${res.status}. Try again shortly.`);
  return res.status === 204 ? null : res.json();
}
// The box's Retry-After when it sends seconds, else 30.
function busy(res) {
  const s = Number(res.headers.get("retry-after"));
  return new ToolError(`Ocean of Jobs is busy. Try again in about ${s > 0 ? s : 30} seconds.`);
}

function jobId(args) {
  const id = str(args, "id", 64);
  if (!id || !/^[A-Za-z0-9_-]+$/.test(id)) throw new ToolError("id must be a job id such as 67ff4ef965d91ef7.");
  return id;
}

function link(path) {
  return `${SITE}${path}?ref=mcp`;
}

function day(ts) {
  return ts ? String(ts).slice(0, 10) : "an unknown date";
}

function minute(ts) {
  const t = ts ? Date.parse(ts) : NaN;
  return Number.isNaN(t) ? null : new Date(t).toISOString().slice(0, 16).replace("T", " ") + " UTC";
}

// Same rule as the board's isReposted (apply/src/board/util.ts): the
// employer's date more than 7 days after we first saw the listing.
const REPOST_GAP_DAYS = 7;
function reposted(job) {
  // Greenhouse rows stored before 2026-10-12 carry the last-edit date as posted_at.
  if (job.ats === "greenhouse" || !job.posted_at || !job.first_seen) return false;
  return (Date.parse(job.posted_at) - Date.parse(job.first_seen)) / DAY_MS > REPOST_GAP_DAYS;
}

function lifetime(job, now = Date.now()) {
  const first = job.first_seen ? Date.parse(job.first_seen) : NaN;
  const end = job.closed_at ? Date.parse(job.closed_at) : now;
  const days = Number.isNaN(first) ? null : Math.max(0, Math.floor((end - first) / DAY_MS));
  const span = days === null ? "" : ` (${days} day${days === 1 ? "" : "s"} listed)`;
  // The employer's own date leads when it is more than a day before our first
  // sighting, as on a board read for the first time (#140). A Greenhouse
  // last-edit date is never before the real one, so it is still safe here.
  const own = Math.min(...[job.posted_at, job.first_posted_at].map((t) => (t ? Date.parse(t) : NaN)).filter((t) => !Number.isNaN(t)));
  const earliest = Math.min(own, Number.isNaN(first) ? Infinity : first);
  const sincePosted = Number.isFinite(earliest) ? Math.max(0, Math.floor((now - earliest) / DAY_MS)) : null;
  const seen = own < first - DAY_MS
    ? `posted by the employer on ${day(new Date(own).toISOString())} (${sincePosted} day${sincePosted === 1 ? "" : "s"} ago), ` +
      `first seen by Ocean of Jobs ${day(job.first_seen)}${span}`
    : `first seen ${day(job.first_seen)}${span}`;
  const back = job.reopened_at ? ` Seen again on ${day(job.reopened_at)} after at least two days missing from the board.` : "";
  const re = reposted(job);
  const confirmed = job.closed_at ? null : minute(job.confirmed_open_at);
  // The API says stale when the board has had no good read for over 3 days (#134).
  const stale = !job.closed_at && job.confidence === "stale"
    ? ` The employer's board has not been read since ${day(job.board_checked_at)}, so this listing may have closed.`
    : "";
  const failed = !job.closed_at && !stale && job.board_error ? " The latest read of the employer's board failed." : "";
  const summary = (job.closed_at
    ? `Closed on ${day(job.closed_at)}, ${seen}.`
    : `Open: ${seen}, ` +
      (confirmed ? `still listed on the employer's board as of ${confirmed}.` : `last seen ${day(job.last_seen)}.`)) +
    stale + failed + (re ? ` The employer re-dated it on ${day(job.posted_at)}.` : "") + back;
  return {
    summary,
    status: job.closed_at ? "closed" : "open",
    days_listed: days,
    days_since_posted: sincePosted,
    first_seen: job.first_seen ?? null,
    last_seen: job.last_seen ?? null,
    confirmed_open_at: confirmed ? job.confirmed_open_at : null,
    closed_at: job.closed_at ?? null,
    reappeared_at: job.reopened_at ?? null,
    posted_at: job.posted_at ?? null,
    reposted: re,
    first_posted_at: job.first_posted_at ?? null,
  };
}

function shapeJob(j, now) {
  return {
    id: j.id,
    title: j.title,
    company: j.company_name || j.company_domain,
    company_domain: j.company_domain,
    lifetime: lifetime(j, now),
    url: link(`/job/${encodeURIComponent(j.id)}`),
    apply_url: j.url || null,
    location: j.location ?? null,
    workplace: j.workplace_type ?? null,
    seniority: j.seniority ?? null,
    category: j.category ?? null,
    staffing: j.staffing === true,
  };
}

// Our estimates are monthly; an employer's own figure keeps its own wording.
function salaryText(j) {
  return j.salary_text ? `${j.salary_text}${j.salary_is_estimate ? " a month (estimate)" : ""}` : null;
}

function listedJob(j, now) {
  return { ...shapeJob(j, now), other_locations: [], salary: salaryText(j) };
}

// One posting can come back as several rows: a role open in two cities
// is a row per city (Fullpath), and a board stored under two domains is
// a row per domain until the loader demotes the twin (Wix, whose token
// differed only in case). The employer's own URL is the same posting by
// definition, so rows sharing it fold into the first, keeping the other
// places. So do copies of one template: the same company, title and
// description under different requisition ids (#114, Accenture's 146
// "HR Service Delivery Associate"). Within one page only; total and
// paging stay the API's.
function listedJobs(rows, now) {
  const out = [];
  const seen = new Map();
  for (const j of rows) {
    const keys = [(j.url || "").toLowerCase(),
      j.description_sha ? `${j.company_domain}|${(j.title || "").trim().toLowerCase()}|${j.description_sha}` : ""].filter(Boolean);
    const kept = keys.map((k) => seen.get(k)).find(Boolean);
    if (kept) {
      if (j.location && j.location !== kept.location && !kept.other_locations.includes(j.location)) kept.other_locations.push(j.location);
      continue;
    }
    const shaped = listedJob(j, now);
    for (const k of keys) seen.set(k, shaped);
    out.push(shaped);
  }
  return out;
}

function str(args, name, max = 200) {
  const v = args[name];
  if (v === undefined || v === null) return undefined;
  if (typeof v !== "string") throw new ToolError(`${name} must be a string.`);
  const s = v.trim().replace(/\s+/g, " ");
  if (s.length > max) throw new ToolError(`${name} is longer than ${max} characters.`);
  return s || undefined;
}

function int(args, name, lo, hi, dflt) {
  const v = args[name];
  if (v === undefined || v === null) return dflt;
  if (!Number.isInteger(v) || v < lo || v > hi) {
    throw new ToolError(`${name} must be a whole number from ${lo} to ${hi}` +
      (name === "offset" ? ". For deeper pages use the REST API at " + SITE + "/api/help." : "."));
  }
  return v;
}

function oneOf(args, name, allowed) {
  const s = str(args, name);
  if (s === undefined) return undefined;
  const v = s.toLowerCase();
  if (!allowed.includes(v)) throw new ToolError(`${name} must be one of: ${allowed.join(", ")}.`);
  return v;
}

function flag(args, name) {
  const v = args[name];
  if (v === undefined || v === null) return undefined;
  if (typeof v !== "boolean") throw new ToolError(`${name} must be true or false.`);
  return v ? "1" : undefined;
}

function looksLikeDomain(s) {
  return /^[a-z0-9-]+(\.[a-z0-9-]+)+$/i.test(s);
}

function untracked(domain) {
  return `Ocean of Jobs doesn't track the domain ${domain}, so this says nothing about its openings. ` +
    `The company may be stored under another domain. Search by its name instead, e.g. company "${domain.split(".")[0]}".`;
}

async function findCompanies(name, env, ctx, trace) {
  const { body } = await api("/api/companies/search", { name: name.toLowerCase() }, env, ctx, trace);
  return (body && body.companies) || [];
}

// The API ranks name matches 0 to 3, best first (#142). From 2 down the
// first one only holds the name as a word or as letters, so say which was used.
function partialMatch(wanted, found) {
  const [first, ...rest] = found;
  if (!(first.match >= 2) || !rest.length) return null;
  const named = (c) => `${c.name || c.value} (${c.value})`;
  return `"${wanted}" only partly matched, so this used ${named(first)}. ` +
    `Other matches: ${rest.slice(0, 2).map(named).join(", ")}. Pass a domain to pick one.`;
}

const SCHEMAS = Object.fromEntries(TOOLS.map((t) => [t.name, t.inputSchema]));

function unknownArgs(name, args) {
  const extra = Object.keys(args).filter((k) => !(k in SCHEMAS[name].properties));
  if (extra.length) throw new ToolError(`Unknown argument${extra.length > 1 ? "s" : ""}: ${extra.join(", ")}.`);
}

async function searchJobs(args, env, ctx, trace, now) {
  const seniorities = TOOLS[0].inputSchema.properties.seniority.enum;
  const query = str(args, "query");
  let company = str(args, "company");
  const givenDomain = company && looksLikeDomain(company);
  let note = null;
  if (company && !givenDomain) {
    const found = await findCompanies(company, env, ctx, trace);
    if (!found.length) throw new ToolError(`No company called "${company}" on Ocean of Jobs. Try its domain, e.g. example.com.`);
    note = partialMatch(company, found);
    company = found[0].value;
  }
  const country = str(args, "country", 20);
  if (country && !/^[a-z]{2}$/i.test(country)) throw new ToolError("country must be a two-letter code such as IL.");
  const city = str(args, "city");
  // Measured 2026-10-19: with none of these the box counts every open
  // row and gives up at its 25s guard, and a skills filter (left out of
  // v1 for the same reason) did the same even within one country.
  if (!query && !company && !city && !country) {
    throw new ToolError("Give at least one of query, company, city or country (IL for Israel).");
  }
  const limit = int(args, "limit", 1, MAX_LIMIT, 10);
  const offset = int(args, "offset", 0, MAX_OFFSET, 0);
  const salary_min = int(args, "salary_min", 0, 10000000, undefined);
  const params = {
    search: query && query.toLowerCase(),
    company: company && company.toLowerCase(),
    city,
    country: country && country.toUpperCase(),
    seniority: oneOf(args, "seniority", seniorities),
    workplace: oneOf(args, "workplace", ["remote", "hybrid", "onsite"]),
    max_age_days: int(args, "max_age_days", 0, 3650, undefined),
    salary_min,
    // The board does the same once its slider moves: without it the API keeps every listing with no figure.
    salary_known: salary_min !== undefined && !flag(args, "include_unstated_salary") ? "1" : undefined,
    salary_disclosed: flag(args, "salary_disclosed"),
    exclude_staffing: flag(args, "exclude_staffing"),
    sort: query ? "relevance" : "age",
    limit,
    offset,
  };
  const { body } = await api("/api/jobs", params, env, ctx, trace);
  const rows = body.jobs || [];
  const jobs = listedJobs(rows, now);
  trace.total = body.total;
  trace.returned = jobs.length;
  const next = offset + rows.length;
  let more = null;
  if (body.total > next) {
    more = next <= MAX_OFFSET
      ? `${body.total - next} more; call again with offset ${next}.`
      : `${body.total - next} more than this tool pages through; narrow the search or use the REST API at ${SITE}/api/help.`;
  }
  if (!body.total && givenDomain) {
    // Only on the empty path: one profile read tells an untracked domain from a company with nothing open.
    const known = await api(`/api/companies/${encodeURIComponent(params.company)}`, {}, env, ctx, trace).catch(() => null);
    if (known && known.status === 404) note = untracked(params.company);
  }
  return { total: body.total, offset, jobs, duplicates_folded: rows.length - jobs.length, more, note };
}

async function getJob(args, env, ctx, trace, now) {
  const id = str(args, "id", 64);
  if (!id || !/^[A-Za-z0-9_-]+$/.test(id)) throw new ToolError("id must be a job id such as 67ff4ef965d91ef7.");
  const { status, body } = await api(`/api/jobs/${id}`, {}, env, ctx, trace);
  if (status === 404) throw new ToolError(`No job with id ${id}. It may have been removed; search again.`);
  const text = body.description || null;
  const truncated = !!text && text.length > MAX_DESCRIPTION;
  return {
    ...shapeJob(body, now),
    department: body.department ?? null,
    confidence: body.confidence ?? null,
    description: truncated ? text.slice(0, MAX_DESCRIPTION) + "\n\n[Cut here. The full text is at url.]" : text,
    description_truncated: truncated,
    automation_opt_out: body.automation_opt_out === true,
  };
}

// Companies bought by another we track, whose own board has gone quiet
// (#134). Kept by hand: add one when a company's listings move to its buyer.
const ACQUIRED = { "cyberark.com": "paloaltonetworks.com" };

// Only when the company has nothing open: its buyer's open listings that mention it.
async function acquiredBy(company, env, ctx, trace) {
  const buyer = ACQUIRED[company.domain];
  if (!buyer || company.open_jobs) return { acquired_by: null, note: null };
  const term = company.name || company.domain.split(".")[0];
  const [owner, mentions] = await Promise.all([
    api(`/api/companies/${encodeURIComponent(buyer)}`, {}, env, ctx, trace),
    api("/api/jobs", { company: buyer, search: term.toLowerCase(), limit: 1, offset: 0, sort: "relevance" }, env, ctx, trace),
  ]);
  const name = (owner.status === 200 && owner.body && owner.body.name) || buyer;
  const n = (mentions.body && mentions.body.total) || 0;
  const url = `${SITE}/board?company=${encodeURIComponent(buyer)}&search=${encodeURIComponent(term.toLowerCase())}&ref=mcp`;
  return {
    acquired_by: { domain: buyer, name, open_jobs_mentioning: n, url },
    note: `${term} is now part of ${name}. ${n} open ${name} ${n === 1 ? "listing mentions" : "listings mention"} ${term}.`,
  };
}

async function getCompany(args, env, ctx, trace, now) {
  const wanted = str(args, "company");
  if (!wanted) throw new ToolError("company is required: a name such as Wix or a domain such as wix.com.");
  let domain = wanted.toLowerCase();
  let others = [];
  let partial = null;
  if (!looksLikeDomain(domain)) {
    const found = await findCompanies(wanted, env, ctx, trace);
    if (!found.length) throw new ToolError(`No company called "${wanted}" on Ocean of Jobs.`);
    partial = partialMatch(wanted, found);
    domain = found[0].value;
    others = found.slice(1, 6).map((c) => ({ domain: c.value, name: c.name ?? null, open_jobs: c.n ?? 0 }));
  }
  const { status, body } = await api(`/api/companies/${encodeURIComponent(domain)}`, {}, env, ctx, trace);
  if (status === 404) throw new ToolError(untracked(domain));
  const [recent, moved] = await Promise.all([
    api("/api/jobs", { company: domain, limit: 5, offset: 0, sort: "age" }, env, ctx, trace),
    acquiredBy(body, env, ctx, trace),
  ]);
  return {
    domain: body.domain,
    name: body.name ?? null,
    url: link(`/company/${encodeURIComponent(body.domain)}`),
    ats: body.ats ?? null,
    open_jobs: body.open_jobs ?? 0,
    new_jobs_7d: body.new_jobs_7d ?? 0,
    tracked_since: body.tracked_since ?? null,
    newest_jobs: listedJobs(recent.body.jobs || [], now),
    other_matches: others,
    ...moved,
    note: [partial, moved.note].filter(Boolean).join(" ") || null,
  };
}

async function saveJob(args, env, ctx, trace, now, token) {
  const id = jobId(args);
  await me("PUT", `/api/me/saved/${id}`, token, env);
  return { id, saved: true, url: link(`/job/${encodeURIComponent(id)}`) };
}

async function removeSavedJob(args, env, ctx, trace, now, token) {
  const id = jobId(args);
  await me("DELETE", `/api/me/saved/${id}`, token, env);
  return { id, saved: false };
}

// A company as get_company finds it: a domain as given, a name by the closest match.
async function companyDomain(args, env, ctx, trace) {
  const wanted = str(args, "company");
  if (!wanted) throw new ToolError("company is required: a name such as Wix or a domain such as wix.com.");
  if (looksLikeDomain(wanted)) return { domain: wanted.toLowerCase(), name: null };
  const found = await findCompanies(wanted, env, ctx, trace);
  if (!found.length) throw new ToolError(`No company called "${wanted}" on Ocean of Jobs.`);
  return { domain: found[0].value, name: found[0].name ?? null };
}

async function hideJob(args, env, ctx, trace, now, token) {
  const id = jobId(args);
  await me("PUT", `/api/me/hidden/job/${id}`, token, env);
  return { id, hidden: true };
}

async function hideCompany(args, env, ctx, trace, now, token) {
  const c = await companyDomain(args, env, ctx, trace);
  await me("PUT", `/api/me/hidden/company/${encodeURIComponent(c.domain)}`, token, env);
  return { ...c, hidden: true };
}

async function unhide(args, env, ctx, trace, now, token) {
  if ((args.id === undefined) === (args.company === undefined)) throw new ToolError("Give either id for a job or company for a company.");
  if (args.id !== undefined) {
    const id = jobId(args);
    await me("DELETE", `/api/me/hidden/job/${id}`, token, env);
    return { id, hidden: false };
  }
  const c = await companyDomain(args, env, ctx, trace);
  await me("DELETE", `/api/me/hidden/company/${encodeURIComponent(c.domain)}`, token, env);
  return { ...c, hidden: false };
}

// The jobs behind a list of {job_id, <stamp>} rows from the user's account.
// The listings themselves are public, so these go through the shared
// cache like any get_job.
async function withListings(items, limit, stamps, env, ctx, trace, now) {
  const rows = await Promise.all(items.slice(0, limit).map(async (s) => {
    const { status, body } = await api(`/api/jobs/${encodeURIComponent(s.job_id)}`, {}, env, ctx, trace);
    return { s, job: status === 404 ? null : body };
  }));
  return {
    total: items.length,
    jobs: rows.filter((r) => r.job).map((r) => ({ ...listedJob(r.job, now), ...Object.fromEntries(stamps.map((k) => [k, r.s[k] ?? null])) })),
    gone: rows.filter((r) => !r.job).map((r) => r.s.job_id),
  };
}

async function listSavedJobs(args, env, ctx, trace, now, token) {
  const limit = int(args, "limit", 1, MAX_LIMIT, 10);
  const saved = ((await me("GET", "/api/me/saved", token, env)) || {}).saved || [];
  return withListings(saved, limit, ["saved_at"], env, ctx, trace, now);
}

// Queueing sends a real application, so the user says yes to each job
// first. A tool description can't make an assistant ask, and "Always
// allow" in Claude skips the client's own prompt, so the Worker holds the
// job until a call comes back with a confirmation it signed. Clients on
// 2026-07-28 that support elicitation get a form the user answers
// (requestState carries the signature). Every other client gets a
// confirm_token the assistant sends back after the user's yes. Both are
// HMAC-signed with ORIGIN_KEY over the caller's token, the job id and an
// expiry, so they work for no other user or job. The box keeps the nonce
// and refuses a second use (apply.use_confirmation).
const CONFIRM_MS = { token: 120000, form: 600000, answers: 600000 };
const CONFIRM_FIELD = "apply";

// shortcut: the old key's tokens stop working on an ORIGIN_KEY rotation; they last minutes, so that's fine.
async function confirmKey(env, usage) {
  if (!env.ORIGIN_KEY) throw new ToolError("Ocean of Jobs can't confirm applications right now. Try again shortly.");
  return crypto.subtle.importKey("raw", new TextEncoder().encode(env.ORIGIN_KEY), { name: "HMAC", hash: "SHA-256" }, false, [usage]);
}

function b64url(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// What a confirmation signs: its kind, the caller, the job, expiry, nonce.
async function confirmText(kind, token, id, exp, nonce) {
  const who = b64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(token)));
  return new TextEncoder().encode(["mcp-confirm", kind, who, id, exp, nonce].join("|"));
}

async function mintConfirm(kind, token, id, env, now) {
  const exp = Math.floor((now + CONFIRM_MS[kind]) / 1000);
  const nonce = crypto.randomUUID().replace(/-/g, "");
  const sig = await crypto.subtle.sign("HMAC", await confirmKey(env, "sign"), await confirmText(kind, token, id, exp, nonce));
  return { value: `${exp}.${nonce}.${b64url(sig)}`, expires_at: new Date(exp * 1000).toISOString() };
}

// The nonce of a valid confirmation, or the reason it isn't one.
async function checkConfirm(kind, value, token, id, env, now) {
  const m = typeof value === "string" && value.match(/^(\d{1,12})\.([0-9a-f]{32})\.([A-Za-z0-9_-]{43})$/);
  if (!m) return { error: "That confirm_token isn't valid." };
  const sig = Uint8Array.from(atob(m[3].replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  const ok = await crypto.subtle.verify("HMAC", await confirmKey(env, "verify"), sig, await confirmText(kind, token, id, m[1], m[2]));
  if (!ok) return { error: "That confirm_token is for a different job or account." };
  if (Number(m[1]) * 1000 < now) return { error: "That confirm_token has expired." };
  return { nonce: m[2] };
}

// A tool's answer that asks the client for input (2026-07-28 elicitation).
class InputRequired {
  constructor(result) { this.result = result; }
}

function canElicit(params) {
  const meta = (params && params._meta) || {};
  const e = MODERN.includes(meta[META_VERSION]) && (meta[META_CAPS] || {}).elicitation;
  // An empty elicitation object means form mode.
  return !!e && typeof e === "object" && (!Object.keys(e).length || !!e.form);
}

async function queueForAutoApply(args, env, ctx, trace, now, token, params) {
  const id = jobId(args);
  const url = link(`/job/${encodeURIComponent(id)}`);
  const queue = async (nonce) => {
    await me("PUT", `/api/me/apply/queue/${id}`, token, env, { confirm: nonce });
    return { id, queued: true, url };
  };
  if (args.confirm_token !== undefined) {
    const c = await checkConfirm("token", args.confirm_token, token, id, env, now);
    if (c.error) throw new ToolError(`${c.error} Nothing was queued. Call queue_for_auto_apply with only the id, show the user the job and ask them again.`);
    return queue(c.nonce);
  }
  const elicit = canElicit(params);
  if (elicit && params.requestState !== undefined) {
    const c = await checkConfirm("form", params.requestState, token, id, env, now);
    const answer = ((params.inputResponses || {}).confirm) || null;
    if (!c.error && answer && answer.action === "accept" && (answer.content || {})[CONFIRM_FIELD] === true) return queue(c.nonce);
    if (!c.error && answer) {
      trace.outcome = "declined";
      return { id, queued: false, url, next_step: "The user didn't confirm, so nothing was queued." };
    }
    // No answer, or state that doesn't verify: ask again.
  }
  const { status, body } = await api(`/api/jobs/${id}`, {}, env, ctx, trace);
  if (status === 404) throw new ToolError(`No job with id ${id}. It may have been removed; search again.`);
  const job = shapeJob(body, now);
  trace.outcome = "confirm";
  if (elicit) {
    const state = await mintConfirm("form", token, id, env, now);
    return new InputRequired({
      resultType: "input_required",
      inputRequests: {
        confirm: {
          method: "elicitation/create",
          params: {
            mode: "form",
            message: `Apply to ${job.title} at ${job.company}${job.location ? `, ${job.location}` : ""}? ` +
              "The Ocean of Jobs extension sends the application with your profile and resume.",
            requestedSchema: {
              type: "object",
              properties: { [CONFIRM_FIELD]: { type: "boolean", title: "Send this application", default: false } },
              required: [CONFIRM_FIELD],
            },
          },
        },
      },
      requestState: state.value,
    });
  }
  const confirm = await mintConfirm("token", token, id, env, now);
  return {
    id, queued: false, url, title: job.title, company: job.company, location: job.location, apply_url: job.apply_url,
    confirm_token: confirm.value, expires_at: confirm.expires_at,
    next_step: "Nothing is queued yet. Show the user this job's title, company and location and ask if they want to apply. " +
      "Only if they say yes, call queue_for_auto_apply again with this id and confirm_token before expires_at. " +
      "Don't send the token without their yes.",
  };
}

async function removeFromAutoApplyQueue(args, env, ctx, trace, now, token) {
  const id = jobId(args);
  await me("DELETE", `/api/me/apply/queue/${id}`, token, env);
  return { id, queued: false };
}

async function listAutoApplyQueue(args, env, ctx, trace, now, token) {
  const limit = int(args, "limit", 1, MAX_LIMIT, 10);
  const queue = ((await me("GET", "/api/me/apply/queue", token, env)) || {}).queue || [];
  const out = await withListings(queue, limit, ["added_at", "source", "sources"], env, ctx, trace, now);
  for (const j of out.jobs) j.sources = j.sources || [];
  return out;
}

async function listAutoApplyHistory(args, env, ctx, trace, now, token) {
  const limit = int(args, "limit", 1, MAX_LIMIT, 10);
  const rows = ((await me("GET", `/api/me/apply/history?limit=${limit}`, token, env)) || {}).applied || [];
  return {
    applications: rows.map((r) => ({
      id: r.job_id, title: r.title || "", company: r.company || "", status: r.status, reason: r.reason || "", at: r.at ?? null,
      url: !r.link ? null : r.link.startsWith("/") ? link(r.link) : r.link,
      source: r.source ?? null, sources: r.sources || [], outcome: r.outcome ?? null, outcome_at: r.outcome_at ?? null,
    })),
  };
}

async function setApplicationOutcome(args, env, ctx, trace, now, token) {
  const id = jobId(args);
  const outcome = str(args, "outcome", 20);
  if (![...OUTCOMES, "none"].includes(outcome)) throw new ToolError(`outcome must be one of ${OUTCOMES.join(", ")} or none.`);
  const out = (await me("PATCH", `/api/me/apply/history/${id}`, token, env, { outcome })) || {};
  return { id, outcome: out.outcome ?? null, outcome_at: out.outcome_at ?? null };
}

function alertId(args) {
  const id = str(args, "id", 64);
  if (!id || !/^[0-9a-f-]{36}$/.test(id)) throw new ToolError("id must be an alert id from list_alerts.");
  return id;
}

function alertFilter(args) {
  const f = args.filter;
  if (!f || typeof f !== "object" || Array.isArray(f)) throw new ToolError("filter must be an object, e.g. {\"search\": \"devops\"}.");
  const out = {};
  for (const k of Object.keys(f)) {
    if (!(k in ALERT_FILTER.properties)) throw new ToolError(`Unknown filter field: ${k}.`);
    const v = str(f, k, 500);
    if (v) out[k] = v;
  }
  if (!Object.keys(out).length) throw new ToolError("filter needs at least one field.");
  // What the board saves with a salary: without it the alert also mails every listing with no figure.
  if (out.salary_min) out.salary_known = "1";
  return out;
}

const shapeAlert = (a) => ({ id: a.alert_id, active: a.active !== false, filter: a.filter || {}, created_at: a.created_at ?? null });

async function listAlerts(args, env, ctx, trace, now, token) {
  const alerts = ((await me("GET", "/api/me/alerts", token, env)) || {}).alerts || [];
  return { alerts: alerts.map(shapeAlert) };
}

async function createAlert(args, env, ctx, trace, now, token) {
  return shapeAlert(await me("POST", "/api/me/alerts", token, env, { filter: alertFilter(args) }));
}

async function updateAlert(args, env, ctx, trace, now, token) {
  const id = alertId(args);
  const body = {};
  if (args.active !== undefined) {
    if (typeof args.active !== "boolean") throw new ToolError("active must be true or false.");
    body.active = args.active;
  }
  if (args.filter !== undefined) body.filter = alertFilter(args);
  if (!Object.keys(body).length) throw new ToolError("Give active, filter or both.");
  return shapeAlert(await me("PATCH", `/api/me/alerts/${id}`, token, env, body));
}

async function deleteAlert(args, env, ctx, trace, now, token) {
  const id = alertId(args);
  await me("DELETE", `/api/me/alerts/${id}`, token, env);
  return { id, deleted: true };
}

const shapePreferences = (p) => Object.fromEntries(Object.keys(PREFERENCE_PROPS).map((k) => [k, p[k] ?? null]));

async function getPreferences(args, env, ctx, trace, now, token) {
  return shapePreferences(((await me("GET", "/api/me/profile", token, env)) || {}).profile || {});
}

// The box replaces the whole profile on a save, so the fields not given
// are read first and sent back as they were.
async function updatePreferences(args, env, ctx, trace, now, token) {
  if (!Object.keys(args).length) throw new ToolError("Give at least one preference to change.");
  const current = ((await me("GET", "/api/me/profile", token, env)) || {}).profile || {};
  const saved = ((await me("PUT", "/api/me/profile", token, env, { ...current, ...args })) || {}).profile || {};
  return shapePreferences(saved);
}

async function getBestMatches(args, env, ctx, trace, now, token) {
  const limit = args.limit === undefined ? 10 : Number(args.limit);
  if (!Number.isInteger(limit) || limit < 1 || limit > 25) throw new ToolError("limit must be a whole number from 1 to 25.");
  if (args.new_only !== undefined && typeof args.new_only !== "boolean") throw new ToolError("new_only must be true or false.");
  const d = (await me("GET", "/api/me/dashboard", token, env)) || {};
  return {
    updated_at: d.computed_at || null,
    matches_seen_at: d.matches_seen_at || null,
    matches: (d.matches || []).filter((j) => !args.new_only || j.new).slice(0, limit).map((j) => ({
      id: j.id, title: j.title, company: j.company_name || j.company_domain || "", company_domain: j.company_domain || null, location: j.location || "",
      job_skills: (j.skills || "").split(",").filter(Boolean), skills_shared: j.match_score ?? null,
      salary: salaryText(j), new: !!j.new, url: link(`/job/${encodeURIComponent(j.id)}`),
    })),
  };
}

async function getPlanUsage(args, env, ctx, trace, now, token) {
  return (await me("GET", "/api/me/apply/summary", token, env)) || {};
}

async function listNeedsAttention(args, env, ctx, trace, now, token) {
  const needs = ((await me("GET", "/api/me/apply/needs", token, env)) || {}).needs || [];
  return { needs: needs.map((n) => ({ job_id: n.job_id, title: n.title, company: n.company, link: n.link, questions: n.questions || [],
    drafts: n.drafts || {}, unanswered: n.unanswered || n.questions || [] })) };
}

// Approved drafts go on a real application, so this takes the user's yes
// like queue_for_auto_apply. The token signs the job and the exact drafts
// shown, and the requeue spends its nonce once on the box.
async function approveAnswers(args, env, ctx, trace, now, token) {
  const id = jobId({ id: args.job_id });
  const needs = ((await me("GET", "/api/me/apply/needs", token, env)) || {}).needs || [];
  const need = needs.find((n) => n.job_id === id && (n.questions || []).length);
  if (!need) throw new ToolError(`Job ${id} isn't waiting on answers. Call list_needs_attention to see the jobs that are.`);
  const drafts = need.drafts || {};
  const missing = (need.unanswered || need.questions).filter((q) => !(q in drafts));
  const signed = `${id}.${b64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(drafts))))}`;
  const out = { job_id: id, title: need.title || "", company: need.company || "", drafts, missing, approved: [], queued: false };
  if (args.confirm_token === undefined) {
    if (!Object.keys(drafts).length && missing.length) {
      return { ...out, next_step: "No AI drafts wait for this job. Ask the user for their own answers to the questions in missing and save them with answer_question." };
    }
    trace.outcome = "confirm";
    const confirm = await mintConfirm("answers", token, signed, env, now);
    return {
      ...out, confirm_token: confirm.value, expires_at: confirm.expires_at,
      next_step: "Nothing is approved yet. Show the user each question and its draft word for word and ask if they approve them as written. " +
        "Only if they say yes, call approve_answers again with this job_id and confirm_token before expires_at. " +
        "If they want changes, save their own words with answer_question instead." +
        (missing.length ? " The questions in missing have no draft: ask the user for their own answers and save them with answer_question." : ""),
    };
  }
  const c = await checkConfirm("answers", args.confirm_token, token, signed, env, now);
  if (c.error) {
    throw new ToolError(`${c.error} Nothing was approved. The drafts may have changed. Call approve_answers with only the job_id, ` +
      "show the user the drafts and ask them again.");
  }
  for (const [question, answer] of Object.entries(drafts)) {
    await me("POST", "/api/me/apply/answers/approve", token, env, { question, answer, job_id: id, decision: "approved" });
    out.approved.push(question);
  }
  if (missing.length) {
    return { ...out, next_step: "The drafts are approved. The job goes back in the queue once the user answers the questions in missing with answer_question and you call approve_answers again." };
  }
  try {
    await me("PUT", `/api/me/apply/queue/${id}`, token, env, { requeue: true, confirm: c.nonce });
  } catch (e) {
    if (!(e instanceof ToolError)) throw e;
    return { ...out, next_step: `The drafts are approved, but the job wasn't queued again. ${e.message}` };
  }
  return { ...out, queued: true };
}

async function answerQuestion(args, env, ctx, trace, now, token) {
  const question = str(args, "question", 500), answer = str(args, "answer", 4000);
  if (!question || !answer) throw new ToolError("question and answer are both needed.");
  const job_id = args.job_id === undefined ? undefined : jobId({ id: args.job_id });
  await me("POST", "/api/me/apply/answers", token, env, { question, answer, ...(job_id ? { job_id } : {}) });
  return { saved: true };
}

async function getAutoApplySettings(args, env, ctx, trace, now, token) {
  return ((await me("GET", "/api/me/apply/profile", token, env)) || {}).profile || {};
}

// The box keeps what isn't sent, and keeps Full automatic, Auto-apply mode
// and the sources as they were whatever a token sends (api/handler.py).
async function updateAutoApplySettings(args, env, ctx, trace, now, token) {
  if (!Object.keys(args).length) throw new ToolError("Give at least one section to change.");
  return ((await me("PUT", "/api/me/apply/profile", token, env, { profile: args })) || {}).profile || {};
}

async function getAiAgent(args, env, ctx, trace, now, token) {
  return ((await me("GET", "/api/me/apply/agent", token, env)) || {}).agent || {};
}

// The box replaces the agent whole and checks its version, so the current
// one is read first and the fields not given go back as they were.
async function updateAiAgent(args, env, ctx, trace, now, token) {
  if (!Object.keys(args).length) throw new ToolError("Give at least one field to change.");
  for (const k of ["facts", "never_claim"]) {
    if (args[k] !== undefined && (!Array.isArray(args[k]) || args[k].some((x) => typeof x !== "string"))) throw new ToolError(`${k} must be a list of strings.`);
  }
  const cur = ((await me("GET", "/api/me/apply/agent", token, env)) || {}).agent || {};
  const body = {
    version: cur.version,
    style: { ...(cur.style || {}), ...(args.style || {}) },
    topics: { ...(cur.topics || {}), ...(args.topics || {}) },
    facts: (args.facts ?? (cur.facts || []).map((f) => f.text)).map((text) => ({ text })),
    never_claim: args.never_claim ?? cur.never_claim ?? [],
  };
  return ((await me("PUT", "/api/me/apply/agent", token, env, body)) || {}).agent || {};
}

const HANDLERS = {
  search_jobs: searchJobs, get_job: getJob, get_company: getCompany,
  save_job: saveJob, list_saved_jobs: listSavedJobs, remove_saved_job: removeSavedJob,
  hide_job: hideJob, hide_company: hideCompany, unhide,
  queue_for_auto_apply: queueForAutoApply, list_auto_apply_queue: listAutoApplyQueue,
  remove_from_auto_apply_queue: removeFromAutoApplyQueue, list_auto_apply_history: listAutoApplyHistory,
  set_application_outcome: setApplicationOutcome,
  list_alerts: listAlerts, create_alert: createAlert, update_alert: updateAlert, delete_alert: deleteAlert,
  get_preferences: getPreferences, update_preferences: updatePreferences,
  get_best_matches: getBestMatches, get_plan_usage: getPlanUsage, list_needs_attention: listNeedsAttention, answer_question: answerQuestion,
  approve_answers: approveAnswers,
  get_auto_apply_settings: getAutoApplySettings, update_auto_apply_settings: updateAutoApplySettings,
  get_ai_agent: getAiAgent, update_ai_agent: updateAiAgent,
};

// Each tool says whether it needs sign-in (ChatGPT reads this to know a
// tool works before the user connects).
const LISTED_TOOLS = TOOLS.map((t) => ({ ...t, _meta: { securitySchemes: PUBLIC_TOOLS.includes(t.name)
  ? [{ type: "noauth" }] : [{ type: "oauth2", scopes: ["account"] }] } }));

// The personal access token, if the client sent one. Anything else in
// Authorization is ignored rather than refused: the public tools need none.
function bearerToken(request) {
  const m = (request.headers.get("authorization") || "").match(/^Bearer\s+(ooj_[A-Za-z0-9_.-]{20,300})$/);
  return m ? m[1] : null;
}

async function callTool(params, env, ctx, trace, token = null) {
  const name = params && params.name;
  const handler = HANDLERS[name];
  trace.tool = typeof name === "string" ? name.slice(0, 40) : "";
  if (!handler) return { error: { code: -32602, message: `Unknown tool: ${name}` } };
  const args = params.arguments ?? {};
  try {
    if (typeof args !== "object" || Array.isArray(args)) throw new ToolError("arguments must be an object.");
    unknownArgs(name, args);
    const out = await handler(args, env, ctx, trace, Date.now(), token, params);
    if (out instanceof InputRequired) return { result: out.result };
    return { result: { content: [{ type: "text", text: JSON.stringify(out) }], structuredContent: out, isError: false } };
  } catch (e) {
    if (e instanceof AuthNeeded) return { auth: e.message };
    if (!(e instanceof ToolError)) throw e;
    trace.outcome = trace.limited ? "limited" : "tool_error";
    return { result: { content: [{ type: "text", text: e.message }], isError: true } };
  }
}

async function handle(request, env, ctx, trace) {
  const url = new URL(request.url);
  if (WELL_KNOWN[url.pathname]) {
    if (request.method === "OPTIONS") return json(204, null);
    return json(200, WELL_KNOWN[url.pathname], { "cache-control": "public, max-age=3600" });
  }
  if (url.pathname !== "/mcp") return json(404, { error: "not found; the MCP endpoint is /mcp" });
  if (request.method === "OPTIONS") return json(204, null);
  if (request.method !== "POST") {
    return json(405, { error: "POST JSON-RPC messages to this endpoint. This server opens no SSE stream." }, { allow: "POST, OPTIONS" });
  }
  const raw = await request.text();
  if (raw.length > MAX_BODY) return rpcError(null, -32600, "Request too large", 413);
  let msg;
  try {
    msg = JSON.parse(raw);
  } catch {
    return rpcError(null, -32700, "Parse error", 400);
  }
  if (Array.isArray(msg)) return rpcError(null, -32600, "Batches are not supported; send one message per request", 400);
  if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return rpcError(null, -32600, "Invalid request", 400);
  trace.method = typeof msg.method === "string" ? msg.method.slice(0, 40) : "";
  const { id, method, params } = msg;
  const headerVersion = request.headers.get("mcp-protocol-version");
  const modern = method === "server/discover" || MODERN.includes(headerVersion) ||
    !!(params && typeof params === "object" && params._meta && typeof params._meta === "object" && META_VERSION in params._meta);
  if (!modern && headerVersion && !VERSIONS.includes(headerVersion)) return unsupportedVersion(id, headerVersion, trace);
  // A notification or a client's reply to us: nothing to answer.
  if (id === undefined || method === undefined) return json(202, null);
  if (modern) {
    const bad = modernError(request, id, method, params, trace);
    if (bad) return bad;
  }
  if (method === "initialize" && !modern) {
    const asked = params && params.protocolVersion;
    trace.client = String((params && params.clientInfo && params.clientInfo.name) || "").slice(0, 60);
    return reply(id, {
      protocolVersion: LEGACY.includes(asked) ? asked : LEGACY[0],
      capabilities: { tools: { listChanged: false } },
      serverInfo: SERVER,
      instructions: INSTRUCTIONS,
    });
  }
  if (method === "ping" && !modern) return reply(id, {});
  if (method === "server/discover") {
    return reply(id, { supportedVersions: VERSIONS, capabilities: { tools: {} }, instructions: INSTRUCTIONS, ttlMs: LIST_TTL_MS, cacheScope: "public" });
  }
  // The same list for everyone, signed in or not, so any cache may share it.
  if (method === "tools/list") return reply(id, { tools: LISTED_TOOLS, ttlMs: LIST_TTL_MS, cacheScope: "public" });
  if (method === "tools/call") {
    const token = bearerToken(request);
    const name = params && params.name;
    if (!token && HANDLERS[name] && !PUBLIC_TOOLS.includes(name)) {
      trace.tool = name;
      return signIn(request, id, trace, NEEDS_TOKEN);
    }
    const out = await callTool(params, env, ctx, trace, token);
    if (out.auth) return signIn(request, id, trace, out.auth);
    if (out.error) return rpcError(id, out.error.code, out.error.message, 200, trace);
    return reply(id, out.result);
  }
  // 2026-07-28 wants a 404 for a method the server doesn't have, ping and
  // initialize included; the older revisions get the error with a 200.
  return rpcError(id, -32601, `Method not found: ${method}`, modern ? 404 : 200, trace);
}

export default {
  async fetch(request, env, ctx) {
    const started = Date.now();
    const trace = { method: "", tool: "", client: "", outcome: "ok", hits: 0, misses: 0, limited: false, total: -1, returned: -1 };
    let response;
    try {
      response = await handle(request, env, ctx, trace);
    } catch (e) {
      console.error("mcp failed", e && e.stack ? e.stack : e);
      trace.outcome = "server_error";
      response = rpcError(null, -32603, "Internal error", 500);
    }
    response.headers.set("x-otj-cache", `hit=${trace.hits} miss=${trace.misses}`);
    // One row per request for the adoption report. Nothing about the
    // person asking is kept: no address, no arguments. total and returned
    // are a search's matches and the jobs it sent back, -1 for anything
    // else, so zero-result and too-broad searches can be counted.
    if (env.MCP_EVENTS && trace.method) {
      env.MCP_EVENTS.writeDataPoint({
        indexes: [trace.tool || trace.method],
        blobs: [trace.method, trace.tool, trace.outcome, trace.client],
        doubles: [Date.now() - started, trace.hits, trace.misses, response.status, trace.total, trace.returned],
      });
    }
    return response;
  },
};
