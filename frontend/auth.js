// Signing in, on its own, so every page can offer it. It used to live in
// app.js, which only the board and the account page load, so the landing
// page's "Sign in" could do nothing but send a reader somewhere else.
// Nothing here touches the DOM: the pages own their own dialogs and say
// where a problem is shown (setAuthErrorSink below).
//
// Loaded before app.js, whose own helpers of the same names were moved
// here whole.

// The API's own prefix. Its own name, not app.js's API_BASE: both files
// are plain scripts sharing one global scope, and two `const API_BASE`
// at top level is a redeclaration error that would take the whole page
// down. Reported live: the landing page's sign-in said "API_BASE is not
// defined", because that constant was only ever declared in app.js,
// which that page does not load.
const AUTH_API_BASE = "/api";

// A query string from an object, the same one app.js keeps for the API.
function authQs(params) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === "" || v === null || v === undefined || v === false) continue;
    p.set(k, v);
  }
  return p.toString();
}

// Where a sign-in problem is shown. Each page sets its own; without one
// a failure still reaches the console rather than vanishing.
let authErrorSink = (msg) => console.error("Sign-in:", msg);
function setAuthErrorSink(fn) { authErrorSink = fn; }

// Auth. Three passwordless sign-in paths, no accounts endpoint on
// this API beyond what a Cognito JWT authorizer will eventually protect
// (/me/alerts). See infra/cognito.tf and github_auth_handler.py for the
// backend half of each of these.

// Our own name, not Cognito's free *.auth.<region>.amazoncognito.com
// one: Google's consent screen shows the reader the host of the
// redirect URI. Must match infra/cognito.tf's user pool domain, and
// changing one without the other takes Google and GitHub sign-in down.
const COGNITO_DOMAIN = "auth.oceanofjobs.com";
const COGNITO_REGION = "il-central-1";
const COGNITO_CLIENT_ID = "5021pv23cp3udp1uaq34tp38mb";
// OAuth client IDs aren't secret, safe to ship in frontend JS same as
// Google's. The paired client secret is NOT here and never should be:
// it lives only in the github-auth Lambda's environment, set from
// var.github_oauth_client_secret (infra/github_auth_lambda.tf), because
// only the server side of the code exchange is allowed to hold it.
const GITHUB_OAUTH_CLIENT_ID = "Ov23lii8kIqDUL9aLhxh";
// True since 2026-09-21: infra/cognito.tf's aws_cognito_identity_provider
// .google exists on the pool and the web client lists it. It was false for
// as long as it did not, because redirecting to Cognito's
// /oauth2/authorize?identity_provider=Google without a provider behind it
// lands on Cognito's own generic "Login option is not available" hosted-UI
// page: confusing, and a full navigation away from this app's own error
// display. If Google is ever removed from the pool, this goes back to
// false rather than the button being left to fail in the open.
const GOOGLE_CONFIGURED = true;
const AUTH_TOKENS_KEY = "iljobs_auth_tokens";
const PKCE_VERIFIER_KEY = "iljobs_pkce_verifier"; // sessionStorage: only needs to survive the redirect round-trip
// The page a Google or GitHub sign-in started on, so it lands back there
// rather than on /board: /apply?connect=1 connects the extension after it.
const RETURN_KEY = "ooj_signin_return";
// On /login, where the reader is headed (its ?next=, which the page fills
// in on load), not /login itself: landing back there only to be sent on
// again showed the page, then the sign-in, then the page (2026-11-24).
function rememberPage() {
  const here = location.pathname === "/login"
    ? new URLSearchParams(location.search).get("next") || "/account"
    : location.pathname + location.search + location.hash;
  sessionStorage.setItem(RETURN_KEY, here);
}
function returnToPage() {
  const to = sessionStorage.getItem(RETURN_KEY);
  sessionStorage.removeItem(RETURN_KEY);
  if (to && to.startsWith("/") && !to.startsWith("//") && !to.startsWith("/\\") && to !== location.pathname + location.search + location.hash) location.replace(to);
  else document.documentElement.style.visibility = "";
}

function getAuthTokens() {
  try {
    return JSON.parse(localStorage.getItem(AUTH_TOKENS_KEY) || "null");
  } catch {
    return null;
  }
}

function setAuthTokens(tokens) {
  localStorage.setItem(AUTH_TOKENS_KEY, JSON.stringify(tokens));
}

// What a page redraws once the tokens change. app.js sets its topbar's
// own renderer; the landing and contact pages set theirs. Without one
// the tokens still clear, which is the part that must not depend on a
// page having registered anything.
let authRenderSink = () => {};
function setAuthRenderSink(fn) { authRenderSink = fn; }
// Called by signin_dialog.js once a sign-in lands, so whichever
// script owns the bar on this page redraws it. Same sink signOut
// uses, from the other direction.
function notifyAuthRender() { authRenderSink(); }

// Local cleanup is the part that must never fail, so it happens first
// and the network call follows without being waited on.
//
// Until 2026-09-22 this only deleted our copy of the tokens. The refresh
// token stayed valid at Cognito for its full thirty days, so signing out
// on a shared machine forgot the session rather than ending it: anyone
// holding that token could still mint fresh access tokens from it.
// /oauth2/revoke kills the refresh token and every access token minted
// from it. It needs enable_token_revocation on the app client, which
// infra/cognito.tf now sets.
function signOut() {
  let refresh = null;
  try {
    const t = JSON.parse(localStorage.getItem(AUTH_TOKENS_KEY) || "null");
    refresh = t && t.refresh_token;
  } catch {}
  localStorage.removeItem(AUTH_TOKENS_KEY);
  forgetLocalReaderData();
  authRenderSink();
  revokeRefreshToken(refresh);
}

// Not awaited, and every failure swallowed. The reader is already signed
// out of this browser by the time this runs; a network error must not
// leave them looking at a page that says otherwise. Cognito answers 200
// to a revoke it cannot honour anyway.
function revokeRefreshToken(refresh) {
  if (!refresh) return;
  const body = new URLSearchParams({ token: refresh, client_id: COGNITO_CLIENT_ID });
  const url = `https://${COGNITO_DOMAIN}/oauth2/revoke`;
  // keepalive, because this often runs a moment before a reload or a
  // redirect and would otherwise be cancelled in flight.
  fetch(url, { method: "POST", keepalive: true,
               headers: { "Content-Type": "application/x-www-form-urlencoded" },
               body: body.toString() })
    .catch(() => {});
}

// Everything this browser holds about the person who was signed in.
// Theme, the geo prompt and panel collapse state stay: those are
// preferences of the device, not of the reader.
function forgetLocalReaderData() {
  // Saved jobs and the cached listing pages are the reader's own. On a
  // shared machine the next person saw what the last one had bookmarked.
  //
  // The cache is a key prefix with the query appended, not one key, so
  // this sweeps rather than deletes by name.
  try {
    localStorage.removeItem("iljobs_starred");
    localStorage.removeItem("iljobs_saved_merged");
    // The next person to sign in here is asked for the terms themselves.
    localStorage.removeItem("ooj_terms_agreed");
    localStorage.removeItem("ooj_consent_pending");
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith("iljobs_jobs_cache")) localStorage.removeItem(key);
    }
  } catch {}
}

// No verification -- this is display-only (the signed-in email in the
// topbar). The one place a token's signature actually has to hold up is
// server-side, when a JWT authorizer validates it on /me/alerts.
function decodeJwtEmail(idToken) {
  try {
    const payload = JSON.parse(atob(idToken.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
    return payload.email || null;
  } catch {
    return null;
  }
}

// The reader's own name, when the provider gave one. Google and GitHub
// both send it; an email sign-in has none, and the caller falls back to
// the address rather than inventing something to call them.
function decodeJwtName(idToken) {
  try {
    const payload = JSON.parse(atob(idToken.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
    return payload.name || payload.given_name || null;
  } catch {
    return null;
  }
}

// The reader's Google photo. Cognito maps Google's picture claim onto
// the user (infra/cognito.tf), so it rides along in the id_token. Email
// and GitHub sign-ins carry no picture claim at all.
function decodeJwtPicture(idToken) {
  try {
    const payload = JSON.parse(atob(idToken.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
    const url = String(payload.picture || "");
    // Nothing here verified the signature, so the claim is treated as
    // hostile input: an https URL or nothing, never a javascript: one.
    return url.startsWith("https://") ? url : null;
  } catch {
    return null;
  }
}

// The round mark in the account menu, used by the board, the landing
// page and the contact page alike. The letter is always in the markup
// and the photo sits on top of it, so a photo that 404s later removes
// itself and the letter underneath shows through with no second render.
function avatarHtml(email, idToken) {
  const letter = String((email || "?").charAt(0) || "?").toUpperCase().replace(/[&<>"']/g, "");
  const url = idToken ? decodeJwtPicture(idToken) : null;
  const img = url
    ? `<img class="hero-avatar-img" src="${url.replace(/[&<>"']/g, encodeURIComponent)}" alt="" width="24" height="24" referrerpolicy="no-referrer" onerror="this.remove()" />`
    : "";
  return `<span class="hero-avatar" aria-hidden="true">${letter}${img}</span>`;
}

async function base64UrlDigest(input) {
  const bytes = new TextEncoder().encode(input);
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return btoa(String.fromCharCode(...new Uint8Array(digest)))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

function randomUrlSafe(len) {
  const bytes = crypto.getRandomValues(new Uint8Array(len));
  return btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

async function startGoogleSignIn() {
  if (!GOOGLE_CONFIGURED) {
    authErrorSink("Google sign-in isn't available yet. Use email instead.");
    return;
  }
  const verifier = randomUrlSafe(64);
  sessionStorage.setItem(PKCE_VERIFIER_KEY, verifier);
  rememberPage();
  const challenge = await base64UrlDigest(verifier);
  // Still /, not /board: it has to match the callback Cognito has
  // registered (infra/cognito.tf). The edge forwards /?code= to /board.
  const redirectUri = `${location.origin}/`;
  const url = `https://${COGNITO_DOMAIN}/oauth2/authorize?${authQs({
    client_id: COGNITO_CLIENT_ID,
    response_type: "code",
    scope: "openid email profile",
    redirect_uri: redirectUri,
    identity_provider: "Google",
    code_challenge: challenge,
    code_challenge_method: "S256",
  })}`;
  location.href = url;
}

function startGithubSignIn() {
  if (!GITHUB_OAUTH_CLIENT_ID) {
    authErrorSink("GitHub sign-in isn't available yet. Use email instead.");
    return;
  }
  const url = `https://github.com/login/oauth/authorize?${authQs({
    client_id: GITHUB_OAUTH_CLIENT_ID,
    redirect_uri: `${location.origin}/api/auth/github/callback`,
    scope: "read:user user:email",
  })}`;
  rememberPage();
  location.href = url;
}

// Cognito's InitiateAuth/RespondToAuthChallenge are deliberately public,
// unsigned operations for a user-pool app client -- callable directly
// from the browser, no backend proxy or AWS SDK needed for this part.
// fetch has no timeout of its own, and a request that never comes back
// is the worst shape a failure can take: every caller awaits it forever
// and nothing in the console says so. Reported live 2026-09-24, as the
// account page with Alerts and Saved jobs both stuck on "Loading...".
function abortAfter(ms) {
  if (AbortSignal.timeout) return AbortSignal.timeout(ms);
  const controller = new AbortController();
  setTimeout(() => controller.abort(), ms);
  return controller.signal;
}

async function cognitoRequest(target, body) {
  const res = await fetch(`https://cognito-idp.${COGNITO_REGION}.amazonaws.com/`, {
    method: "POST",
    signal: abortAfter(10000),
    headers: {
      "Content-Type": "application/x-amz-json-1.1",
      "X-Amz-Target": `AWSCognitoIdentityProviderService.${target}`,
    },
    body: JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok) {
    const err = new Error(data.message || data.__type || `HTTP ${res.status}`);
    err.code = data.__type;
    throw err;
  }
  return data;
}

// What the two email forms (signin_dialog.js, apply/src/account) show when a
// step fails. Never the raw Cognito or HTTP text: "HTTP 500" tells a
// reader nothing they can act on.
const SEND_CODE_FAILED = "Couldn't send a code to that address. Check it and try again.";
function verifyCodeError(err) {
  if (err && err.code === "CodeMismatchException") return "That code isn't right. Check the email and try again.";
  if (err && err.code === "ExpiredCodeException") return "That code has expired. Send a new one.";
  return "Couldn't verify that code. Try again.";
}

let _pendingOtpEmail = null;
let _pendingOtpSession = null;

async function startEmailSignIn(email) {
  // Ensures the Cognito account row exists first -- required because
  // allow_admin_create_user_only=true also blocks Cognito's own public
  // SignUp API, see github_auth_handler.py's module docstring.
  const res = await fetch(`${AUTH_API_BASE}/auth/email/start`, {
    method: "POST",
    signal: abortAfter(20000),
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);

  const init = await cognitoRequest("InitiateAuth", {
    ClientId: COGNITO_CLIENT_ID,
    AuthFlow: "USER_AUTH",
    AuthParameters: { USERNAME: email, PREFERRED_CHALLENGE: "EMAIL_OTP" },
  });
  _pendingOtpEmail = email;
  _pendingOtpSession = init.Session;
}

async function verifyEmailOtp(code) {
  const result = await cognitoRequest("RespondToAuthChallenge", {
    ClientId: COGNITO_CLIENT_ID,
    ChallengeName: "EMAIL_OTP",
    Session: _pendingOtpSession,
    ChallengeResponses: { USERNAME: _pendingOtpEmail, EMAIL_OTP_CODE: code },
  });
  const t = result.AuthenticationResult;
  setAuthTokens({ id_token: t.IdToken, access_token: t.AccessToken, refresh_token: t.RefreshToken });
  if (window.ojCount) window.ojCount("signin");
  _pendingOtpEmail = null;
  _pendingOtpSession = null;
}

async function exchangeGoogleCode(code) {
  const verifier = sessionStorage.getItem(PKCE_VERIFIER_KEY);
  sessionStorage.removeItem(PKCE_VERIFIER_KEY);
  const res = await fetch(`https://${COGNITO_DOMAIN}/oauth2/token`, {
    method: "POST",
    signal: abortAfter(20000),
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: authQs({
      grant_type: "authorization_code",
      client_id: COGNITO_CLIENT_ID,
      code,
      redirect_uri: `${location.origin}/`,
      code_verifier: verifier,
    }),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error_description || data.error || `HTTP ${res.status}`);
  setAuthTokens({ id_token: data.id_token, access_token: data.access_token, refresh_token: data.refresh_token });
  if (window.ojCount) window.ojCount("signin");
}

// What each auth_error the callback can send back actually means, in
// the reader's terms. Anything not listed gets a plain "couldn't log
// you in"; the raw code is in the console (handleAuthRedirect).
const AUTH_ERRORS = {
  github_not_configured: "GitHub sign-in is not set up on this site yet. Google and email both work.",
  github_token_exchange_failed: "GitHub didn't confirm that sign-in. Try again.",
  no_verified_github_email: "Your GitHub account has no verified primary email. Verify one on GitHub, or log in with email.",
  missing_code: "That sign-in link was incomplete. Try again.",
  access_denied: "Sign-in was cancelled.",
};

// Two unrelated redirect shapes land here, both at /board: Google's
// via Cognito's own authorization-code flow (?code=... query param,
// exchanged client-side above; Cognito sends it to /, and the edge
// forwards any /?code= to /board) and GitHub's via github_auth_handler.py's
// own 302 (#id_token=...&access_token=...&refresh_token=... hash
// fragment -- that Lambda already did the full exchange server-side).
async function handleAuthRedirect() {
  const hash = new URLSearchParams(location.hash.slice(1));
  if (hash.get("id_token")) {
    setAuthTokens({
      id_token: hash.get("id_token"),
      access_token: hash.get("access_token"),
      refresh_token: hash.get("refresh_token"),
    });
    if (window.ojCount) window.ojCount("signin");
    history.replaceState(null, "", location.pathname + location.search);
    returnToPage();
    return;
  }
  if (hash.get("auth_error")) {
    const code = hash.get("auth_error");
    console.error("Sign-in failed:", code);
    history.replaceState(null, "", location.pathname + location.search);
    // On screen, not only in the console. A reader who has just been
    // through a provider's consent screen and landed back signed out has
    // earned a sentence about why: without one the board simply looks
    // like it ignored them, which is how GitHub sign-in stayed broken
    // without anyone noticing. Reported live 2026-09-24.
    //
    // Shown on /login, where the other two ways in are: carried over in
    // this tab when the provider sent the reader back somewhere else.
    setTimeout(() => {
      const msg = AUTH_ERRORS[code] || "Couldn't log you in. Try again.";
      if (location.pathname === "/login") return authErrorSink(msg);
      sessionStorage.setItem("ooj_auth_error", msg);
      if (window.openSignIn) window.openSignIn();
    }, 0);
    return;
  }

  const params = new URLSearchParams(location.search);
  const code = params.get("code");
  if (code) {
    history.replaceState(null, "", location.pathname); // strip ?code= before the async exchange, not after -- a reload mid-flight must not resubmit a single-use code
    try {
      await exchangeGoogleCode(code);
      returnToPage();
    } catch (err) {
      document.documentElement.style.visibility = "";
      console.error("Google sign-in failed:", err);
    }
  }
}

// The terms and privacy policy version members agree to (api/consent.py
// VERSION), what the sign-in window remembers once this browser agreed,
// and the choices it hands to the first page that loads signed in.
const CONSENT_VERSION = "2026-10-25";
const CONSENT_AGREED_KEY = "ooj_terms_agreed";
const CONSENT_PENDING_KEY = "ooj_consent_pending";

function consentAgreedHere() {
  try { return localStorage.getItem(CONSENT_AGREED_KEY) === CONSENT_VERSION; } catch { return false; }
}
function rememberConsent(newsletter) {
  try { localStorage.setItem(CONSENT_PENDING_KEY, JSON.stringify({ version: CONSENT_VERSION, newsletter: !!newsletter })); } catch {}
}
// After sign-in: the choices from the sign-in window go to the account.
// Resolves to the server's state, or null when it is already known to be
// agreed.
async function syncConsent() {
  let pending = null;
  try { pending = JSON.parse(localStorage.getItem(CONSENT_PENDING_KEY) || "null"); } catch {}
  if (pending && pending.version === CONSENT_VERSION) {
    const state = await authedFetch("/me/consent", { method: "POST", body: JSON.stringify({ newsletter: pending.newsletter, via: "signin" }) });
    try { localStorage.removeItem(CONSENT_PENDING_KEY); localStorage.setItem(CONSENT_AGREED_KEY, CONSENT_VERSION); } catch {}
    return state;
  }
  if (consentAgreedHere()) return null;
  const state = await authedFetch("/me/consent");
  if (state.agreed) try { localStorage.setItem(CONSENT_AGREED_KEY, CONSENT_VERSION); } catch {}
  return state;
}

// A signed-in request to /api, refreshing the id_token first when it is
// about to expire. Used by the board (app.js) and the header (hero_account.js).
async function ensureFreshTokens() {
  const tokens = getAuthTokens();
  if (!tokens) return null;
  const payload = JSON.parse(atob(tokens.id_token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
  if (payload.exp * 1000 - Date.now() > 60_000) return tokens; // still good for at least another minute
  try {
    const result = await cognitoRequest("InitiateAuth", {
      ClientId: COGNITO_CLIENT_ID,
      AuthFlow: "REFRESH_TOKEN_AUTH",
      AuthParameters: { REFRESH_TOKEN: tokens.refresh_token },
    });
    const t = result.AuthenticationResult;
    const refreshed = { id_token: t.IdToken, access_token: t.AccessToken, refresh_token: tokens.refresh_token };
    setAuthTokens(refreshed);
    return refreshed;
  } catch (err) {
    // Only a refresh token Cognito refuses is a dead session, and the
    // reader has to sign in again. Anything else (a timeout, a dropped
    // connection, a throttle, a Cognito 5xx, a full localStorage) is not,
    // and signing out would revoke a session that was still good. Fail
    // this one request instead and leave the tokens where they are.
    if (!String((err && err.code) || "").endsWith("NotAuthorizedException")) {
      throw new Error("Could not reach the sign-in service");
    }
    signOut();
    return null;
  }
}

async function authedFetch(path, options = {}) {
  const tokens = await ensureFreshTokens();
  if (!tokens) throw new Error("Signed out");
  const res = await fetch(`${AUTH_API_BASE}${path}`, {
    ...options,
    // Same reason as the refresh above. 20s is far longer than any of
    // these routes takes (they are one DynamoDB query) and still finite.
    signal: options.signal || abortAfter(20000),
    headers: { "Content-Type": "application/json", ...(options.headers || {}), Authorization: `Bearer ${tokens.id_token}` },
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw Object.assign(new Error(body.error || `HTTP ${res.status}`), { status: res.status });
  }
  return res.status === 204 ? null : res.json();
}
