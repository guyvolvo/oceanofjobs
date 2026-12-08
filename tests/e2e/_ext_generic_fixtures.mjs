// extension/ats/generic.js on small forms built here, no network: which
// form it picks, the labels it reads, and what fill() does to the page.
// Run from the repo root: node tests/e2e/_ext_generic_fixtures.mjs
import { chromium } from "playwright";
import { createRequire } from "node:module";
import path from "node:path";
import fs from "node:fs";
import assert from "node:assert/strict";

const require = createRequire(import.meta.url);
const match = require(path.resolve("extension/lib/match.js"));
const browser = await chromium.launch({ channel: "chromium", headless: true });
const page = await browser.newPage();

async function load(html) {
  await page.setContent(html);
  await page.addScriptTag({ path: path.resolve("extension/lib/match.js") });
  await page.addScriptTag({ path: path.resolve("extension/ats/generic.js") });
}

let failed = 0;
async function check(name, fn) {
  try { await fn(); console.log("PASS", name); } catch (e) { failed++; console.log("FAIL", name, "\n ", e.message.split("\n").slice(0, 6).join("\n  ")); }
}

const FORM = `
  <header>
    <form role="search"><input name="q" placeholder="Search jobs"><input name="where"><input name="radius"></form>
    <form action="/newsletter/subscribe"><input type="email" placeholder="Email"><input name="n"><input name="m"><textarea></textarea></form>
  </header>
  <main><div id="app">
    <div><label for="fn">First name *</label><input id="fn"></div>
    <div><label>Last name<span>*</span><input name="ln"></label></div>
    <div><span id="em-l">Email address</span><input type="email" aria-labelledby="em-l" required></div>
    <div><input type="tel" aria-label="Phone"></div>
    <div><input placeholder="LinkedIn profile"></div>
    <div><p>Why do you want to work here?</p><div><textarea></textarea></div></div>
    <fieldset><legend>Will you require visa sponsorship?</legend>
      <label><input type="radio" name="sp" value="y" required>Yes</label><label><input type="radio" name="sp" value="n">No</label></fieldset>
    <div><label for="g">Gender</label><select id="g"><option value="">Select...</option><option>Male</option><option>Female</option><option>Decline to self-identify</option></select></div>
    <div><label for="cv">Resume/CV</label><input type="file" id="cv" style="display:none"><div>Drop your CV here</div></div>
    <input name="website_hp" style="position:absolute;left:-9999px" tabindex="-1" aria-hidden="true">
    <label><input type="checkbox" id="consent" required> I agree to the privacy policy</label>
    <input type="hidden" name="token" value="x">
    <p class="err" style="display:none">This field is required</p>
  </div></main>`;

const profile = {
  contact: { first_name: "Test", last_name: "Person", email: "t@example.com", phone: "+972 50 000 0000", location: "Tel Aviv, Israel" },
  links: { linkedin: "https://linkedin.com/in/t", github: "", website: "" },
  work: { authorized_countries: [], needs_sponsorship: true, notice_period: "", salary: "" },
  eeo: { gender: "decline" }, answers: [],
};
const cv = { name: "cv.pdf", type: "application/pdf", data: Buffer.from("%PDF-1.4 test").toString("base64") };

await check("reads the application, not the search or newsletter form", async () => {
  await load(FORM);
  const { fields } = await page.evaluate(() => globalThis.oojAts.generic.read());
  const brief = fields.map((f) => [f.label, f.type, f.required, f.options.join("|")]);
  assert.deepEqual(brief, [
    ["First name", "text", true, ""],
    ["Last name", "text", true, ""],
    ["Email address", "email", true, ""],
    ["Phone", "tel", false, ""],
    ["LinkedIn profile", "text", false, ""],
    ["Why do you want to work here?", "textarea", false, ""],
    ["Will you require visa sponsorship?", "radio", true, "Yes|No"],
    ["Gender", "select", false, "Male|Female|Decline to self-identify"],
    ["Resume/CV", "file", false, ""],
    ["I agree to the privacy policy", "checkbox", true, ""],
  ]);
});

await check("fills text, radio, select and file; leaves the consent box alone", async () => {
  await load(FORM);
  const { fields } = await page.evaluate(() => globalThis.oojAts.generic.read());
  const plan = match.planFill(fields, profile, {});
  assert.deepEqual(plan.missing.map((f) => f.label), ["I agree to the privacy policy"]);
  await page.evaluate(() => {
    window.__events = [];
    for (const el of document.querySelectorAll("#app input, #app select, #app textarea")) {
      for (const t of ["input", "change"]) el.addEventListener(t, () => window.__events.push(t + ":" + (el.id || el.name || el.type)));
    }
  });
  const res = await page.evaluate(([fills, cv]) => globalThis.oojAts.generic.fill(fills, cv), [plan.fills, cv]);
  assert.deepEqual(res.errors, []);
  const got = await page.evaluate(() => ({
    fn: document.getElementById("fn").value, ln: document.querySelector('[name="ln"]').value,
    email: document.querySelector('[type="email"][aria-labelledby]').value, phone: document.querySelector('[type="tel"]').value,
    li: document.querySelector('[placeholder="LinkedIn profile"]').value, sp: document.querySelector('[name="sp"]:checked')?.value,
    g: document.getElementById("g").value, cv: document.getElementById("cv").files[0]?.name,
    consent: document.getElementById("consent").checked, hp: document.querySelector('[name="website_hp"]').value, events: window.__events,
  }));
  assert.equal(got.fn, "Test");
  assert.equal(got.ln, "Person");
  assert.equal(got.email, "t@example.com");
  assert.equal(got.phone, "+972 50 000 0000");
  assert.equal(got.li, "https://linkedin.com/in/t");
  assert.equal(got.sp, "y");
  assert.equal(got.g, "Decline to self-identify");
  assert.equal(got.cv, "cv.pdf");
  assert.equal(got.consent, false);
  assert.equal(got.hp, "");
  // Frameworks listen for these, not for the value property.
  assert.ok(got.events.includes("input:fn") && got.events.includes("change:fn") && got.events.includes("change:cv"));
});

await check("a lone checkbox is ticked only for a yes", async () => {
  await load(FORM);
  const { fields } = await page.evaluate(() => globalThis.oojAts.generic.read());
  const box = fields.find((f) => f.type === "checkbox");
  await page.evaluate((f) => globalThis.oojAts.generic.fill([{ ...f, value: "No" }], null), box);
  assert.equal(await page.isChecked("#consent"), false);
  await page.evaluate((f) => globalThis.oojAts.generic.fill([{ ...f, value: "Yes" }], null), box);
  assert.equal(await page.isChecked("#consent"), true);
});

// A box that only says "Yes" under the question it answers (Comeet's
// privacy policy, NaturalInt, 2026-10-25): the label is the question.
await check("a lone Yes box takes the question above it", async () => {
  await load(`<form><label>Full name <input name="a"></label><label>Email <input type="email" name="b"></label>
    <label>Phone <input type="tel" name="c"></label><label>Resume <input type="file" name="cv"></label>
    <div class="q"><h4>I hereby agree and consent to NI's Privacy Policy *</h4><div>Required</div>
      <label><input type="checkbox" id="pp" required> Yes</label></div>
    <div class="q"><label><input type="checkbox" id="news"> Yes</label></div>
    <button type="submit">Submit</button></form>`);
  const got = await page.evaluate(() => globalThis.oojAts.generic.read());
  assert.ok(got.fields, JSON.stringify(got));
  const pp = got.fields.find((f) => f.type === "checkbox" && f.required);
  assert.ok(pp && /privacy policy/i.test(pp.label) && /Yes$/.test(pp.label), JSON.stringify(got.fields));
  assert.equal(match.mustAnswer(pp), "Yes");
});

// Comeet's questionnaire as its AngularJS app renders it (Fetcherr,
// 2026-10-20): the input is zero wide and transparent, its label[for]
// draws the circle and says "Yes", the question is the fieldset's legend
// and the radio's name, the value is "[object Object]". A change event is
// what the app's model listens to. Screening questions are often optional.
const comeetQuestion = (id, type, title, options, required = "") => `
  <li class="question"><fieldset class="fieldset">
    <div class="question-header"><legend class="question-title" id="">${title} </legend></div>
    <div><ul class="options">${options.map((o, i) => `
      <li class="clear clearAfter styled-form-component">
        <input class="checkbox focusHighlight ng-empty" type="${type}" id="${id}_${i}" name="${title}" value="[object Object]" ${required}>
        <label class="checkboxLabel ellipsis" for="${id}_${i}"><span class="fa-stack checkbox"><i class="fa fa-circle"></i><i class="fa fa-check ng-hide"></i></span><div class="option-title">${o}</div></label>
      </li>`).join("")}
    </ul></div>
  </fieldset></li>`;
const COMEET = `<style>.styled-form-component input { opacity: 0; width: 0; height: 0; margin: 0; } .ng-hide { display: none; }</style>
  <form name="applyForm" novalidate>
    <label for="fn">First name *</label><input id="fn" name="firstName" required>
    <label for="ln">Last name *</label><input id="ln" name="lastName" required>
    <label for="em">Email *</label><input id="em" name="email" type="email" required>
    <label for="cv">Resume *</label><input id="cv" name="cv" type="file" style="display:none">
    <ul class="questions">
      ${comeetQuestion("q1", "radio", "This position requires working from the Israel Netanya office- hybrid mode Can you meet this requirement?", ["Yes", "No"])}
      ${comeetQuestion("q2", "radio", "Do you have direct, hands-on experience architecting and deploying production environments on Azure?", ["Yes", "No"], "required")}
      ${comeetQuestion("q3", "checkbox", "Which clouds have you run production on?", ["Azure", "AWS", "GCP"], "required")}
    </ul>
    <label class="consent"><input type="checkbox" id="consent" name="consent" required> I agree to the processing of my data under the privacy policy</label>
    <label class="consent"><input type="checkbox" id="news" name="news"> Send me news about future jobs</label>
    <button type="submit">Submit Application</button>
  </form>
  <script>
    for (const el of document.querySelectorAll(".styled-form-component input")) el.addEventListener("change", () => {
      for (const m of document.getElementsByName(el.name)) {
        m.classList.toggle("ng-not-empty", m.checked);
        m.nextElementSibling.querySelector(".fa-check").classList.toggle("ng-hide", !m.checked);
      }
    });
  </script>`;

// What /me/apply/draft answers in the live tests: yes to a yes/no question, else the first option.
const draft = (f) => f.options.find((o) => /^yes$/i.test(o)) || f.options[0] || "Test answer";

await check("Comeet radios: read with the legend, options and nothing checked", async () => {
  await load(COMEET);
  const { fields } = await page.evaluate(() => globalThis.oojAts.generic.read());
  const brief = fields.filter((f) => ["radio", "checkbox"].includes(f.type)).map((f) => [f.label, f.type, f.required, f.options.join("|"), !!f.checked]);
  assert.deepEqual(brief, [
    ["This position requires working from the Israel Netanya office- hybrid mode Can you meet this requirement?", "radio", false, "Yes|No", false],
    ["Do you have direct, hands-on experience architecting and deploying production environments on Azure?", "radio", true, "Yes|No", false],
    ["Which clouds have you run production on?", "checkbox", true, "Azure|AWS|GCP", false],
    ["I agree to the processing of my data under the privacy policy", "checkbox", true, "", false],
    ["Send me news about future jobs", "checkbox", false, "", false],
  ]);
});

await check("Comeet radios: optional and required yes/no ticked, checkbox group ticked, consent boxes left alone", async () => {
  await load(COMEET);
  const { fields } = await page.evaluate(() => globalThis.oojAts.generic.read());
  const plan = match.planFill(fields, profile, {});
  // planWithSuggestions in background.js, with the stubbed AI.
  const asked = match.suggestable(fields, plan);
  assert.deepEqual(asked.map((f) => f.label.slice(0, 30)), ["Do you have direct, hands-on e", "Which clouds have you run prod", "This position requires working"]);
  const fills = [...plan.fills, ...asked.map((f) => ({ ...f, value: draft(f) }))];
  const res = await page.evaluate(([fills, cv]) => globalThis.oojAts.generic.fill(fills, cv), [fills, cv]);
  assert.deepEqual(res.errors, []);
  const got = await page.evaluate(() => ({
    picked: [...document.querySelectorAll(".styled-form-component input:checked")].map((el) => `${el.id}:${el.nextElementSibling.textContent.trim()}`),
    model: [...document.querySelectorAll(".styled-form-component input.ng-not-empty")].length,
    ticks: [...document.querySelectorAll(".fa-check:not(.ng-hide)")].length,
    consent: document.getElementById("consent").checked, news: document.getElementById("news").checked,
    fn: document.getElementById("fn").value, cv: document.getElementById("cv").files[0]?.name,
  }));
  assert.deepEqual(got.picked, ["q1_0:Yes", "q2_0:Yes", "q3_0:Azure"]);
  assert.equal(got.model, 3);
  assert.equal(got.ticks, 3);
  assert.equal(got.consent, false);
  assert.equal(got.news, false);
  assert.equal(got.fn, "Test");
  assert.equal(got.cv, "cv.pdf");
});

await check("Comeet radios: a question already answered is not suggested again", async () => {
  await load(COMEET);
  await page.click('label[for="q1_1"]');
  const { fields } = await page.evaluate(() => globalThis.oojAts.generic.read());
  const q1 = fields.find((f) => f.label.startsWith("This position"));
  assert.equal(q1.checked, true);
  assert.ok(!match.suggestable(fields, match.planFill(fields, profile, {})).includes(q1));
});

// An Experis job page (2026-10-20): the orange "שליחת קו"ח" button at the
// top and bottom opens a modal form whose only labels are placeholders, a
// CV or LinkedIn switch, a hidden file input and consent boxes, behind an
// invisible reCAPTCHA.
const EXPERIS_CONSENT = "*המידע אודותיי כפוף למדיניות הפרטיות. אני מאשר/ת הכללת קו”ח שלי במאגר המועמדים";
const EXPERIS = `<meta charset="utf-8"><title>איש/אשת תמיכה בכיר/ה - Experis</title><h1>איש/אשת תמיכה בכיר/ה</h1>
  <button class="bg-orange open-cv">שליחת קו"ח <svg width="10" height="10"></svg></button><p>על התפקיד</p>
  <button class="bg-orange open-cv">שליחת קו"ח</button>
  <div id="portal"></div><div class="grecaptcha-badge"></div>
  <script>
    for (const b of document.querySelectorAll(".open-cv")) b.addEventListener("click", () => { portal.innerHTML = \`
      <div role="dialog"><p>הגשת מועמדות למשרה:</p><form id="send-cv-form-CV" novalidate>
        <div><input id="text" name="firstName" type="text" placeholder="שם פרטי"></div>
        <div><input id="text" name="lastName" type="text" placeholder="שם משפחה"></div>
        <div><input id="email" name="email" type="text" placeholder="מייל"></div>
        <div><input id="text" name="phone" type="text" placeholder="נייד"></div>
        <div><div class="cv"><label><input type="radio" name="cv" id="send-cv-with-cv" style="appearance:none" checked>העלאת קורות חיים</label></div>
          <div class="linkedin"><label><input type="radio" name="linkedin" id="send-cv-linkedin" style="appearance:none">פרופיל לינקדאין</label></div></div>
        <div><label><input type="file" placeholder="העלאת קורות חיים " id="cv" name="file" style="display:none"><p>העלאת קורות חיים </p></label></div>
        <div><label><input type="checkbox" id="c1" name="c1" style="display:none"><div><p>${EXPERIS_CONSENT}</p></div></label></div>
        <div><label><input type="checkbox" id="c2" name="c2" style="display:none"><div><p>אני מאשר/ת קבלת הצעות עבודה במסרון ובמייל מהקבוצה</p></div></label></div>
        <button type="submit">שליחה</button>
      </form></div>\`; });
  </script>`;

await check("Experis: the Hebrew apply button opens the modal, placeholders name the fields, consent left alone, Submit flagged with the human check", async () => {
  await load(EXPERIS);
  const { fields } = await page.evaluate(() => globalThis.oojAts.generic.read());
  const plan = match.planFill(fields, profile, {});
  assert.deepEqual(plan.fills.map((f) => [f.label, f.key]), [
    ["שם פרטי", "first_name"], ["שם משפחה", "last_name"], ["מייל", "email"], ["נייד", "phone"], ["העלאת קורות חיים", "resume"]]);
  assert.deepEqual(match.suggestable(fields, plan), []);
  const res = await page.evaluate(([fills, cv]) => globalThis.oojAts.generic.fill(fills, cv), [plan.fills, cv]);
  assert.deepEqual(res.errors, []);
  const got = await page.evaluate(() => ({
    values: [...document.querySelectorAll("#send-cv-form-CV input[type=text]")].map((el) => el.value),
    cv: document.getElementById("cv").files[0]?.name, withCv: document.getElementById("send-cv-with-cv").checked,
    linkedin: document.getElementById("send-cv-linkedin").checked,
    consent: [...document.querySelectorAll("#send-cv-form-CV input[type=checkbox]")].map((el) => el.checked),
  }));
  assert.deepEqual(got, { values: ["Test", "Person", "t@example.com", "+972 50 000 0000"], cv: "cv.pdf", withCv: true, linkedin: false, consent: [false, false] });
  // Since 1.9.19 a page with a human check gets the card's Submit too, flagged botCheck.
  assert.deepEqual(await page.evaluate(() => globalThis.oojAts.generic.submitInfo()), { text: "שליחה", selector: 'button[type="submit"]', application: true, botCheck: true });
});

await check("a custom dropdown: options read on open, then picked", async () => {
  await load(`<form><label for="a">Full name</label><input id="a"><label for="b">Email</label><input id="b" type="email">
    <label for="c">Phone</label><input id="c" type="tel">
    <span id="dl">Do you need a visa?</span>
    <input id="dd" role="combobox" readonly aria-labelledby="dl" aria-controls="lb">
    <ul id="lb" role="listbox" hidden><li role="option">Yes</li><li role="option">No</li></ul></form>
    <script>
      dd.addEventListener("mousedown", () => { lb.hidden = false; });
      dd.addEventListener("keydown", (e) => { if (e.key === "Escape") lb.hidden = true; });
      lb.addEventListener("mousedown", (e) => { dd.value = e.target.textContent; lb.hidden = true; });
    </script>`);
  const { fields } = await page.evaluate(() => globalThis.oojAts.generic.read());
  const dd = fields.find((f) => f.type === "combobox");
  assert.deepEqual([dd.label, dd.options], ["Do you need a visa?", ["Yes", "No"]]);
  assert.equal(await page.isHidden("#lb"), true);
  const res = await page.evaluate((f) => globalThis.oojAts.generic.fill([{ ...f, value: "No" }], null), dd);
  assert.deepEqual(res.errors, []);
  assert.equal(await page.inputValue("#dd"), "No");
});

await check("an Apply button that reveals the form is clicked, then the form read", async () => {
  await load(`<h1>Engineer</h1><button id="go" onclick="document.getElementById('f').hidden=false">Apply now</button>
    <form id="f" hidden><label>Full name <input name="a"></label><label>Email <input type="email" name="b"></label>
    <label>Phone <input type="tel" name="c"></label><button type="submit">Submit</button></form>`);
  const { fields } = await page.evaluate(() => globalThis.oojAts.generic.read());
  assert.deepEqual(fields.map((f) => f.label), ["Full name", "Email", "Phone"]);
});

await check("a read after a fill keeps each field's name and gives a follow-up question a new one", async () => {
  await load(`<form><label>Full name <input name="a"></label><label>Email <input type="email" name="b"></label>
    <fieldset><legend>Do you need sponsorship?</legend><label><input type="radio" name="sp" value="y">Yes</label><label><input type="radio" name="sp" value="n">No</label></fieldset>
    <div id="more"></div><label>Phone <input type="tel" name="c"></label></form>`);
  const first = await page.evaluate(() => globalThis.oojAts.generic.read());
  await page.evaluate(() => { document.getElementById("more").innerHTML = '<label>Which visa? <input name="v"></label>'; });
  const again = await page.evaluate(() => globalThis.oojAts.generic.read(true));
  const was = Object.fromEntries(first.fields.map((f) => [f.label, f.name]));
  for (const f of again.fields.filter((x) => x.label !== "Which visa?")) assert.equal(f.name, was[f.label], f.label);
  assert.ok(!Object.values(was).includes(again.fields.find((f) => f.label === "Which visa?").name));
});

await check("a read again never presses an Apply button", async () => {
  await load(`<h1>Engineer</h1><button id="go" onclick="window.__pressed = true">Apply now</button>`);
  const res = await page.evaluate(() => globalThis.oojAts.generic.read(true));
  assert.equal(res.error, "No application form on this page.");
  assert.equal(await page.evaluate(() => window.__pressed || false), false);
});

await check("an Apply link to another page is handed back to follow", async () => {
  await serve(`<title>Engineer</title><h1>Engineer</h1><p>About the job</p><a href="/jobs/1/apply">Apply for this job</a>`, "https://fixture.test/jobs/1");
  const res = await page.evaluate(() => globalThis.oojAts.generic.read());
  assert.match(res.openUrl, /\/jobs\/1\/apply$/);
});

// comm-it.com (live, 2026-11-09): the homepage's "APPLY NOW" led to a page
// of jobs and a general CV form, which was then filled as an application.
await check("a homepage's Apply now is not followed", async () => {
  await serve(`<title>Comm-IT</title><h1>Cloud and data services</h1><a href="/commit-jobs">Careers</a><a href="/commit-jobs">APPLY NOW</a>`, "https://fixture.test/");
  assert.deepEqual(await page.evaluate(() => globalThis.oojAts.generic.read()), { error: "No application form on this page." });
});

// silverfort.com/careers (live, 2026-11-09): the first job's Apply was pressed
// on a page listing many jobs, a job the user never chose.
await check("on a list of jobs, no job's Apply is pressed or followed", async () => {
  const rows = ["Account Manager", "Sales Engineer", "Backend Developer", "Product Designer"]
    .map((t, i) => `<div><h3>${t}</h3><a href="/careers/co/x/${i}/job/all/">Apply now</a></div>`).join("");
  await serve(`<title>Careers and Open Job Opportunities</title><h1>Open positions</h1>${rows}`, "https://fixture.test/careers/");
  assert.deepEqual(await page.evaluate(() => globalThis.oojAts.generic.read()), { error: "No application form on this page." });
});

await check("a form's own Apply submit button is never pressed", async () => {
  await load(`<form onsubmit="window.__sent = true; return false"><input name="code" placeholder="Promo code"><button type="submit">Apply</button></form>`);
  const res = await page.evaluate(() => globalThis.oojAts.generic.read());
  assert.equal(res.error, "No application form on this page.");
  assert.equal(await page.evaluate(() => window.__sent || false), false);
});

await check("formHere: an application form counts, a comment form does not", async () => {
  await load(FORM);
  assert.deepEqual(await page.evaluate(() => globalThis.oojAts.generic.formHere()), { score: 16, file: true, contactOnly: false, application: true });
  await load(`<form id="commentform" action="/wp-comments-post.php"><input name="author"><input type="email" name="email"><input name="url"><textarea name="comment"></textarea></form>`);
  assert.deepEqual(await page.evaluate(() => globalThis.oojAts.generic.formHere()), { score: 0 });
  await load(`<input placeholder="Search"><button>Go</button>`);
  assert.deepEqual(await page.evaluate(() => globalThis.oojAts.generic.formHere()), { score: 0 });
});

// The submit button submitButton() picks, as "text|tag", or null.
const FIELDS = `<label>Full name <input name="a"></label><label>Email <input type="email" name="b"></label><label>Phone <input type="tel" name="c"></label>`;
const picked = () => page.evaluate(() => {
  const b = globalThis.oojAts.generic.submitButton();
  return b && `${(b.textContent || b.value).trim()}|${b.tagName.toLowerCase()}`;
});
const BUTTONS = [
  ["a classic form's submit button", `<form>${FIELDS}<button type="submit">Submit</button></form>`, "Submit|button"],
  ["a div form's single Apply button", `<div id="app"><div>${FIELDS}</div><div><button class="btn">Apply</button></div></div>`, "Apply|button"],
  ["a form with only Next", `<form>${FIELDS}<button type="submit">Next</button></form>`, null],
  ["Submit application over Save draft", `<form>${FIELDS}<button type="submit">Save draft</button><button type="submit">Submit application</button></form>`, "Submit application|button"],
  ["the real Submit, not Apply with LinkedIn", `<form>${FIELDS}<button type="button">Apply with LinkedIn</button><input type="submit" value="Submit"></form>`, "Submit|input"],
  ["two submit buttons of equal weight", `<form>${FIELDS}<button type="submit">Send</button><button type="submit">Submit</button></form>`, null],
  ["a cookie banner's Accept outside the form", `<div class="cookie-banner"><button>Accept</button><button>Reject</button></div><form>${FIELDS}<button>Submit</button></form>`, "Submit|button"],
  ["a form with no button and a cookie Accept", `<div class="cookies"><button>Accept all</button></div><form>${FIELDS}</form>`, null],
  ["a German form", `<form>${FIELDS}<button type="button">Zurück</button><button type="submit">Bewerbung absenden</button></form>`, "Bewerbung absenden|button"],
  ["a Hebrew step button", `<form>${FIELDS}<button type="submit">הבא</button></form>`, null],
  ["a form behind a CAPTCHA", `<form>${FIELDS}<iframe src="https://www.google.com/recaptcha/api2/anchor?k=x" style="width:304px;height:78px"></iframe><button>Submit</button></form>`, null],
];
for (const [name, html, want] of BUTTONS) {
  await check(`submitButton: ${name}`, async () => {
    await load(html);
    await page.evaluate(() => globalThis.oojAts.generic.read());
    assert.equal(await picked(), want);
  });
}

// Pages at a real address, so the URL can change.
async function serve(html, at = "https://fixture.test/jobs/1") {
  await page.unroute("https://fixture.test/**");
  await page.route("https://fixture.test/**", (r) => r.fulfill({ contentType: "text/html", body: html }));
  await page.goto(at);
  await page.addScriptTag({ path: path.resolve("extension/lib/match.js") });
  await page.addScriptTag({ path: path.resolve("extension/ats/generic.js") });
}
const sendAndWatch = (ms) => page.evaluate(async (ms) => {
  const g = globalThis.oojAts.generic;
  await g.read();
  const before = g.submit();
  const started = Date.now();
  const out = await g.outcome(before, ms);
  return { out, took: Date.now() - started };
}, ms);
const OUTCOMES = [
  ["a thank-you message replaces the form", `<p>Thank you for your interest in Acme.</p><form id="f" onsubmit="event.preventDefault(); setTimeout(() => f.outerHTML = '<h2>Thank you for applying!</h2>', 300)">${FIELDS}<button>Submit</button></form>`, "submitted"],
  ["the address moves to /thank-you", `<form onsubmit="event.preventDefault(); history.pushState({}, '', '/jobs/1/thank-you')">${FIELDS}<button>Submit</button></form>`, "submitted"],
  ["a required field the browser holds back", `<form>${FIELDS}<label>Why us? <textarea required></textarea></label><button>Submit</button></form>`, { failed: "form errors: Why us?" }],
  ["a field the site marks invalid", `<form novalidate onsubmit="event.preventDefault(); const e = document.querySelector('[type=email]'); e.value = ''; e.setAttribute('aria-invalid', 'true')">${FIELDS}<button>Submit</button></form>`, { failed: "form errors: Email" }],
  ["error text and nothing sent", `<form novalidate onsubmit="event.preventDefault(); document.getElementById('err').hidden = false">${FIELDS}<p id="err" class="form-error" hidden>Something went wrong, please try again</p><button>Submit</button></form>`, { failed: "form errors: Something went wrong, please try again" }],
  ["an error already showing before the click", `<form novalidate onsubmit="event.preventDefault()">${FIELDS}<p class="field-error">Unable to fetch address suggestions</p><button>Submit</button></form>`, null],
  ["a required field with a JavaScript submit button", `<form>${FIELDS}<label>Why us? <textarea required></textarea></label><button type="button">Submit application</button></form>`, null],
  ["a form that hides while sending and comes back", `<form id="f" onsubmit="event.preventDefault(); f.hidden = true; setTimeout(() => f.hidden = false, 1000)">${FIELDS}<button>Submit</button></form>`, null],
  ["nothing happens", `<form onsubmit="event.preventDefault()">${FIELDS}<button>Submit</button></form>`, null],
  ["a success notice the SENT wording misses is unconfirmed, not an error", `<form novalidate onsubmit="event.preventDefault(); document.getElementById('ok').hidden = false">${FIELDS}<div id="ok" role="alert" class="MuiAlert-standardSuccess" hidden>Done! We got your details.</div><button>Submit</button></form>`, null],
];
for (const [name, html, want] of OUTCOMES) {
  await check(`outcome: ${name}`, async () => {
    await serve(html);
    const { out, took } = await sendAndWatch(2500);
    assert.deepEqual(out, want);
    if (want === null) assert.ok(took >= 2500 && took < 4000, `waited ${took} ms`);
  });
}

// An automatic run's strict check: only the site's own word counts.
const strictWatch = (ms) => page.evaluate(async (ms) => {
  const g = globalThis.oojAts.generic;
  await g.read();
  return g.outcome(g.submit(), ms);
}, ms);
await check("strict outcome: a form that only goes away is unconfirmed", async () => {
  await serve(`<form id="f" onsubmit="event.preventDefault(); setTimeout(() => f.remove(), 300)">${FIELDS}<button>Submit</button></form>`);
  assert.deepEqual(await strictWatch(12000), { failed: "unconfirmed: the form closed without a confirmation" });
});
await check("strict outcome: a thank-you message still counts", async () => {
  await serve(`<form id="f" onsubmit="event.preventDefault(); f.outerHTML = '<h2>Thank you for applying!</h2>'">${FIELDS}<button>Submit</button></form>`);
  assert.equal(await strictWatch(5000), "submitted");
});

// A wizard: page one has Next, page two the button that sends.
const WIZARD = `<form id="f" onsubmit="event.preventDefault()">
  <div id="p1">${FIELDS}<button type="button" onclick="p1.remove(); p2.hidden = false">Save and Continue</button></div>
  <div id="p2" hidden><label>Why us? <textarea name="why"></textarea></label><label>Years of experience <input name="y"></label>
    <label>Notice period <input name="n"></label><button>Submit</button></div></form>`;
await check("wizard: no submit on page one, Next moves to page two, which has Submit", async () => {
  await serve(WIZARD);
  const r = await page.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    const one = await g.read();
    const first = g.submitInfo();
    const before = g.next();
    const moved = await g.nextOutcome(before, 3000);
    const two = await g.read();
    return { one: one.fields.map((f) => f.label), first, moved, two: two.fields.map((f) => f.label), last: g.submitInfo() };
  });
  assert.deepEqual(r.one, ["Full name", "Email", "Phone"]);
  assert.equal(r.first, null);
  assert.equal(r.moved, "moved");
  assert.deepEqual(r.two, ["Why us?", "Years of experience", "Notice period"]);
  assert.equal(r.last.text, "Submit");
});
await check("wizard: Next refused by the form is a failure, not a move", async () => {
  await serve(`<form id="f" novalidate onsubmit="event.preventDefault()">${FIELDS}
    <button type="button" onclick="document.querySelector('[type=email]').setAttribute('aria-invalid', 'true')">Next</button></form>`);
  const r = await page.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    await g.read();
    return g.nextOutcome(g.next(), 3000);
  });
  assert.deepEqual(r, { failed: "form errors: Email" });
});

await check("wall: a password field on show is a sign-in wall", async () => {
  await serve(`<form><label>Email <input type="email"></label><label>Password <input type="password"></label><button>Sign in</button></form>`);
  assert.deepEqual(await page.evaluate(() => globalThis.oojAts.generic.wall()), { signIn: true, captcha: false });
  await serve(`<form>${FIELDS}<button>Submit</button></form>`);
  assert.deepEqual(await page.evaluate(() => globalThis.oojAts.generic.wall()), { signIn: false, captcha: false });
});

// BambooHR and JazzHR, live on 2026-11-09: a reCAPTCHA checkbox in the form.
// A run hands that form to the user (Needs attention), not "no Submit button".
await check("wall: an I'm-not-a-robot box in the form is a CAPTCHA", async () => {
  await serve(`<form>${FIELDS}<iframe src="https://www.google.com/recaptcha/api2/anchor?k=test" srcdoc="<p>I'm not a robot</p>" style="width:304px;height:78px"></iframe><button>Submit Application</button></form>`);
  assert.deepEqual(await page.evaluate(async () => { await globalThis.oojAts.generic.read(); return globalThis.oojAts.generic.wall(); }), { signIn: false, captcha: true });
});

// SmartRecruiters' oneclick-ui when DataDome challenges the browser (seen
// 2026-11-09): the page is only the challenge frame, whose address carries
// the form's own in its referer. It is a CAPTCHA, not a form to open.
await check("a DataDome challenge is a CAPTCHA, not an embedded form", async () => {
  const src = "https://geo.captcha-delivery.com/captcha/?initialCid=x&referer=https%3A%2F%2Fjobs.smartrecruiters.com%2Foneclick-ui%2Fcompany%2FAcme%2Fpublication%2F1&t=fe";
  await serve(`<iframe src="${src}" srcdoc="<p>Slide right to complete the puzzle</p>" style="width:100%;height:500px;border:0"></iframe>`);
  assert.deepEqual(await page.evaluate(() => globalThis.oojAts.generic.read()), { error: "A CAPTCHA stands in front of the form. Solve it, then try again." });
});

await check("a bot trap is never read, so never filled", async () => {
  await serve(`<form>${FIELDS}<label>Leave empty <input data-automation-id="beecatcher" name="x"></label><button>Submit</button></form>`);
  const labels = await page.evaluate(async () => (await globalThis.oojAts.generic.read()).fields.map((f) => f.label));
  assert.deepEqual(labels, ["Full name", "Email", "Phone"]);
});

await check("a button dropdown (Workday's) is read with its options and picked", async () => {
  await serve(`<form>${FIELDS}<div><label id="src-l">How did you hear about us?</label>
    <button type="button" aria-haspopup="listbox" aria-labelledby="src-l" aria-controls="src" onclick="src.hidden = false">Select One</button>
    <ul id="src" role="listbox" hidden><li role="option" onclick="this.parentElement.previousElementSibling.textContent = this.textContent; this.parentElement.hidden = true">LinkedIn</li>
      <li role="option" onclick="this.parentElement.previousElementSibling.textContent = this.textContent; this.parentElement.hidden = true">Referral</li></ul></div>
    <button>Submit</button></form>`);
  const r = await page.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    const { fields } = await g.read();
    const f = fields.find((x) => x.label === "How did you hear about us?");
    const res = await g.fill([{ ...f, value: "Referral" }], null);
    return { type: f.type, options: f.options, errors: res.errors, shows: document.querySelector('[aria-haspopup]').textContent };
  });
  assert.deepEqual(r, { type: "combobox", options: ["LinkedIn", "Referral"], errors: [], shows: "Referral" });
});

// Recruitee's dropdowns (Downshift), as on a live form 2026-10-28: each
// list is named after its button by aria-labelledby, stays on the page
// when closed (only faded out), takes focus when open and hears Escape
// only there.
const DOWNSHIFT = (id, label, options) => `<div><label for="${id}">${label}</label>
  <button type="button" id="${id}" aria-haspopup="listbox" onclick="const m = this.nextElementSibling; m.style.opacity = 1; m.setAttribute('aria-expanded', 'true'); m.focus()">Auswählen</button>
  <div role="listbox" tabindex="-1" aria-labelledby="${id}" aria-expanded="false" style="opacity:0"
    onkeydown="if (event.key === 'Escape') { this.style.opacity = 0; this.setAttribute('aria-expanded', 'false'); this.previousElementSibling.focus() }">
    ${options.map((o) => `<div role="option" onclick="const m = this.parentElement; m.previousElementSibling.textContent = this.textContent; m.style.opacity = 0; m.setAttribute('aria-expanded', 'false')">${o}</div>`).join("")}</div></div>`;
await check("Downshift dropdowns (Recruitee): each read from its own list, closed again, and picked", async () => {
  await serve(`<form>${FIELDS}${DOWNSHIFT("sal", "Anrede", ["Herr", "Frau", "Kein/e"])}${DOWNSHIFT("cc", "Ländervorwahl", ["Deutschland", "Israel"])}<button>Senden</button></form>`);
  const r = await page.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    const { fields } = await g.read();
    const open = () => [...document.querySelectorAll('[role="listbox"]')].map((m) => m.getAttribute("aria-expanded"));
    const afterRead = open();
    const res = await g.fill([{ ...fields.find((f) => f.label === "Anrede"), value: "Frau" }], null);
    return { options: fields.slice(3).map((f) => f.options.join("|")), afterRead, errors: res.errors, shows: sal.textContent, afterFill: open() };
  });
  assert.deepEqual(r, { options: ["Herr|Frau|Kein/e", "Deutschland|Israel"], afterRead: ["false", "false"], errors: [], shows: "Frau", afterFill: ["false", "false"] });
});

// Workday's phone block as a saved My Information page has it (2026-10-28),
// values made up: the country code prompt shows its choice as a pill with
// role="option", on show next to every closed dropdown. The device type list
// draws a moment after the press, as Workday's does.
const WD_PHONE = (pill) => `<form>${FIELDS}
  <div data-automation-id="formField-phoneType"><label for="pt">Phone Device Type<abbr>*</abbr></label>
    <button aria-haspopup="listbox" type="button" id="pt" name="phoneType" onkeydown="if (event.key === 'Escape') pl.hidden = true"
      onclick="setTimeout(() => { pl.hidden = false; this.setAttribute('aria-controls', 'pl'); }, 100)">Select One</button></div>
  <ul id="pl" role="listbox" hidden><li role="option" aria-disabled="true">Select One</li>
    <li role="option" onclick="pt.textContent = this.textContent; pl.hidden = true">Landline</li>
    <li role="option" onclick="pt.textContent = this.textContent; pl.hidden = true">Mobile</li></ul>
  <div data-automation-id="formField-countryPhoneCode"><label for="cc">Country Phone Code<abbr>*</abbr></label>
    <div data-automation-id="multiSelectContainer"><input id="cc" placeholder="Search" data-uxi-widget-type="selectinput" data-automation-id="searchBox" aria-required="true">
      <ul role="listbox" data-automation-id="selectedItemList"><li><div role="option" data-automation-id="selectedItem"><p data-automation-id="promptOption">${pill}</p></div></li></ul></div></div>
  <div data-automation-id="formField-phoneNumber"><label for="pn">Phone Number<abbr>*</abbr></label><input id="pn" name="phoneNumber"></div>
  <button>Save and Continue</button></form>`;
await check("Workday's phone block: device type from its own list, a country code already chosen left alone", async () => {
  await serve(WD_PHONE("Israel (+972)"));
  const p = { ...profile, contact: { ...profile.contact, phone: "+972 58 700 0000" } };
  const r = await page.evaluate(async (p) => {
    const g = globalThis.oojAts.generic;
    const { fields } = await g.read();
    const plan = globalThis.oojMatch.planFill(fields, p, {});
    const res = await g.fill(plan.fills.filter((f) => f.key !== "full_name" && f.key !== "email"), null);
    return { read: fields.slice(3).map((f) => [f.label, f.type, f.options.join("|")]), plan: plan.fills.slice(3).map((f) => [f.key, f.value]),
      errors: res.errors, type: pt.textContent, code: cc.value, number: pn.value, open: !pl.hidden };
  }, p);
  assert.deepEqual(r, {
    read: [["Phone Device Type", "combobox", "Select One|Landline|Mobile"], ["Country Phone Code", "combobox", ""], ["Phone Number", "text", ""]],
    plan: [["phone_type", "Mobile"], ["phone_code", "Israel"], ["phone", "587000000"]],
    errors: [], type: "Mobile", code: "", number: "587000000", open: false,
  });
});
await check("Workday's country code prompt with another country and no list: an error, the search box left empty", async () => {
  await serve(WD_PHONE("United States of America (+1)"));
  const r = await page.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    const { fields } = await g.read();
    const f = fields.find((x) => x.label === "Country Phone Code");
    return { errors: (await g.fill([{ ...f, key: "phone_code", value: "Israel" }], null)).errors, code: cc.value };
  });
  assert.deepEqual(r, { errors: ["Country Phone Code: no options to pick from"], code: "" }, JSON.stringify(r));
});

await check("the question above a box beats its placeholder when it says more about the same thing", async () => {
  await serve(`<form><label>Full name <input name="n"></label><label>Email <input type="email" name="e"></label>
    <div>Referrer's email</div><input name="r" placeholder="Email">
    <h3>Personal details</h3><input name="f" placeholder="First name"></form>`);
  const labels = await page.evaluate(async () => (await globalThis.oojAts.generic.read()).fields.map((f) => f.label));
  assert.ok(labels.includes("Referrer's email") && labels.includes("First name"), JSON.stringify(labels));
});

// ats/workday.js pins Workday's form; the pin counts on Workday only.
const PINNED = `<form id="other">${FIELDS}<label>A <input name="a1"></label><label>B <input name="b1"></label><textarea></textarea></form>
    <div data-ooj-root><label>Given name <input name="g"></label><label>Email <input type="email" name="e"></label><label>Phone <input type="tel" name="t"></label></div>`;
async function serveAt(html, at) {
  await page.route(at, (r) => r.fulfill({ contentType: "text/html", body: html }));
  await page.goto(at);
  await page.addScriptTag({ path: path.resolve("extension/lib/match.js") });
  await page.addScriptTag({ path: path.resolve("extension/ats/generic.js") });
}
await check("a pinned form area wins over a bigger form elsewhere, on Workday", async () => {
  await serveAt(PINNED, "https://acme.wd1.myworkdayjobs.com/en-US/careers/job/Tel-Aviv/Engineer_R1/apply");
  const labels = await page.evaluate(async () => (await globalThis.oojAts.generic.read()).fields.map((f) => f.label));
  assert.deepEqual(labels, ["Given name", "Email", "Phone"]);
});
await check("a page's own data-ooj-root counts for nothing off Workday", async () => {
  await serve(PINNED);
  const r = await page.evaluate(async () => ({ labels: (await globalThis.oojAts.generic.read()).fields.map((f) => f.label),
    pinned: !!document.querySelector("[data-ooj-root]") && globalThis.oojAts.generic.evidence(document.querySelector("[data-ooj-root]")).score }));
  assert.ok(!r.labels.includes("Given name"), JSON.stringify(r));
});

await check("web components: fields inside open shadow roots are read, labelled and filled", async () => {
  await serve(`<script>
    customElements.define("x-input", class extends HTMLElement {
      connectedCallback() { const r = this.attachShadow({ mode: "open" });
        r.innerHTML = '<label for="i">' + this.getAttribute("label") + ' *</label><input id="i" type="' + (this.getAttribute("type") || "text") + '">'; } });
    customElements.define("x-button", class extends HTMLElement {
      connectedCallback() { this.attachShadow({ mode: "open" }).innerHTML = '<button type="button">' + this.getAttribute("label") + '</button>'; } });
  </script><div id="app"><x-input label="First name"></x-input><x-input label="Last name"></x-input>
    <x-input label="Email" type="email"></x-input><x-input label="Phone number" type="tel"></x-input><x-button label="Submit"></x-button></div>`);
  const r = await page.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    const { fields } = await g.read();
    await g.fill(fields.filter((f) => f.label === "Email").map((f) => ({ ...f, value: "t@example.com" })), null);
    const email = document.querySelectorAll("x-input")[2].shadowRoot.querySelector("input").value;
    return { labels: fields.map((f) => f.label), required: fields.every((f) => f.required), email, submit: g.submitInfo() && g.submitInfo().text };
  });
  assert.deepEqual(r, { labels: ["First name", "Last name", "Email", "Phone number"], required: true, email: "t@example.com", submit: "Submit" }, JSON.stringify(r));
});

await check("SmartRecruiters' localised I'm interested link leads to the form", async () => {
  await load(`<h1>Manager</h1><a class="button js-oneclick" data-sr-track="apply" href="https://jobs.smartrecruiters.com/oneclick-ui/company/X/publication/1">Je suis intéressé(e)</a>`);
  assert.equal((await page.evaluate(() => globalThis.oojAts.generic.read())).openUrl, "https://jobs.smartrecruiters.com/oneclick-ui/company/X/publication/1");
});

await check("a searchable dropdown's short list is read; a city search box is not", async () => {
  const combo = (id, label, opts) => `<div><label for="${id}">${label} *</label>
    <input id="${id}" role="combobox" aria-controls="${id}-l" aria-autocomplete="list" onmousedown="document.getElementById('${id}-l').hidden = false">
    <ul id="${id}-l" role="listbox" hidden>${opts.map((o) => `<li role="option">${o}</li>`).join("")}</ul></div>`;
  await serve(`<form>${FIELDS}${combo("rtw", "What is your right-to-work status?", ["British citizen", "Settled status", "Valid visa"])}
    ${combo("city", "City", ["London", "Leeds", "Bristol"])}<button>Submit</button></form>`);
  const r = await page.evaluate(async () => Object.fromEntries((await globalThis.oojAts.generic.read()).fields.map((f) => [f.label, f.options])));
  assert.deepEqual(r["What is your right-to-work status?"], ["British citizen", "Settled status", "Valid visa"]);
  assert.deepEqual(r.City, []);
});

// Boxes that list only once typed: each typed letter answers after delay
// ms with the choices that start like it, then later (if given) with more.
const typeahead = (id, label, opts, delay, later) => `<div><label for="${id}">${label}</label>
  <input id="${id}" role="combobox" aria-controls="${id}-l" autocomplete="off"><ul id="${id}-l" role="listbox"></ul>
  <script>{ const i = document.getElementById("${id}"), l = document.getElementById("${id}-l");
    const show = (xs) => { l.innerHTML = xs.map((o) => '<li role="option">' + o + '</li>').join(''); for (const li of l.children) li.onclick = () => { i.value = li.textContent; l.innerHTML = ''; }; };
    i.addEventListener("input", () => { const q = i.value.toLowerCase().slice(0, 2); setTimeout(() => show(${JSON.stringify(opts)}.filter((o) => o.toLowerCase().startsWith(q))), ${delay});
      ${later ? `setTimeout(() => show(${JSON.stringify(later)}), ${delay} + 800);` : ""} }); }</script></div>`;
const fillTimed = (label, value, key) => page.evaluate(async ([label, value, key]) => {
  const g = globalThis.oojAts.generic;
  const f = (await g.read()).fields.find((x) => x.label === label);
  const started = Date.now();
  const { errors } = await g.fill([{ ...f, key, value }], null);
  return { errors, took: Date.now() - started, value: document.querySelector('[data-ooj="' + f.name + '"]').value };
}, [label, value, key]);
await check("a city box that lists once typed is picked without waiting for a list on open", async () => {
  await serve(`<form>${FIELDS}${typeahead("city", "City", ["London, UK", "Leeds, UK"], 300)}<button>Submit</button></form>`);
  const r = await fillTimed("City", "London, UK", "location");
  assert.deepEqual([r.errors, r.value], [[], "London, UK"]);
  assert.ok(r.took < 1000, `took ${r.took} ms`);
});
await check("a city box with no list of its own picks from what typing shows, not another field's open list", async () => {
  // Another dropdown's list is open; the city box names no list and draws one after the form when typed into.
  await serve(`<form>${FIELDS}<ul role="listbox"><li role="option">Paris, France</li></ul><label>City <input name="city" autocomplete="off"></label><button>Submit</button></form>
    <script>const city = document.querySelector('[name=city]');
      document.addEventListener('click', (e) => { if (e.target.matches('[role=option]')) city.value = e.target.textContent; });
      city.addEventListener('input', () => setTimeout(() => { if (!document.getElementById('sug')) document.body.insertAdjacentHTML('beforeend', '<ul id="sug" role="listbox"><li role="option">London, UK</li></ul>'); }, 200));</script>`);
  const r = await page.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    const f = (await g.read()).fields.find((x) => x.label === "City");
    const { errors } = await g.fill([{ ...f, type: "combobox", key: "location", value: "London, UK" }], null);
    return { errors, value: document.querySelector("[name=city]").value };
  });
  assert.deepEqual(r, { errors: [], value: "London, UK" });
});
await check("a number box takes 50,000 as 50000, and a word it empties is an error", async () => {
  await serve(`<form>${FIELDS}<label>Expected salary <input type="number" name="pay"></label><label>Years <input type="number" name="yrs"></label><button>Submit</button></form>`);
  const r = await page.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    const fields = (await g.read()).fields;
    const by = (l) => fields.find((x) => x.label === l);
    const { errors } = await g.fill([{ ...by("Expected salary"), value: "$50,000" }, { ...by("Years"), value: "five" }], null);
    return { errors, pay: document.querySelector("[name=pay]").value };
  });
  assert.deepEqual(r, { errors: ['Years: the field did not take "five"'], pay: "50000" });
});
await check("a typed list that settles without the answer gives up early; one that changes still gets it", async () => {
  await serve(`<form>${FIELDS}${typeahead("school", "School", ["Oxford Brookes", "Oxford College"], 200)}${typeahead("uni", "University", ["Oxford Brookes"], 200, ["Oxford Brookes", "Oxford University"])}<button>Submit</button></form>`);
  const none = await fillTimed("School", "Oxford University");
  assert.deepEqual(none.errors, ['School: no option matches "Oxford University"']);
  assert.ok(none.took < 2500, `took ${none.took} ms`);
  const late = await fillTimed("University", "Oxford University");
  assert.deepEqual([late.errors, late.value], [[], "Oxford University"]);
});

// Surecomp's careers page (live, 2026-11-09): the application is a Comeet
// frame its widget script draws after load; below it sits a "Keep in
// touch" mailing-list form (form1). The extension filled and sent form1 as
// the application. The page is the saved one (extension/test/fixtures/surecomp.html),
// the frame a local stand-in for Comeet's, and nothing else loads.
const SURECOMP_URL = "https://surecomp.com/careers/co/kfar-saba-israel/7D.476/devops-engineer/all";
const COMEET_SRC = "https://www.comeet.co/careers-api/2.0/company/24.00E/positions/7D.476/apply?token=x";
const SURECOMP = fs.readFileSync(path.resolve("extension/test/fixtures/surecomp.html"), "utf8");
const COMEET_FRAME = `<!doctype html><meta charset="utf-8"><title>Job Application form</title><form name="applyForm" novalidate>
  <label for="fn">First name *</label><input id="fn" name="firstName" required>
  <label for="ln">Last name *</label><input id="ln" name="lastName" required>
  <label for="em">Email *</label><input id="em" type="email" name="email" required>
  <label for="ph">Phone *</label><input id="ph" type="tel" name="phone" required>
  <div><span>Resume *</span><button type="button">Attach</button><input type="file" name="resume" style="display:none"></div>
  <div><span>Cover letter</span><button type="button">Attach</button><input type="file" name="coverLetter" style="display:none"></div>
  <label for="pf">Portfolio</label><input id="pf" name="portfolio">
  <label for="pn">Personal note</label><textarea id="pn" name="personalNote"></textarea>
  <button type="submit">SUBMIT APPLICATION</button></form>`;
// As Comeet's widget does it: the frame comes ms after load, small, then grows to its form.
const comeetWidget = (ms) => `<script>setTimeout(() => {
  const f = document.createElement("iframe"); f.className = "comeet-iframe"; f.src = "${COMEET_SRC}"; f.style.cssText = "border:none;width:100%;height:100px";
  document.querySelector('script[type="comeet-applyform"]').after(f); f.onload = () => setTimeout(() => { f.style.height = "900px"; }, 300); }, ${ms});
  document.getElementById("form1").addEventListener("submit", (e) => { e.preventDefault(); window.__sent = true; });
  document.getElementById("math-question").textContent = "6 + 8";</script>`;
async function surecomp(extra = "", body = SURECOMP) {
  await page.unroute("**/*");
  await page.route("**/*", (r) => {
    const u = r.request().url();
    if (u === SURECOMP_URL) return r.fulfill({ contentType: "text/html", body: body.replace("</body>", extra + "</body>") });
    if (u.startsWith("https://www.comeet.co/careers-api/")) return r.fulfill({ contentType: "text/html", body: COMEET_FRAME });
    return r.abort();
  });
  await page.goto(SURECOMP_URL);
  await page.addScriptTag({ path: path.resolve("extension/lib/match.js") });
  await page.addScriptTag({ path: path.resolve("extension/ats/generic.js") });
}
const form1Untouched = () => page.evaluate(() => ({
  marked: document.querySelectorAll("#form1 [data-ooj], #form1[data-ooj-form]").length,
  values: [...document.querySelectorAll("#form1 input:not([type=hidden])")].filter((e) => (e.type === "checkbox" ? e.checked : e.value)).length,
  sent: window.__sent || false,
}));

await check("Surecomp: the late Comeet frame is the form, never the Keep in touch mailing list", async () => {
  await surecomp(comeetWidget(1500));
  const r = await page.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    return { read: await g.read(), here: g.formHere(), info: g.submitInfo() };
  });
  assert.deepEqual(r.read, { openUrl: COMEET_SRC, frame: true });
  assert.deepEqual(r.here, { score: 0 });
  assert.equal(r.info, null);
  assert.deepEqual(await form1Untouched(), { marked: 0, values: 0, sent: false });
});

await check("Surecomp: in the Comeet frame, the application is read and may be sent", async () => {
  await surecomp(comeetWidget(0));
  let frame = null;
  for (let i = 0; i < 50 && !frame; i++) {
    frame = page.frames().find((x) => x.url().startsWith("https://www.comeet.co/"));
    if (!frame) await page.waitForTimeout(100);
  }
  await frame.waitForLoadState();
  await frame.addScriptTag({ path: path.resolve("extension/lib/match.js") });
  await frame.addScriptTag({ path: path.resolve("extension/ats/generic.js") });
  const r = await frame.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    const { fields, evidence } = await g.read();
    return { labels: fields.map((f) => f.label), evidence, info: g.submitInfo() };
  });
  assert.deepEqual(r.labels, ["First name", "Last name", "Email", "Phone", "Resume", "Cover letter", "Portfolio", "Personal note"]);
  assert.equal(r.evidence.application, true);
  assert.equal(r.evidence.cv, true);
  assert.deepEqual([r.info.text, r.info.application], ["SUBMIT APPLICATION", true]);
});

await check("Surecomp with no Comeet frame: no application form, the mailing list left alone", async () => {
  await surecomp(comeetWidget(60000));
  const r = await page.evaluate(async () => {
    const g = globalThis.oojAts.generic;
    return { read: await g.read(), evidence: g.evidence(document.getElementById("form1")) };
  });
  assert.deepEqual(r.read, { error: "No application form on this page." });
  assert.equal(r.evidence.application, false);
  assert.equal(r.evidence.unrelated, true);
  assert.deepEqual(await form1Untouched(), { marked: 0, values: 0, sent: false });
});

await check("a form with nothing either way doesn't win over an ATS frame that comes late", async () => {
  await surecomp(comeetWidget(2000), `<!doctype html><title>Engineer</title><h1>Engineer</h1>
    <form id="form1"><label>Full name <input name="a"></label><label>Email <input type="email" name="b"></label>
    <label>Phone <input type="tel" name="c"></label><span id="math-question"></span><button>Submit</button></form>
    <div class="comeet-apply"><script type="comeet-applyform" data-position-uid="7D.476"></script></div></body>`);
  assert.deepEqual(await page.evaluate(() => globalThis.oojAts.generic.read()), { openUrl: COMEET_SRC, frame: true });
});

await page.unroute("**/*");

// The gate behind every send (background.js): only a form that looks
// like an application says application: true.
for (const [name, html, want] of [
  ["name, email and phone only", `<form>${FIELDS}<button>Submit</button></form>`, false],
  ["with a resume upload", `<form>${FIELDS}<label>Resume <input type="file" name="resume"></label><button>Submit</button></form>`, true],
  ["with two application questions", `<form>${FIELDS}<label>LinkedIn profile <input name="li"></label><label>Notice period <input name="np"></label><button>Submit</button></form>`, true],
  ["a Hebrew form with a CV", `<form><label>שם מלא <input name="a"></label><label>טלפון <input type="tel" name="b"></label><label>מייל <input type="email" name="c"></label><label>צירוף קורות חיים <input type="file" name="f"></label><button>שליחה</button></form>`, true],
]) {
  await check(`submitInfo application: ${name}`, async () => {
    await load(html);
    await page.evaluate(() => globalThis.oojAts.generic.read());
    assert.equal((await page.evaluate(() => globalThis.oojAts.generic.submitInfo())).application, want);
  });
}

// detect.js on a posting page, with chrome.runtime stubbed: the button
// shows before the form exists, and not on a list of jobs.
async function detectOn(html, at) {
  await serve(html, at);
  await page.evaluate(() => Object.defineProperty(window, "chrome", { value: { runtime: { id: "test", sendMessage: async () => null, onMessage: { addListener() {} } } } }));
  await page.addScriptTag({ path: path.resolve("extension/detect.js") });
  await page.waitForTimeout(1500);
  return page.evaluate(() => !!document.querySelector("[data-ooj-fill]"));
}
await check("posting page with one Apply button (top and bottom): button shown", async () => {
  assert.equal(await detectOn(`<title>Backend Engineer</title><button>Apply for this job</button><h1>Backend Engineer</h1><p>About the role.</p><button>Apply for this job</button>`, "https://fixture.test/jobs/backend-engineer"), true);
});
await check("posting page whose Apply link leads to the form: button shown", async () => {
  assert.equal(await detectOn(`<title>Acme - Backend Engineer</title><h1>Backend Engineer</h1><a href="/careers/acme/123/apply">Apply for this job</a><p>About.</p><a href="/careers/acme/123/apply">Apply for this job</a>`, "https://fixture.test/careers/acme/123"), true);
});
await check("Experis posting with its Hebrew apply button: button shown", async () => {
  assert.equal(await detectOn(EXPERIS, "https://fixture.test/job/244421"), true);
});
await check("jobs list with an Apply link per job: no button", async () => {
  const rows = [1, 2, 3, 4, 5].map((i) => `<li>Engineer ${i} <a href="/jobs/${i}/apply">Apply</a></li>`).join("");
  assert.equal(await detectOn(`<title>Careers at Acme</title><h1>Open positions</h1><ul>${rows}</ul>`, "https://fixture.test/careers"), false);
});
await check("page with only Apply with LinkedIn: no button", async () => {
  assert.equal(await detectOn(`<title>Backend Engineer</title><h1>Backend Engineer</h1><button>Apply with LinkedIn</button>`, "https://fixture.test/jobs/backend-engineer"), false);
});
await check("an article that is not about a job: no button", async () => {
  assert.equal(await detectOn(`<title>How to bake bread</title><h1>Bread</h1><button>Apply</button>`, "https://fixture.test/blog/bread"), false);
});

await browser.close();
console.log(failed ? `${failed} failed` : "all passed");
process.exit(failed ? 1 : 0);
