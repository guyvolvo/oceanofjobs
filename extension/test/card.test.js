// The card's and popup's Submit (submitHere) in the service worker, with
// the page side stubbed: inTab answers as the fillers would, and the
// credit calls are replaced. Nothing is pressed and nothing leaves the machine.
const test = require('node:test');
const assert = require('node:assert/strict');
const { worker, reply } = require('./worker.js');

// A worker whose credit calls succeed and whose settle() is recorded.
function card(inTab) {
  const { ctx } = worker(async () => reply(200, {}));
  const settled = [];
  const calls = [];
  ctx.jobForTab = async () => ({ id: '0123456789abcdef', board: false });
  ctx.reserve = async () => ({ attemptId: 'att-000001' });
  ctx.cardGate = async () => ({ ok: true });
  ctx.settle = async (id, outcome, why) => { settled.push([outcome, why]); };
  ctx.inTab = async (tabId, ats, method, args = []) => { calls.push([ats, method, args]); return inTab(ats, method, args); };
  return { ctx, settled, calls };
}

const sender = { tab: { id: 7 }, frameId: 0 };
// The worker's objects come from the vm's realm: compare them as plain data.
const plain = (x) => JSON.parse(JSON.stringify(x));

test('a form that only went away after the card pressed Submit is unconfirmed, not submitted', async () => {
  // generic.outcome on a form that vanished with no word from the site:
  // 'submitted' when asked loosely, unconfirmed when strict.
  const { ctx, settled } = card((ats, method, args) => ({
    submitInfo: { text: 'Submit', selector: 'button', application: true },
    submit: { url: 'https://acme.example/apply' },
    outcome: args[2] === true ? { failed: 'unconfirmed: the form closed without a confirmation' } : 'submitted',
  })[method]);
  const out = await ctx.submitHere({ url: 'https://acme.example/apply', frameId: 0 }, sender);
  assert.deepEqual(plain(out), { unknown: true });
  assert.deepEqual(settled.map((s) => s[0]), ['unconfirmed']);
});

test('the site saying thanks still counts as submitted', async () => {
  const { ctx, settled } = card((ats, method) => ({ submitInfo: { text: 'Submit', application: true }, submit: {}, outcome: 'submitted' })[method]);
  assert.deepEqual(plain(await ctx.submitHere({ url: 'https://acme.example/apply', frameId: 0 }, sender)), { submitted: true });
  assert.deepEqual(settled.map((s) => s[0]), ['submitted']);
});

// Fill application from the popup, past the fill (assist stubbed) to Full automatic's Submit.
async function popupFill(url, answers) {
  const w = card((ats, method) => answers[ats + '.' + method]);
  w.ctx.chrome.tabs = { get: async () => ({ id: 7, url, title: 'Engineer', status: 'complete' }) };
  await w.ctx.chrome.storage.local.set({ token: 'ooj_x', cv: { name: 'cv.pdf' } });
  w.ctx.workdayFirst = async () => null;
  w.ctx.readForm = async () => ({ fields: [] });
  w.ctx.assist = async () => ({ filled: 3, auto: true });
  const out = plain(await w.ctx.fillTab(7));
  return { ...w, out, pressed: w.calls.filter(([, m]) => m === 'submit').map(([a]) => a) };
}

test('Full automatic from the popup presses the dedicated Submit on Greenhouse, as runs do', async () => {
  const { out, pressed, settled } = await popupFill('https://job-boards.greenhouse.io/acme/jobs/1', {
    'generic.submitInfo': { text: 'Submit' }, 'generic.submit': {}, 'generic.outcome': 'submitted',
    'greenhouse.submit': true, 'greenhouse.outcome': 'submitted',
  });
  assert.deepEqual(out.sent, { submitted: true });
  assert.deepEqual(pressed, ['greenhouse']);
  assert.deepEqual(settled.map((s) => s[0]), ['submitted']);
});

test('Greenhouse finding no button to press settles as failed, nothing sent', async () => {
  const { out, settled } = await popupFill('https://job-boards.greenhouse.io/acme/jobs/1', { 'greenhouse.submit': false });
  assert.ok(out.sent.failed);
  assert.deepEqual(settled.map((s) => s[0]), ['failed']);
});

test('a site with no dedicated filler still gets the generic Submit', async () => {
  const { out, pressed } = await popupFill('https://careers.acme.example/apply', {
    'generic.submitInfo': { text: 'Submit', application: true }, 'generic.submit': {}, 'generic.outcome': 'submitted',
  });
  assert.deepEqual(out.sent, { submitted: true });
  assert.deepEqual(pressed, ['generic']);
});

// A fill from the popup or the card (assist, fillHere), with the account,
// the planner and the page stubbed. Returns the Filled record sent.
async function filledRecord(run, settings, submitInfo) {
  const { ctx } = card((ats, method) => ({ 'generic.submitInfo': submitInfo, 'greenhouse.read': { fields: [] } })[ats + '.' + method]);
  const sent = [];
  ctx.chrome.tabs = { get: async () => ({ id: 7, url: 'https://careers.acme.example/apply', status: 'complete' }) };
  await ctx.chrome.storage.local.set({ cv: { name: 'cv.pdf' } });
  ctx.account = async () => ({ profile: { settings, contact: { email: 'a@example.com' } }, preferences: {}, history: [], usage: { plan: 'pro', remaining: 5 } });
  ctx.pageJobId = async () => '0123456789abcdef';
  ctx.readForm = async () => ({ fields: [] });
  ctx.planWithSuggestions = async () => ({ plan: { fills: [], missing: [] }, suggested: [] });
  ctx.fillAndMark = async () => ({ filled: 3, missing: [], errors: [] });
  ctx.sendDurable = async (p, body) => { if (p === '/me/apply/filled') sent.push(plain(body)); };
  await run(ctx);
  assert.equal(sent.length, 1);
  return sent[0];
}

test('the Filled record says why Full automatic held the fill', async () => {
  const popup = (ctx) => ctx.assist(7, 0, 'generic', { fields: [] }, 'https://careers.acme.example/apply', 'Engineer');
  assert.equal((await filledRecord(popup, { fill: 'full' }, null)).hold, 'no_submit_button');
  assert.equal((await filledRecord(popup, { fill: 'half' }, { text: 'Submit', application: true })).hold, 'half_automatic');
  assert.ok(!('hold' in await filledRecord(popup, { fill: 'full' }, { text: 'Submit', application: true })), 'not held: no code');
  // Surecomp's "Keep in touch" mailing list (2026-11-09): never sent, in either mode.
  assert.equal((await filledRecord(popup, { fill: 'full' }, { text: 'Submit', application: false })).hold, 'not_application_form');
  assert.equal((await filledRecord(popup, { fill: 'half' }, { text: 'Submit', application: false })).hold, 'not_application_form');
  const onCard = (ctx) => ctx.fillHere({ url: 'https://job-boards.greenhouse.io/acme/jobs/1', title: 'Engineer', company: 'acme' }, 7, 0);
  assert.equal((await filledRecord(onCard, { fill: 'half' })).hold, 'half_automatic');
});

test('a board job whose posting asks automated tools not to apply: held in Full automatic, noted in Half', async () => {
  const optOut = (ctx) => {
    ctx.jobForTab = async () => ({ id: '0123456789abcdef', board: true });
    ctx.fetchJob = async () => ({ id: '0123456789abcdef', automation_opt_out: true });
    return ctx.assist(7, 0, 'generic', { fields: [] }, 'https://careers.acme.example/apply', 'Engineer');
  };
  const info = { text: 'Submit', application: true };
  assert.equal((await filledRecord(optOut, { fill: 'full' }, info)).hold, 'employer_opt_out');
  assert.equal((await filledRecord(optOut, { fill: 'half' }, info)).hold, 'employer_opt_out');
});

test('a run never opens a job whose posting opts out: it waits in Needs attention, the credit back', async () => {
  const { ctx, settled } = card(() => null);
  let opened = 0;
  ctx.canRun = () => true;
  ctx.chrome.tabs = { create: async () => { opened++; return { id: 9 }; } };
  ctx.fetchJob = async () => ({ id: 'aaaaaaaaaaaaaaaa', automation_opt_out: true });
  // From the list (autoCandidates): no flag on it, so the listing is read.
  const job = { id: 'aaaaaaaaaaaaaaaa', ats: 'greenhouse', url: 'https://job-boards.greenhouse.io/icf/jobs/1' };
  assert.equal(await ctx.applyTo(job, {}), 'skipped');
  assert.deepEqual(settled, [['needs_input', 'employer opted out']]);
  assert.equal(opened, 0);
});

// Surecomp, 2026-11-09: the card sent a mailing-list form as the
// application and charged for it. A form generic.js doesn't see as an
// application is never pressed, and no credit is reserved for it.
test('Submit on a form that does not look like an application: nothing reserved, nothing pressed', async () => {
  for (const info of [{ text: 'Submit', application: false }, { text: 'Submit' }]) {
    const { ctx, settled, calls } = card((ats, method) => ({ submitInfo: info, submit: {}, outcome: 'submitted' })[method]);
    let reserved = 0;
    ctx.reserve = async () => { reserved++; return { attemptId: 'att-000001' }; };
    const out = plain(await ctx.submitHere({ url: 'https://surecomp.com/careers/co/x', frameId: 0, auto: true }, sender));
    assert.deepEqual(out, { error: 'not an application form' });
    assert.equal(ctx.oojMatch.reasonText(out.error), "This page's form doesn't look like a job application, so it wasn't sent.");
    assert.equal(reserved, 0);
    assert.deepEqual(settled, []);
    assert.ok(!calls.some(([, m]) => m === 'submit'));
  }
});

test('a dedicated filler is not asked: its Submit goes on as before', async () => {
  const { out, pressed } = await popupFill('https://job-boards.greenhouse.io/acme/jobs/1', { 'greenhouse.submit': true, 'greenhouse.outcome': 'submitted' });
  assert.deepEqual(out.sent, { submitted: true });
  assert.deepEqual(pressed, ['greenhouse']);
});
