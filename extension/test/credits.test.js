// Credit reports in the service worker: what the outbox keeps, storage
// writes that race, the job a tab shows, the server's AI falling back to
// the own key, and API timeouts. fetch is answered by the test.
const test = require('node:test');
const assert = require('node:assert/strict');
const { worker, reply } = require('./worker.js');

test('a settle answered by a one-off 401 or a Cloudflare 403 page stays in the outbox', async () => {
  for (const status of [401, 403]) {
    const { ctx, store } = worker(async () => reply(status, null));
    store.token = 'ooj_x';
    await ctx.settle('att-000001', 'submitted');
    assert.equal(store.outbox.length, 1, `HTTP ${status}`);
  }
});

test("a settle the server refuses with its own code leaves the outbox", async () => {
  const { ctx, store } = worker(async () => reply(409, { code: 'conflict', error: 'no', retryable: false }));
  store.token = 'ooj_x';
  await ctx.settle('att-000001', 'submitted');
  assert.equal(store.outbox.length, 0);
});

test('a reservation the server refuses is still a refusal', async () => {
  const { ctx, store } = worker(async () => reply(409, { code: 'job_taken', error: 'taken' }));
  store.token = 'ooj_x';
  const r = await ctx.reserve({ id: '0123456789abcdef', url: 'https://acme.example/job/1' });
  assert.equal(r.taken, true);
  assert.equal(Object.keys(store.inflight).length, 0);
});

test('two settles at once both reach the outbox and both leave inflight', async () => {
  const { ctx, store } = worker(async () => reply(503));
  store.token = 'ooj_x';
  await Promise.all([ctx.track('att-a', 'started'), ctx.track('att-b', 'started')]);
  assert.deepEqual(Object.keys(store.inflight).sort(), ['att-a', 'att-b']);
  await Promise.all([ctx.settle('att-a', 'submitted'), ctx.settle('att-b', 'failed', 'form errors')]);
  assert.deepEqual([...store.outbox].map((i) => i.path).sort(), ['/me/apply/attempts/att-a/settle', '/me/apply/attempts/att-b/settle']);
  assert.deepEqual(Object.keys(store.inflight), []);
});

test("an attempt's later report waits in the outbox while an earlier one can't be sent", async () => {
  const calls = [];
  const { ctx, store } = worker(async (url) => {
    calls.push(url);
    return url.endsWith('/me/apply/filled') ? reply(503) : reply(404, { code: 'not_found', error: 'no' });
  });
  store.token = 'ooj_x';
  store.outbox = [
    { path: '/me/apply/filled', body: { attempt_id: 'att1', job_id: 'j' } },
    { path: '/me/apply/attempts/att1/sent', body: { how: 'page' } },
    { path: '/me/apply/attempts/att2/settle', body: { outcome: 'failed' } },
  ];
  await ctx.flushOutbox();
  assert.deepEqual(store.outbox.map((i) => i.path), ['/me/apply/filled', '/me/apply/attempts/att1/sent'], 'sent waits for filled');
  assert.ok(!calls.some((u) => u.endsWith('/att1/sent')), 'sent was not sent before filled');
});

test("the next run reports a stopped run's attempts and closes its tab; the card's are left alone", async () => {
  const { ctx, store } = worker(async () => reply(200, {}));
  store.token = 'ooj_x';
  const closed = [];
  ctx.chrome.tabs = { remove: async (id) => { closed.push(id); } };
  await ctx.track('att-run', 'started', { run: true });
  await ctx.track('att-card', 'started');
  await ctx.chrome.storage.session.set({ 'runtab:att-run': 42 });
  store.outbox = [];
  await ctx.recoverInflight(true);
  assert.deepEqual(Object.keys(store.inflight), ['att-card']);
  assert.deepEqual(closed, [42]);
});

test("Apply to next's job id follows the job's pages, not every page on its host", async () => {
  const { ctx } = worker(async () => reply(200, {}));
  ctx.pageCompany = async () => '';
  ctx.pageJobId = async () => 'cccccccccccccccc'; // the page-address hash
  const job = 'https://acme.wd1.myworkdayjobs.com/careers/job/Remote/Engineer_R1';
  await ctx.chrome.storage.session.set({ 'tabjob:7': { id: 'aaaaaaaaaaaaaaaa', url: job } });
  const form = await ctx.jobForTab(7, job + '/apply/autofillWithResume');
  assert.equal(form.id, 'aaaaaaaaaaaaaaaa');
  assert.equal(form.board, true);
  const other = await ctx.jobForTab(7, 'https://acme.wd1.myworkdayjobs.com/careers/job/Remote/Designer_R2/apply');
  assert.notEqual(other.id, 'aaaaaaaaaaaaaaaa');
  assert.equal(other.board, false);
  await ctx.chrome.storage.session.set({ 'tabjob:8': { id: 'bbbbbbbbbbbbbbbb', url: 'https://boards.greenhouse.io/embed/job_app?for=acme&token=1' } });
  assert.notEqual((await ctx.jobForTab(8, 'https://boards.greenhouse.io/embed/job_app?for=acme&token=2')).id, 'bbbbbbbbbbbbbbbb');
});

// A worker whose /me/apply/draft answers status, with the own key stubbed.
function drafting(status) {
  const { ctx, store } = worker(async (url) => reply(url.endsWith('/me/apply/draft') ? status : 200, {}));
  store.token = 'ooj_x';
  const own = [];
  ctx.draftAnswer = async (field) => { own.push(field.label); return 'My own answer'; };
  const c = { profile: {}, preferences: {}, settings: { fill: 'half' }, ai: { key: 'k' }, serverAi: true };
  return { ctx, own, c };
}

test('a server AI error other than used-up leaves the question unanswered, own key unused', async () => {
  for (const status of [503, 500, 403]) {
    const { ctx, own, c } = drafting(status);
    assert.equal(await ctx.answerUnknown({ label: 'Why us?', type: 'text' }, { id: 'j1' }, c), undefined);
    assert.equal(await ctx.suggestAnswer({ label: 'Why us?', type: 'text' }, { id: 'j1' }, c), undefined);
    assert.equal(c.serverAi, true);
    assert.deepEqual(own, []);
  }
});

test("the plan's AI answers used up (402) moves to the own key", async () => {
  const { ctx, own, c } = drafting(402);
  assert.equal(await ctx.answerUnknown({ label: 'Why us?', type: 'text' }, { id: 'j1' }, c), 'My own answer');
  assert.equal(c.serverAi, false);
  assert.deepEqual(own, ['Why us?']);
});

test('"Use my key first": the server is asked without its model, then the own key answers', async () => {
  const bodies = [];
  const { ctx, store } = worker(async (url, init) => {
    if (!url.endsWith('/me/apply/draft')) return reply(200, {});
    const body = JSON.parse(init.body);
    bodies.push(body);
    // A saved answer still comes from the server; anything else is left to the key.
    return reply(200, body.question === 'Notice period?' ? { answer: '30 days', source: 'saved' } : { answer: null, source: 'own_key' });
  });
  store.token = 'ooj_x';
  const own = [];
  ctx.draftAnswer = async (field) => { own.push(field.label); return 'My own answer'; };
  const c = { profile: {}, preferences: {}, settings: { fill: 'half' }, ai: { key: 'k', first: true }, serverAi: true };
  assert.equal(await ctx.answerUnknown({ label: 'Why us?', type: 'text' }, { id: 'j1' }, c), 'My own answer');
  assert.equal(c.wroteIt, true);
  assert.equal(await ctx.suggestAnswer({ label: 'Why us?', type: 'text' }, { id: 'j1' }, c), 'My own answer');
  assert.equal(await ctx.answerUnknown({ label: 'Notice period?', type: 'text' }, { id: 'j1' }, c), '30 days');
  assert.deepEqual(own, ['Why us?', 'Why us?']);
  assert.ok(bodies.every((b) => b.own_key === true));
  assert.equal(c.serverAi, true, 'the server stays in use for the free answers');
  // Full automatic never uses the own key, so it asks the server's model.
  bodies.length = 0;
  const full = { ...c, settings: { fill: 'full' } };
  await ctx.answerUnknown({ label: 'Why us?', type: 'text' }, { id: 'j1' }, full);
  assert.equal(bodies[0].own_key, undefined);
  assert.deepEqual(own, ['Why us?', 'Why us?']);
});

test('an API call that hangs times out with no status, so attempt calls count it as transient', async () => {
  const hang = (url, init) => new Promise((_, rej) => init.signal.addEventListener('abort', () => rej(init.signal.reason)));
  const { ctx, store } = worker(hang);
  store.token = 'ooj_x';
  const e = await ctx.api('/me/apply/summary', { timeout: 20 }).catch((x) => x);
  assert.equal(e.name, 'TimeoutError');
  assert.equal(e.status, undefined);
  const realApi = ctx.api;
  ctx.api = (path, o) => realApi(path, { ...o, timeout: 20 });
  assert.equal((await ctx.attemptCall('/me/apply/attempts', {}, 1)).transient, true);
});

test('a job id in the query string makes each job its own; other pages keep the id they had', async () => {
  const { ctx } = worker(async () => reply(200, {}));
  const a = await ctx.pageJobId('https://careers.checkpoint.com/index.php?m=cpcareers&a=show&joborderid=1');
  const b = await ctx.pageJobId('https://careers.checkpoint.com/index.php?m=cpcareers&a=show&joborderid=2');
  assert.notEqual(a, b);
  assert.equal(await ctx.pageJobId('https://iscar-fr.hunterhrms.com/?jobId=4658&utm_source=x'), await ctx.pageJobId('https://iscar-fr.hunterhrms.com/?jobId=4658'));
  // The id before this change, for a page with no such key: unchanged.
  const url = 'https://job-boards.greenhouse.io/embed/job_app?for=acme&token=123&utm_source=x';
  const key = 'https://job-boards.greenhouse.io/embed/job_app?for=acme&token=123&gh_jid=';
  const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(key)));
  assert.equal(await ctx.pageJobId(url), [...bytes.slice(0, 8)].map((x) => x.toString(16).padStart(2, '0')).join(''));
  assert.equal(ctx.sameJob('https://x.hunterhrms.com/?jobId=1', 'https://x.hunterhrms.com/?jobId=2'), false);
});

test('a run asks the server for the company guardrail and takes its refusal as a skip', async () => {
  const bodies = [];
  const { ctx, store } = worker(async (url, init) => {
    if (init && init.body) bodies.push([url, JSON.parse(init.body)]);
    return url.endsWith('/me/apply/attempts') ? reply(409, { code: 'company_recent', error: 'recent' }) : reply(204);
  });
  store.token = 'ooj_x';
  const r = await ctx.reserve({ id: '0123456789abcdef', url: 'https://acme.example/job/1', company_domain: 'acme.example' }, true);
  assert.equal(r.recent, true);
  assert.equal(bodies[0][1].auto, true);
  assert.equal(Object.keys(store.inflight).length, 0);
  const card = await ctx.reserve({ id: '0123456789abcdef', url: 'https://acme.example/job/1' });
  assert.equal(bodies[1][1].auto, undefined, "the user's own Submit is not an automatic run");
  assert.equal(card.recent, true);
});

test("an AI draft saved unchanged from the popup is approved; an edited one is the user's", async () => {
  const calls = [];
  const { ctx, store } = worker(async (url, init) => { calls.push([url.replace(/.*\/api/, ''), JSON.parse(init.body)]); return reply(200, {}); });
  store.token = 'ooj_x';
  await ctx.saveAnswer({ question: 'Years of Go?', answer: '5', job_id: 'j1', draft: '5 ' });
  await ctx.saveAnswer({ question: 'Years of Go?', answer: '6', job_id: 'j1', draft: '5' });
  assert.deepEqual(calls.map(([u, b]) => [u, b.decision]), [['/me/apply/answers/approve', 'approved'], ['/me/apply/answers', undefined]]);
});

test("a draft the server has no saved answer for is kept as the user's", async () => {
  const paths = [];
  const { ctx, store } = worker(async (url) => { paths.push(url.replace(/.*\/api/, '')); return url.endsWith('/approve') ? reply(404, { code: 'not_found' }) : reply(204); });
  store.token = 'ooj_x';
  await ctx.saveAnswer({ question: 'Why us?', answer: 'Because', job_id: 'j1', draft: 'Because' });
  assert.deepEqual(paths, ['/me/apply/answers/approve', '/me/apply/answers']);
});
