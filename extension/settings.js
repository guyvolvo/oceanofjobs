// The settings view: where the CV (a file, or a share link the background
// downloads), the Workday password and the own AI key
// are saved (this computer or the account), the fill button's reach, and
// the account. Drawn in the popup (popup.html) and, when a file picker
// would close the popup, in a tab (options.html). background.js keeps the
// values (storageState, setStorageMode, saveCv, saveCvLink, saveSecrets).
(function () {
  const PROVIDERS = globalThis.oojProviders;
  const MAX_CV = 5 * 1024 * 1024;
  const CV_TYPES = { pdf: 'application/pdf', docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' };
  const ALL_SITES = { origins: ['https://*/*'] };
  const send = (msg) => chrome.runtime.sendMessage(msg);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const kb = (n) => (n >= 1024 * 1024 ? `${(n / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);
  const day = (iso) => (iso ? new Date(iso).toLocaleDateString(undefined, { day: 'numeric', month: 'short' }) : '');
  const at = (iso) => (iso ? new Date(iso).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '');
  // Workday's usual rules: 8 or more characters with a lower and an upper
  // case letter, a number and a symbol.
  const workdayOk = (p) => p.length >= 8 && /[a-z]/.test(p) && /[A-Z]/.test(p) && /\d/.test(p) && /[^A-Za-z0-9]/.test(p);
  // The popup closes when a file picker takes focus, except on Windows;
  // elsewhere the picker opens in the tab version of this view.
  const pickerClosesPopup = () => !/win/i.test((navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || '');
  const ICONS = {
    back: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg>',
    up: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 15V4M7.5 8.5L12 4l4.5 4.5M4 15v4a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-4"/></svg>',
    chev: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 6l6 6-6 6"/></svg>',
  };

  function mount(root, { inPopup = false, onBack = null } = {}) {
    let st = null;
    let confirming = null; // 'account' | 'local' while the mode change waits for a yes
    let cvPick = null; // 'file' | 'link' once clicked; until then the saved choice
    const cvUse = () => cvPick || (st.cvLink && st.cvLink.mode) || 'file';

    root.innerHTML = `
      ${inPopup ? `<div class="p-head"><button type="button" class="icon-btn" id="s-back" aria-label="Back">${ICONS.back}</button>Settings</div>` : ''}
      <section class="p-sec" aria-labelledby="s-mode-h">
        <h3 id="s-mode-h">Save my settings to</h3>
        <div class="seg" role="radiogroup" aria-labelledby="s-mode-h">
          <button type="button" role="radio" data-mode="local">Local storage</button>
          <button type="button" role="radio" data-mode="account">Cloud storage</button>
        </div>
        <p class="note" id="s-mode-note"></p>
        <div class="confirm" id="s-confirm" hidden></div>
      </section>
      <section class="p-sec" aria-labelledby="s-cv-h">
        <h3 id="s-cv-h">Resume</h3>
        <div class="seg cv-use" role="radiogroup" aria-labelledby="s-cv-h">
          <button type="button" role="radio" data-cv="file">Upload a file</button>
          <button type="button" role="radio" data-cv="link">Link</button>
        </div>
        <div id="s-cv"></div>
        <div id="s-link-box" hidden>
          <input class="input link" type="url" id="s-link" spellcheck="false" autocomplete="off" placeholder="https://drive.google.com/file/d/..." aria-label="Resume link">
          <div class="row"><button type="button" class="btn sm primary" id="s-link-save">Save</button></div>
        </div>
        <input type="file" id="s-cv-file" accept=".pdf,.docx,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document" hidden>
        <p class="note" id="s-cv-msg" role="status"></p>
      </section>
      <section class="p-sec" aria-labelledby="s-wd-h">
        <h3 id="s-wd-h">Workday password</h3>
        <p class="note">Signs you in on Workday sites. Leave it empty to have one made for you.</p>
        <div class="pw"><input class="input" type="password" id="s-wd" autocomplete="new-password" spellcheck="false" aria-labelledby="s-wd-h"><button type="button" id="s-wd-show">Show</button></div>
        <div class="row"><button type="button" class="btn sm primary" id="s-wd-save">Save</button><button type="button" class="btn sm" id="s-wd-gen">Generate</button></div>
        <p class="note" id="s-wd-msg" role="status"></p>
      </section>
      <section class="p-sec">
        <details id="s-ai">
          <summary class="disc"><span>Your own AI key</span><span id="s-ai-sum" class="muted"></span></summary>
          <label class="field" for="s-ai-provider">Provider<select class="input" id="s-ai-provider"><option value="">None</option></select></label>
          <label class="field" for="s-ai-key">API key<input class="input" type="password" id="s-ai-key" autocomplete="off" spellcheck="false"></label>
          <label class="field" for="s-ai-model">Model<input class="input" type="text" id="s-ai-model" spellcheck="false" placeholder="Model name"></label>
          <label class="switch"><input type="checkbox" role="switch" id="s-ai-first"><i aria-hidden="true"></i><span>Use my key instead of my plan's AI answers</span></label>
          <p class="note">When off, your key is used after your plan's monthly AI answers run out. Full automatic always uses your plan's AI answers.</p>
          <div class="row"><button type="button" class="btn sm primary" id="s-ai-save">Save</button></div>
          <p class="note" id="s-ai-msg" role="status"></p>
        </details>
      </section>
      <section class="p-sec">
        <label class="switch"><input type="checkbox" role="switch" id="s-all"><i aria-hidden="true"></i><span>Show the Fill button on every careers page</span></label>
        <p class="note" id="s-all-msg" role="status"></p>
      </section>
      <section class="p-sec" aria-labelledby="s-acct-h">
        <h3 id="s-acct-h">Account</h3>
        <div class="row between"><span class="note" id="s-acct"></span><button type="button" class="btn sm" id="s-disconnect">Disconnect</button></div>
      </section>`;
    const $ = (id) => root.querySelector('#' + id);
    for (const [value, p] of Object.entries(PROVIDERS)) $('s-ai-provider').add(new Option(p.label, value));
    if (inPopup) $('s-back').addEventListener('click', () => onBack && onBack());
    const say = (id, text, bad = false) => { const el = $(id); el.textContent = text; el.classList.toggle('error', bad); };

    function paint() {
      const account = st.mode === 'account';
      for (const b of root.querySelectorAll('.seg button[data-mode]')) {
        const on = b.dataset.mode === st.mode;
        b.setAttribute('aria-checked', String(on));
        b.classList.toggle('on', on);
        b.disabled = b.dataset.mode === 'account' && !account && (!st.connected || !st.ready);
      }
      $('s-mode-note').textContent = !st.connected ? 'Connect your account to use cloud storage.'
        : !st.ready && !account ? "Cloud storage isn't available yet."
          : account ? 'Saved to your account, encrypted.'
            : 'Saved only on this computer.';
      const c = $('s-confirm');
      c.hidden = !confirming && !st.other;
      if (!confirming && st.other) {
        c.innerHTML = `<b>A different account is connected</b>
          <p class="note">Your resume, Workday password and AI key here belong to another Ocean of Jobs account. They stay on this computer until you choose.</p>
          <div class="row"><button type="button" class="btn sm primary" id="s-adopt">Use them with this account</button></div>`;
        c.querySelector('#s-adopt').addEventListener('click', async (e) => {
          e.target.disabled = true;
          const r = await send({ type: 'storageAdopt' });
          if (r && !r.error) st = r;
          paint();
          if (r && r.error) say('s-mode-note', r.error, true);
        });
      } else if (confirming === 'account') {
        c.innerHTML = `<b>Save your settings to cloud storage?</b>
          <label class="check"><input type="checkbox" id="s-agree"> <span>I agree to the <a href="https://oceanofjobs.com/privacy" target="_blank" rel="noopener">Privacy Policy</a>. My resume, Workday password and AI key are saved to my account, encrypted.</span></label>
          <div class="row"><button type="button" class="btn sm primary" id="s-yes" disabled>Save to cloud storage</button><button type="button" class="btn sm" id="s-no">Cancel</button></div>`;
        c.querySelector('#s-agree').addEventListener('change', (e) => { c.querySelector('#s-yes').disabled = !e.target.checked; });
      } else if (confirming === 'local') {
        c.innerHTML = `<b>Switch to local storage?</b>
          <p class="note">Your resume, Workday password and AI key are deleted from your account.</p>
          <div class="row"><button type="button" class="btn sm primary" id="s-yes">Delete from my account</button><button type="button" class="btn sm" id="s-no">Cancel</button></div>`;
      }
      if (confirming) {
        c.querySelector('#s-no').addEventListener('click', () => { confirming = null; paint(); });
        c.querySelector('#s-yes').addEventListener('click', () => changeMode(confirming));
      }

      const use = cvUse();
      for (const b of root.querySelectorAll('.seg button[data-cv]')) {
        b.setAttribute('aria-checked', String(b.dataset.cv === use));
        b.classList.toggle('on', b.dataset.cv === use);
      }
      $('s-link-box').hidden = use !== 'link';
      const link = st.cvLink;
      if (use === 'link') {
        // The link's file, once one was downloaded; the upload stays put until then.
        const cv = link && link.mode === 'link' ? st.cv : null;
        $('s-cv').innerHTML = (cv ? `
          <div class="file"><span class="doc">${cv.type === CV_TYPES.pdf ? 'PDF' : 'DOCX'}</span>
            <span class="meta"><b title="${esc(cv.name)}">${esc(cv.name)}</b><span>${kb(cv.size)}, downloaded ${at(link.fetchedAt)}</span></span></div>` : '')
          + (cv && link.error ? `<p class="note error cv-err">${esc(link.error)}</p>` : '');
        $('s-cv').hidden = !cv;
      } else {
        $('s-cv').hidden = false;
        paintFile();
      }

      $('s-ai-sum').innerHTML = (st.ai ? esc((PROVIDERS[st.ai.provider] || {}).label || st.ai.provider) : 'Not added') + ICONS.chev;
      $('s-acct').textContent = st.connected ? 'Connected.' : 'Not connected.';
      $('s-disconnect').disabled = !st.connected;
    }

    function paintFile() {
      const cv = st.cvLink && st.cvLink.mode === 'link' ? null : st.cv;
      const pick = `<button type="button" class="btn sm" id="s-cv-pick">${ICONS.up}${cv ? 'Replace' : 'Choose a file'}</button>`;
      $('s-cv').innerHTML = cv ? `
        <div class="file"><span class="doc">${cv.type === CV_TYPES.pdf ? 'PDF' : 'DOCX'}</span>
          <span class="meta"><b title="${esc(cv.name)}">${esc(cv.name)}</b><span>${[kb(cv.size), cv.savedAt ? `added ${day(cv.savedAt)}` : ''].filter(Boolean).join(', ')}</span></span></div>
        <div class="row">${pick}<button type="button" class="btn sm" id="s-cv-remove">Remove</button></div>`
        : `<div class="banner"><b>Add your resume to start applying</b><p class="note">PDF or DOCX, up to 5 MB.</p><div class="row">${pick}</div></div>`;
      $('s-cv-pick').addEventListener('click', pickCv);
      if (cv) $('s-cv-remove').addEventListener('click', removeCv);
    }

    async function refresh(sync) {
      const next = await send({ type: sync ? 'storageSync' : 'storageState' });
      if (next && !next.error) st = next;
      paint();
    }

    async function changeMode(mode) {
      const yes = $('s-confirm').querySelector('#s-yes');
      if (yes) yes.disabled = true;
      const r = await send({ type: 'storageMode', mode, consent: mode === 'account' });
      confirming = null;
      if (r && r.error) { paint(); say('s-mode-note', r.error, true); return; }
      st = r;
      paint();
    }
    root.querySelectorAll('.seg button[data-mode]').forEach((b) => b.addEventListener('click', () => {
      if (b.dataset.mode === st.mode || b.disabled) return;
      confirming = b.dataset.mode;
      paint();
    }));

    function pickCv() {
      if (inPopup && pickerClosesPopup()) {
        chrome.runtime.openOptionsPage();
        window.close();
        return;
      }
      $('s-cv-file').click();
    }
    $('s-cv-file').addEventListener('change', async () => {
      const file = $('s-cv-file').files[0];
      $('s-cv-file').value = '';
      if (!file) return;
      const ext = file.name.split('.').pop().toLowerCase();
      if (!CV_TYPES[ext]) return say('s-cv-msg', 'Choose a PDF or DOCX file.', true);
      if (file.size > MAX_CV) return say('s-cv-msg', 'This file is larger than 5 MB.', true);
      say('s-cv-msg', 'Saving…');
      const bytes = new Uint8Array(await file.arrayBuffer());
      let bin = '';
      for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
      const r = await send({ type: 'storageCv', cv: { name: file.name, type: CV_TYPES[ext], size: file.size, data: btoa(bin) } });
      if (r && r.error) return say('s-cv-msg', r.error, true);
      st = r;
      paint();
      say('s-cv-msg', st.mode === 'account' ? 'Resume saved to your account.' : 'Resume saved.');
    });
    async function removeCv() {
      const r = await send({ type: 'storageCv', cv: null });
      if (r && r.error) return say('s-cv-msg', r.error, true);
      st = r;
      paint();
      say('s-cv-msg', 'Resume removed.');
    }

    // Both stay saved: the uploaded file while the link is used, and the
    // link while the file is. Picking Link again downloads the file again.
    root.querySelectorAll('.seg button[data-cv]').forEach((b) => b.addEventListener('click', async () => {
      if (b.dataset.cv === cvUse()) return;
      cvPick = b.dataset.cv;
      paint();
      say('s-cv-msg', '');
      const link = st.cvLink;
      if (cvPick === 'link' && link && link.mode === 'file') return saveLink(link.url);
      if (cvPick === 'file' && link && link.mode === 'link') {
        const r = await send({ type: 'storageCvFile' });
        if (r && r.error) return say('s-cv-msg', r.error, true);
        st = r;
        paint();
        say('s-cv-msg', st.cv ? `Using ${st.cv.name}.` : '');
      }
    }));
    async function saveLink(url) {
      if (!url && !st.cvLink) return say('s-cv-msg', 'Paste the link to your resume.', true);
      if (!url) {
        const r = await send({ type: 'storageCvLink', url: null });
        if (r && r.error) return say('s-cv-msg', r.error, true);
        st = r;
        paint();
        return say('s-cv-msg', 'Your resume link was removed.');
      }
      if (!globalThis.oojCvLink.direct(url)) return say('s-cv-msg', 'Paste a link that starts with https://.', true);
      // Asked here, on a click, because Chrome only grants host access from a user gesture.
      const granted = await chrome.permissions.request({ origins: globalThis.oojCvLink.origins(url) }).catch(() => false);
      if (!granted) return say('s-cv-msg', 'Not saved. Click Save and allow access.', true);
      say('s-cv-msg', 'Downloading…');
      const r = await send({ type: 'storageCvLink', url });
      if (r && r.error) return say('s-cv-msg', r.error, true);
      st = r;
      paint();
      say('s-cv-msg', st.mode === 'account' ? 'Resume saved to your account.' : 'Resume saved.');
    }
    $('s-link-save').addEventListener('click', () => saveLink($('s-link').value.trim()));

    $('s-wd-show').addEventListener('click', () => {
      const shown = $('s-wd').type === 'text';
      $('s-wd').type = shown ? 'password' : 'text';
      $('s-wd-show').textContent = shown ? 'Show' : 'Hide';
    });
    $('s-wd-gen').addEventListener('click', () => {
      $('s-wd').value = globalThis.oojAts.workday.newPassword();
      $('s-wd').type = 'text';
      $('s-wd-show').textContent = 'Hide';
      say('s-wd-msg', 'Save this password somewhere safe, then click Save.');
    });
    $('s-wd-save').addEventListener('click', async () => {
      const pw = $('s-wd').value;
      if (pw && !workdayOk(pw)) return say('s-wd-msg', 'Use at least 8 characters, including uppercase and lowercase letters, a number, and a symbol.', true);
      const r = await send({ type: 'storageSecrets', change: { workday: pw || null } });
      if (r && r.error) return say('s-wd-msg', r.error, true);
      st = r;
      $('s-wd').type = 'password';
      $('s-wd-show').textContent = 'Show';
      say('s-wd-msg', pw ? 'Saved.' : 'Your Workday password was removed.');
    });

    $('s-ai-provider').addEventListener('change', () => {
      const p = PROVIDERS[$('s-ai-provider').value];
      $('s-ai-model').value = (p && p.model) || '';
    });
    $('s-ai-save').addEventListener('click', async () => {
      const provider = $('s-ai-provider').value;
      const key = $('s-ai-key').value.trim();
      if (!provider) {
        const r = await send({ type: 'storageSecrets', change: { ai: null } });
        if (r && r.error) return say('s-ai-msg', r.error, true);
        st = r;
        $('s-ai-key').value = $('s-ai-model').value = '';
        paint();
        return say('s-ai-msg', 'Your AI key was removed.');
      }
      if (!key) return say('s-ai-msg', 'Enter your API key.', true);
      const model = $('s-ai-model').value.trim() || PROVIDERS[provider].model;
      if (!model) return say('s-ai-msg', 'Enter a model name.', true);
      // Asked here, on a click, because Chrome only grants host access from a user gesture.
      const granted = await chrome.permissions.request({ origins: [PROVIDERS[provider].origin] });
      if (!granted) return say('s-ai-msg', 'Not saved. Click Save and allow access.', true);
      const r = await send({ type: 'storageSecrets', change: { ai: { provider, key, model, first: $('s-ai-first').checked } } });
      if (r && r.error) return say('s-ai-msg', r.error, true);
      st = r;
      paint();
      say('s-ai-msg', 'Saved.');
    });
    // With a key saved the switch saves itself; without one, Save takes it along.
    $('s-ai-first').addEventListener('change', async () => {
      const first = $('s-ai-first').checked;
      const { ai } = await chrome.storage.local.get('ai');
      if (!ai || !ai.key) return;
      const r = await send({ type: 'storageSecrets', change: { ai: { ...ai, first } } });
      if (r && r.error) {
        $('s-ai-first').checked = !first;
        return say('s-ai-msg', r.error, true);
      }
      st = r;
      say('s-ai-msg', 'Saved.');
    });

    // The background registers or drops the fill button for every site when
    // the permission changes (chrome.permissions.onAdded and onRemoved).
    $('s-all').addEventListener('change', async () => {
      const on = $('s-all').checked;
      const ok = on ? await chrome.permissions.request(ALL_SITES) : await chrome.permissions.remove(ALL_SITES);
      $('s-all').checked = await chrome.permissions.contains(ALL_SITES);
      say('s-all-msg', !ok ? "Chrome couldn't change site access."
        : on ? 'On. Reload a careers page to see the button.' : 'Off. The button shows only on supported hiring sites.');
    });
    chrome.permissions.contains(ALL_SITES).then((on) => { $('s-all').checked = on; });

    $('s-disconnect').addEventListener('click', async () => {
      await chrome.storage.local.remove(['token', 'authError', 'needs']);
      st.connected = false;
      paint();
      $('s-acct').textContent = 'Disconnected.';
    });

    // The saved values, for editing: the password and key stay hidden until
    // asked for. Read again after the account's copy comes down.
    const fillInputs = () => chrome.storage.local.get(['workday', 'ai', 'cvLink']).then(({ workday, ai, cvLink }) => {
      $('s-link').value = cvLink ? cvLink.url : '';
      $('s-wd').value = workday ? workday.password : '';
      $('s-ai-provider').value = ai ? ai.provider : '';
      $('s-ai-key').value = ai ? ai.key : '';
      $('s-ai-model').value = ai ? ai.model || '' : '';
      $('s-ai-first').checked = !!(ai && ai.first);
    });
    st = { connected: false, mode: 'local', ready: false, cv: null, cvLink: null, workday: false, ai: null };
    paint();
    fillInputs();
    refresh(false).then(() => refresh(true)).then(fillInputs);
  }

  globalThis.oojSettings = { mount };
})();
