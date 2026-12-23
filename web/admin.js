/* ============================================================================
   EIP Telephony Control — console application
   One shared bundle serves two deliberately different experiences:
     administrator (dark control room)  and  customer (light business view).
   Role differences come from body.theme-* plus [data-admin-only] /
   [data-customer-only]; the API contract is identical for both.
   ========================================================================= */
'use strict';

/* ----------------------------------------------------------- 1. Utilities */
const $ = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
const truth = v => ['true','1','yes','on'].includes(String(v).toLowerCase());
const val = id => ($(id)?.value ?? '').trim();
const fmtNum = n => Number(n || 0).toLocaleString('en-US');
const groupBy = (rows, key) => rows.reduce((out, row) => { const k = key(row); (out[k] ??= []).push(row); return out; }, {});

function fmtDate(value, withTime = true) {
  if (!value) return '—';
  const d = new Date(String(value).replace(' ', 'T'));
  if (Number.isNaN(d.valueOf())) return String(value);
  return withTime
    ? d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
    : d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}
function fmtDay(value) {
  if (!value) return '—';
  const d = new Date(String(value).replace(' ', 'T'));
  return Number.isNaN(d.valueOf()) ? String(value) : d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}
function fmtDuration(seconds) {
  const s = Math.max(0, Math.round(Number(seconds || 0)));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}
function money(cents) { return `$${(Number(cents || 0) / 100).toFixed(2)}`; }

let searchTimer;
function debounce(fn, delay = 300) { clearTimeout(searchTimer); searchTimer = setTimeout(fn, delay); }

/* Animated number transitions for statistics. */
function countTo(el, target) {
  if (!el) return;
  const to = Number(target || 0), from = Number(el.dataset.count || 0);
  el.dataset.count = String(to);
  if (from === to || window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
    el.textContent = fmtNum(to);
    return;
  }
  const start = performance.now(), span = 620;
  const step = now => {
    const p = Math.min(1, (now - start) / span);
    el.textContent = fmtNum(Math.round(from + (to - from) * (1 - Math.pow(1 - p, 3))));
    if (p < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

/* --------------------------------------------------------------- 2. State */
let csrf = '';
let emailSettingsDirty = false, emailSettingsBusy = false, profileEmailDirty = false;
let state = {
  extensions: [], phone_numbers: [], providers: [], webhooks: [], webhook_deliveries: [],
  users: [], customers: [], sip_accounts: [], requests: [], activity: [], notifications: [],
  call_routes: [], routing_flows: [], groups: [], api_keys: [], invoices: [],
  email_deliveries: [], settings: {}, email_config: {},
  call_summary: {}, voicemail_summary: {}, is_admin: false,
};
let modalType = '', editing = null, callOffset = 0, recordingOffset = 0;
let currentPage = 'dashboard', workspace = null, wsTab = 'overview';
let flowNodes = [], flowConfigIndex = -1, pendingFulfilRequest = null;

const pageMeta = {
  dashboard: ['Overview', 'Your telephony environment at a glance'],
  users: ['Customers', 'Open a customer to manage everything they own in one place'],
  numbers: ['Numbers', 'Ownership, assignment and outbound caller ID'],
  extensions: ['Extensions', 'Internal destinations grouped by customer'],
  routing: ['Call Routing', 'Number journeys & extension call handling'],
  calls: ['Calls', 'Inbound and outbound activity across extensions'],
  recordings: ['Recordings', 'Search and play secure call audio'],
  voicemails: ['Voicemail', 'Messages organised by mailbox'],
  billing: ['Billing', 'Cycles, next payments and invoice history'],
  webhooks: ['APIs & Webhooks', 'Keys, event endpoints and delivery health'],
  notifications: ['Notifications', 'Assignments, devices, payments and alerts'],
  security: ['Security', 'Protect your account access'],
  requests: ['Requests', 'Approve customer provisioning requests'],
  activity: ['Activity', 'Important platform and customer actions'],
  providers: ['Carrier Providers', 'Platform carrier connections — administrator only'],
  email: ['Email Delivery', 'Voicemail attachments and transcripts'],
  sms: ['SMS', 'Send and review SignalWire text messages'],
  settings: ['Platform Settings', 'Global routing and recording policy'],
};
/* Pages a customer account must never open. Administrator-only resources are
   also stripped from the API payload for customers, so this is defence in depth. */
const CUSTOMER_BLOCKED = ['users', 'providers', 'email', 'settings', 'requests', 'activity'];

/* ------------------------------------------------------------ 3. Transport */
async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.body && !(options.body instanceof FormData)) headers['Content-Type'] = 'application/json';
  if (csrf && options.method && !['GET', 'HEAD'].includes(options.method)) headers['X-CSRF-Token'] = csrf;
  const response = await fetch(path, { ...options, headers });
  let data = {};
  try { data = await response.json(); } catch { /* empty body is valid for deletes */ }
  if (response.status === 401) { location = '/login'; throw Error('Login required'); }
  if (data.csrf_token) csrf = data.csrf_token;
  if (!response.ok) throw Error(data.error || (response.status === 413 ? 'Upload rejected: request too large. For voicemail greetings, update the application and set the reverse proxy upload limit to at least 3 MB.' : `Request failed (${response.status})`));
  return data;
}

/* ------------------------------------------------------------ 4. Feedback */
function notify(message, isError = false) {
  const host = $('toasts');
  if (!host) return;
  const node = document.createElement('div');
  node.className = `toast${isError ? ' error' : ''}`;
  const life = isError ? 5200 : 3200;
  node.style.setProperty('--toast-life', `${life}ms`);
  node.innerHTML = `<span class="glyph">${isError ? '!' : '✓'}</span><span>${esc(message)}</span>`;
  host.appendChild(node);
  setTimeout(() => {
    node.classList.add('leaving');
    node.addEventListener('animationend', () => node.remove(), { once: true });
  }, life);
}

function empty(title, text, glyph = '∅', tone = '', action = '') {
  return `<div class="empty${tone ? ` tone-${tone}` : ''}"><span class="empty-icon">${glyph}</span>
    <b>${esc(title)}</b><span>${esc(text)}</span>${action ? `<div class="empty-action">${action}</div>` : ''}</div>`;
}
/* Empty states offer the action that fills them, reusing existing flows. */
function emptyAction(label, attrs, primary = false) {
  return `<button class="btn ${primary ? 'primary' : 'ghost'} sm" ${attrs}>${label}</button>`;
}
/* Failures get a real state with a way out, not a blank panel. */
function errorState(title, text, action) {
  return `<div class="empty tone-bad"><span class="empty-icon">⚠</span><b>${esc(title)}</b><span>${esc(text)}</span>
    <div class="empty-action"><button class="btn ghost sm" data-retry="${esc(action)}">Try again</button></div></div>`;
}
const RETRY = {
  calls: () => loadCalls(), recordings: () => loadRecordings(),
  voicemails: () => loadVoicemails(), state: () => loadState(),
};
function skeletonPanel(rows = 3) {
  const widths = ['', 'w-60', 'w-80', 'w-40'];
  return `<div class="skeleton-list">${Array.from({ length: rows }, (_, i) => `<div class="skeleton line ${widths[i % widths.length]}"></div>`).join('')}</div>`;
}
/* Mark the panel that owns a list while its request is in flight. */
function setLoading(el, on) {
  el?.closest('.panel')?.classList.toggle('loading', !!on);
}
function skeletonRows(rows = 6) {
  return `<div class="skeleton-list">${Array.from({ length: rows }, (_, i) => `<div class="skeleton" style="height:52px;opacity:${(1 - i * 0.09).toFixed(2)}"></div>`).join('')}</div>`;
}

/* A badge pulses once when its count changes, then stays quiet across polls. */
function setBadge(el, value) {
  if (!el) return;
  const next = String(value);
  const changed = el.dataset.value !== undefined && el.dataset.value !== next;
  el.dataset.value = next;
  el.textContent = next;
  el.hidden = !Number(value);
  if (changed) {
    el.classList.remove('pulse');
    void el.offsetWidth;
    el.classList.add('pulse');
  }
}

/* Sequential entrances: children of these hosts animate in with a short stagger
   (capped, otherwise a 50-row table would still be arriving a second later). */
const STAGGER_HOSTS = [
  'user-list', 'number-list', 'provider-list', 'sip-account-list', 'api-key-list',
  'webhook-list', 'webhook-delivery-list', 'email-delivery-list', 'extension-list',
  'request-list', 'activity-list', 'notification-list',
  'invoice-list', 'subscription-list', 'platform-admin-list', 'recording-list',
  'voicemail-list',
];
function markStagger() {
  STAGGER_HOSTS.forEach(id => {
    const host = $(id);
    if (!host) return;
    [...host.children].forEach((child, index) => child.style.setProperty('--i', String(Math.min(index, 10))));
  });
  document.querySelectorAll('table.data tbody').forEach(body => {
    [...body.rows].forEach((row, index) => row.style.setProperty('--i', String(Math.min(index, 14))));
  });
}
/* Status pill with a leading dot; keeps wording human across both themes. */
const seenStatus = new Map();
/* Passing a stable key lets a status pill pulse the first time it changes after
   a refresh, so approvals, cancellations and finalisations are noticeable. */
function statusPill(value, key) {
  const v = String(value || 'unknown');
  const previous = key ? seenStatus.get(key) : undefined;
  const changed = previous !== undefined && previous !== v;
  if (key) seenStatus.set(key, v);
  return `<span class="status ${esc(v)}${changed ? ' changed' : ''}">${esc(v.replaceAll('_', ' '))}</span>`;
}
function tag(text, tone = '', glyph = '') {
  return `<span class="tag ${tone}">${glyph ? `${glyph} ` : ''}${esc(text)}</span>`;
}
function registration(account) {
  const online = account.registration_status === 'online';
  return `<span class="device ${online ? 'online' : 'offline'}"><i></i>${online ? 'Registered' : 'Offline'}</span>`;
}
function kv(label, value, cls = '') {
  return `<div class="kv-item ${cls}"><small>${esc(label)}</small><strong>${esc(value || '—')}</strong></div>`;
}

/* --------------------------------------------------------- 5. Navigation */
function showPage(name) {
  if (name === 'sipaccounts') name = 'extensions'; // old bookmarks
  if (!pageMeta[name]) name = 'dashboard';
  if (!state.is_admin && CUSTOMER_BLOCKED.includes(name)) name = 'dashboard';
  if (name === 'users' && !state.is_admin) name = 'dashboard';
  currentPage = name;
  // A navigation is the one moment the console is allowed to animate: drop the
  // background-repaint suppression and let the incoming page cascade once.
  endQuiet();
  const incoming = $(`page-${name}`);
  document.querySelectorAll('.page').forEach(p => {
    p.classList.toggle('active', p === incoming);
    p.classList.remove('entering');
  });
  if (incoming) {
    void incoming.offsetWidth; // restart the cascade even when the page was already mounted
    incoming.classList.add('entering');
    clearTimeout(showPage.cascade);
    showPage.cascade = setTimeout(() => incoming.classList.remove('entering'), 700);
  }
  document.querySelectorAll('.nav-item').forEach(b => b.classList.toggle('active', b.dataset.page === name));
  $('page-title').textContent = pageMeta[name][0];
  $('page-subtitle').textContent = pageMeta[name][1];
  history.replaceState(null, '', `#${name}`);
  $('sidebar').classList.remove('open');
  document.querySelector('.content')?.scrollTo?.({ top: 0, behavior: 'auto' });
  window.scrollTo({ top: 0, behavior: 'auto' });
  if (!$('workspace').classList.contains('open')) $('scrim').classList.remove('open');
  if (name === 'routing') { renderScopeBars(); renderFlow(); renderGroups(); }
  if (name === 'calls') loadCalls();
  if (name === 'recordings') loadRecordings();
  if (name === 'voicemails') loadVoicemails();
}

/* ------------------------------------------------------- 5b. Theme switch */
/* Role decides the default skin; the operator's choice wins from then on and
   is remembered per browser. */
const THEME_KEY = 'eip-console-theme';
const ROLE_KEY = 'eip-console-role';
/* Preferences are per role, so an administrator who prefers light does not drag
   customers onto the dark palette (and vice versa) in a shared browser. */
const themeKey = () => `${THEME_KEY}:${state.is_admin ? 'admin' : 'customer'}`;
function currentSkin() {
  try {
    const saved = localStorage.getItem(themeKey());
    if (saved === 'light' || saved === 'dark') return saved;
  } catch { /* private mode: fall back to the role default */ }
  return state.is_admin ? 'dark' : 'light';
}
function applySkin() {
  const skin = currentSkin();
  try {
    // Remembered for the pre-paint boot script, which has no role yet.
    localStorage.setItem(ROLE_KEY, state.is_admin ? 'admin' : 'customer');
    localStorage.setItem(themeKey(), skin);
  } catch { /* ignore */ }
  document.body.classList.toggle('theme-dark', skin === 'dark');
  document.body.classList.toggle('theme-light', skin === 'light');
  const toggle = $('theme-toggle');
  if (toggle) {
    const goingTo = skin === 'dark' ? 'light' : 'dark';
    toggle.setAttribute('aria-pressed', String(skin === 'dark'));
    toggle.setAttribute('title', `Switch to ${goingTo} theme`);
    toggle.setAttribute('aria-label', `Switch to ${goingTo} theme`);
    $('theme-label').textContent = skin === 'dark' ? 'Dark' : 'Light';
    $('theme-glyph').textContent = skin === 'dark' ? '☾' : '☀';
  }
  return skin;
}
function toggleSkin() {
  const next = currentSkin() === 'dark' ? 'light' : 'dark';
  try { localStorage.setItem(themeKey(), next); } catch { /* ignore */ }
  applySkin();
  notify(`${next === 'dark' ? 'Dark' : 'Light'} theme enabled`);
}

/* ------------------------------------------------- 6. Health & analytics */
async function checkHealth() {
  try {
    const response = await fetch('/health');
    const data = await response.json();
    $('health').classList.toggle('bad', !response.ok);
    $('health').querySelector('span').textContent = response.ok ? 'System operational' : (data.error || 'System unavailable');
  } catch {
    $('health').classList.add('bad');
    $('health').querySelector('span').textContent = 'System unavailable';
  }
}

async function loadAnalytics() {
  try {
    const data = await api('/admin/api/analytics');
    $('metric-answer-rate').textContent = `${data.answer_rate}%`;
    $('metric-missed').textContent = fmtNum(data.missed);
    $('metric-duration').textContent = fmtDuration(data.average_duration_seconds);
    $('metric-direction').textContent = `${fmtNum(data.inbound)} / ${fmtNum(data.outbound)}`;
    const max = Math.max(1, ...data.daily.map(d => d.total));
    paint('call-trend', data.daily.map((day, i) => `
      <div class="chart-day" title="${esc(day.date)}: ${day.answered} answered of ${day.total}">
        <i style="height:${Math.max(3, (day.total / max) * 100)}%"></i>
        <b style="height:${Math.max(3, (day.answered / max) * 100)}%"></b>
        ${i % 2 === 0 ? `<small>${esc(String(day.date).slice(5))}</small>` : ''}
      </div>`).join(''));
  } catch {
    paint('call-trend', empty('Analytics unavailable', 'Call metrics will retry automatically.', '◷'));
  }
}

async function loadRecent() {
  const target = state.is_admin ? $('recent-calls') : $('recent-calls-customer');
  if (!target) return;
  try {
    const data = await api('/admin/api/calls?limit=6');
    paint(target, callTable(data.calls));
  } catch (error) { notify(error.message, true); }
}

/* ------------------------------------------------------- 7. Boot & refresh */
/* Background polling must not repaint the console. Every 15s the state payload
   is compared with the previous one; identical payloads skip rendering
   entirely, so nothing flickers, replays an entrance animation or loses focus.
   When something did change, the repaint runs with animations suppressed. */
let stateSignature = '';
function signatureOf(payload) {
  const { csrf_token, ...rest } = payload || {};
  return JSON.stringify(rest);
}
/* Animation is enabled for anything the operator drives from here on. */
function endQuiet() { document.body.classList.remove('updating'); }
/* True while a background refresh is repainting. Loading placeholders belong to
   first paint and to what the operator asked for; a silent refresh keeps the
   content that is already on screen and only swaps in data that changed. */
let quietRender = false;
/* Replace a host's markup only when it actually differs. Rewriting an identical
   table still repaints it, which reads as a flicker on a slow screen. */
function paint(id, html, force = false) {
  const host = typeof id === 'string' ? $(id) : id;
  if (!host) return false;
  if (!force && host.innerHTML === html) return false;
  host.innerHTML = html;
  return true;
}
function quietly(task) {
  document.body.classList.add('updating');
  const prior = quietRender;
  quietRender = true;
  try { return task(); } finally { quietRender = prior; }
  // `updating` is deliberately not removed here: it is cleared by the next
  // navigation (showPage). Removing it right after the repaint would restore the
  // animations on the nodes just rendered and replay the entrance a frame later.
}

async function loadState() {
  const keepWorkspace = workspace?.customer?.id;
  const firstPaint = !stateSignature;
  try {
    const payload = await api('/admin/api/state');
    const signature = signatureOf(payload);
    const changed = signature !== stateSignature;
    stateSignature = signature;
    state = payload;
    normaliseExtensions();
    csrf = state.csrf_token;
    document.body.classList.toggle('admin-theme', !!state.is_admin);
    document.body.classList.toggle('customer-theme', !state.is_admin);
    // The skin is applied before the boot guard is lifted, so the console never
    // paints in the wrong theme first.
    applySkin();
    document.body.classList.remove('theme-loading');
    if (!changed && !firstPaint) { checkHealth(); return; }
    quietly(() => {
      $('who').textContent = state.username;
      $('role').textContent = state.is_admin ? 'Platform administrator' : 'Customer account';
      $('avatar').textContent = (state.username || 'A')[0].toUpperCase();
      document.querySelectorAll('[data-admin-only]').forEach(el => (el.hidden = !state.is_admin));
      document.querySelectorAll('[data-customer-only]').forEach(el => (el.hidden = !!state.is_admin));
      renderAll();
      loadAnalytics();
      loadRecent();
      // Keep the open workspace in step with the new data, without animating it
      // again or stealing the scroll position.
      if (keepWorkspace && $('workspace').classList.contains('open')) return openCustomer(keepWorkspace, wsTab, true);
      return undefined;
    });
    checkHealth();
  } catch (error) { notify(error.message, true); }
}

async function refreshDeviceStatus() {
  try {
    const data = await api('/admin/api/device-status');
    const live = new Map(data.devices.map(d => [d.id, d.registration_status]));
    // Only touch the DOM when a state actually changed: re-rendering on every
    // poll would replay entrance animations while nothing had moved.
    const apply = accounts => (accounts || []).reduce((changed, account) => {
      const next = live.get(account.id);
      if (next === undefined || next === account.registration_status) return changed;
      account.registration_status = next;
      return true;
    }, false);
    const ownChanged = apply(state.sip_accounts);
    // Most phones sign in as the extension itself rather than as a device
    // account, so the same poll carries each extension's own state. It is the
    // honest answer to "is my phone connected?" when a call does not ring.
    const liveExtensions = new Map((data.extensions || []).map(row => [String(row.extension), row.registration_status]));
    const applyExtensions = rows => (rows || []).reduce((changed, row) => {
      const next = liveExtensions.get(String(row.extension));
      if (next === undefined || next === row.registration_status) return changed;
      row.registration_status = next;
      return true;
    }, false);
    const extensionsChanged = applyExtensions(state.extensions);
    // A registration change is worth showing, but it must arrive as a status
    // pill flipping over, not as the whole list rebuilding itself.
    quietly(() => {
      if (ownChanged && currentPage === 'extensions') renderSipAccounts();
      // The extensions page paints rows, the device page paints the customer's
      // extension cards: a registration change has to reach whichever is open.
      if (extensionsChanged) {
        if (currentPage === 'extensions') renderSipAccounts();
        if (currentPage === 'extensions') renderExtensions();
      }
      if (workspace && $('workspace').classList.contains('open')) {
        const changed = apply(workspace.sip_accounts);
        const workspaceExtensionsChanged = applyExtensions(workspace.extensions);
        updateWsDeviceChip();
        syncDeviceChip('#customer-status', state.sip_accounts);
        if ((changed || workspaceExtensionsChanged) && (wsTab === 'extensions' || wsTab === 'overview')) renderWsTab(wsTab);
      } else if (ownChanged) {
        syncDeviceChip('#customer-status', state.sip_accounts);
      }
    });
  } catch { /* health polling already surfaces connectivity problems */ }
}

/* ---------------------------------------------- 7b. Render: system board */
/* What the platform is doing right now. The shell is written once and its
   numbers are then updated in place, so a poll that moves a counter never
   rebuilds the board under the operator's eyes. */
const SYSTEM_TILES = [
  ['calls-now', '☎', 'Calls in progress', 'ringing · connected'],
  ['calls-peak', '⚡', 'Peak at once today', 'most simultaneous'],
  ['calls-today', '◷', 'Calls today', 'of which answered'],
  ['devices-online', '◈', 'Devices registered', 'of total endpoints'],
  ['channels', '⇄', 'Asterisk channels', 'live media paths'],
  ['recordings', '◉', 'Recordings running', 'recorded today'],
];

function renderSystemBoard() {
  const host = $('system-board');
  if (!host || !state.is_admin) return;
  paint('system-board', `
    <div class="board-head">
      <div><span class="live-dot"></span><b>System activity</b><small id="system-updated">Measuring…</small></div>
      <button class="btn ghost sm" id="system-refresh">Refresh</button>
    </div>
    <div class="board-tiles">${SYSTEM_TILES.map(([key, glyph, label, hint]) => `
      <div class="board-tile"><span class="glyph">${glyph}</span>
        <p><small>${esc(label)}</small><b id="system-${key}">—</b><i id="system-${key}-hint">${esc(hint)}</i></p>
      </div>`).join('')}
    </div>
    <div class="board-load">
      <div class="load-row"><span>CPU load</span><div class="load-bar"><i id="system-cpu-bar"></i></div><b id="system-cpu">—</b></div>
      <div class="load-row"><span>Memory</span><div class="load-bar"><i id="system-mem-bar"></i></div><b id="system-mem">—</b></div>
    </div>`, !host.innerHTML);
  $('system-refresh')?.addEventListener('click', () => loadSystem());
}

function updateSystemBoard(data) {
  if (!data) return;
  const put = (id, value) => { const node = $(id); if (node && node.textContent !== String(value)) node.textContent = String(value); };
  const calls = data.calls || {}, host = data.host || {};
  put('system-calls-now', calls.in_progress ?? 0);
  $('system-calls-now-hint').textContent = `${calls.ringing || 0} ringing · ${calls.connected || 0} connected`;
  put('system-calls-peak', calls.peak_today ?? 0);
  put('system-calls-today', calls.today ?? 0);
  $('system-calls-today-hint').textContent = `${calls.answered_today || 0} answered`;
  put('system-devices-online', data.devices?.online ?? 0);
  $('system-devices-online-hint').textContent = `of ${data.devices?.total ?? 0} endpoints`;
  put('system-channels', data.channels?.active ?? 0);
  put('system-recordings', data.recordings?.in_progress ?? 0);
  $('system-recordings-hint').textContent = `${data.recordings?.today || 0} recorded today`;
  const bar = (id, pct) => { const node = $(id); if (node) node.style.width = `${Math.max(2, Math.min(100, pct || 0))}%`; };
  bar('system-cpu-bar', host.load_pct);
  bar('system-mem-bar', host.memory_pct);
  put('system-cpu', `${host.load_1 ?? 0} / ${host.cpu_count || 1} core${(host.cpu_count || 1) === 1 ? '' : 's'}`);
  put('system-mem', `${host.memory_pct || 0}%`);
  put('system-updated', `updated ${new Date().toLocaleTimeString()}`);
}

async function loadSystem() {
  if (!state.is_admin || !$('system-board')) return;
  try {
    updateSystemBoard(await api('/admin/api/system'));
  } catch { /* the health poll already reports connectivity */ }
}

/* ------------------------------------------------------- 8. Render: shell */
let customerNumber = '';
let scopeOwner = null;

/* ------------------------------------------------------ 8. Render: scope */
/* One scope for the whole console, chosen the same way on every page.

   The scope bar at the top of a page holds the same two selects everywhere: the
   customer (administrator only), then the phone number that customer owns.
   Everything below the bar - lists, dropdowns, flows, totals - follows the
   number. A page whose data is account-wide (Integrations) carries no number.

   `scopeOwner` is the customer an administrator is reading; null means every
   customer, offered only on the history pages. `customerNumber` is the number
   chosen on the bar and is always one of the scope's own numbers. */
const scopeAllowedHere = () => !!document.querySelector(`#page-${currentPage} [data-scope-all]`);
const scopeShort = (text, max = 26) => {
  const clean = String(text || '').trim();
  return clean.length > max ? `${clean.slice(0, max - 1)}…` : clean;
};
const numberLabel = x => `${x.number}${x.description ? ` · ${scopeShort(x.description)}` : ''}`;
const numberTitle = x => `${x.number}${x.description ? ` — ${x.description}` : ''}`;
const customerHasWork = id => (state.phone_numbers || []).some(x => Number(x.owner_user_id) === Number(id))
  || (state.extensions || []).some(x => Number(x.owner_user_id) === Number(id));

/* The numbers in scope: the customer's own, or the chosen customer's when an
   administrator reads one customer. */
function scopeNumbers() {
  return (state.phone_numbers || []).filter(x =>
    !state.is_admin || scopeOwner === null || Number(x.owner_user_id) === Number(scopeOwner));
}
function customerNumberList() { return scopeNumbers(); }

/* The number the page is showing, or '' when an administrator reads every
   customer. A number that is not in scope falls back to the primary line. */
function chosenCustomerNumber() {
  if (state.is_admin && scopeOwner === null) return '';
  const numbers = scopeNumbers();
  const wanted = String(customerNumber || '');
  if (numbers.some(x => String(x.number) === wanted)) return wanted;
  return primaryNumberIn(numbers);
}

/* A page that lists calls, recordings or mailboxes needs one line to read: an
   administrator must have a customer, and every reader must have a number. */
const scopeBlocked = () => (state.is_admin ? scopeOwner !== null : true) && !chosenCustomerNumber();
const scopeNoLine = what => empty('No phone number yet', `${what} appear here once a number is assigned.`, '☎');

/* Paint the scope bar on every page, from one state. */
function renderScopeBars() {
  const customers = state.is_admin ? ownerChoices() : [];
  if (state.is_admin) {
    if (scopeOwner !== null && !customers.some(c => c.id === scopeOwner)) scopeOwner = null;
    // A page that cannot read every customer always reads one.
    if (scopeOwner === null && !scopeAllowedHere()) {
      scopeOwner = resolvePickedOwner(null, customerHasWork);
    }
  }
  if (state.is_admin) document.querySelectorAll('.scope-customer-select').forEach(select => {
    const allowAll = !!select.closest('[data-scope-all]');
    select.innerHTML = (allowAll ? '<option value="">All customers</option>' : '')
      + (customers.map(c => `<option value="${c.id}">${esc(c.company_name || c.username)}</option>`).join('')
        || '<option value="">No customers yet</option>');
    select.value = scopeOwner === null ? '' : String(scopeOwner);
  });

  const numbers = scopeNumbers();
  const chosen = chosenCustomerNumber();
  customerNumber = chosen;
  const reading = !(state.is_admin && scopeOwner === null);
  document.querySelectorAll('.customer-number-select').forEach(select => {
    select.disabled = !reading;
    select.innerHTML = reading
      ? (numbers.map(x => `<option value="${esc(x.number)}" title="${esc(numberTitle(x))}">${esc(numberLabel(x))}</option>`).join('')
        || '<option value="">No numbers yet</option>')
      : '<option value="">All numbers</option>';
    select.value = reading ? chosen : '';
  });
}

/* The customer an administrator picked changes the numbers the page offers. */
function applyScopeOwner(value) {
  if (!state.is_admin) return;
  const nextOwner = value === '' || value == null ? null : Number(value);
  if (nextOwner === scopeOwner) { renderScopeBars(); return; }
  if (!allowRoutingNavigation()) { renderScopeBars(); return; }
  scopeOwner = nextOwner;
  routingSearch.number = ''; routingSearch.extension = '';
  const remembered = routingLastTarget.get(`${routingOwner()}:${routingMode}`);
  customerNumber = routingMode === 'number' && remembered ? flowTargetParts(remembered).target : '';
  renderScopeBars();
  refreshScope(remembered);
}
/* The number picked on the bar changes every list below it. */
function applyCustomerNumber(number) {
  const next = String(number || '');
  if (next && !scopeNumbers().some(x => String(x.number) === next)) return;
  if (routingMode === 'number' && next !== chosenCustomerNumber() && !allowRoutingNavigation()) { renderScopeBars(); return; }
  customerNumber = next;
  renderScopeBars();
  refreshScope();
}
/* Re-read everything that follows the scope, once, from one place. */
function refreshScope(preferredFlow) {
  callOffset = 0; recordingOffset = 0;
  renderScopeExtensionSelects();
  renderExtensions(); renderNumbers(); renderSipAccounts(); renderBilling(); renderDeviceNumbers();
  renderApiKeys(); renderWebhooks(); renderDeliveries();
  renderFlow(preferredFlow);
  renderGroups();
  loadCalls(); loadRecordings(); loadVoicemails();
}

function renderAll() {
  const summary = state.call_summary || {};
  countTo($('stat-total'), summary.total);
  countTo($('stat-answered'), summary.answered);
  countTo($('stat-failed'), summary.failed);
  countTo($('stat-recordings'), summary.recordings);
  countTo($('stat-voicemails'), state.voicemail_summary?.new);
  const rate = summary.total ? Math.round((summary.answered / summary.total) * 100) : 0;
  $('answer-rate').textContent = `${rate}% answer rate`;

  const activeNumbers = state.phone_numbers.filter(n => n.active);
  countTo($('dash-customers'), state.customers.filter(c => c.active).length);
  countTo($('dash-numbers'), activeNumbers.length);
  countTo($('dash-sipaccounts'), state.sip_accounts.filter(s => s.active).length);
  countTo($('dash-providers'), state.providers.filter(p => p.active).length);

  const pending = (state.requests || []).filter(r => r.status === 'pending').length;
  setBadge($('request-badge'), pending);
  setBadge($('notification-badge'), (state.notifications || []).filter(n => !n.read_at).length);

  if (!state.is_admin) renderCustomerStatus();
  // Resolve the scope - customer, then number - before any list renders, so the
  // first paint already belongs to the chosen customer and line.
  renderScopeBars();
  renderExtensions();
  renderNumbers();
  renderProviders();
  renderCustomers();
  renderSipAccounts();
  renderRequests();
  renderMyRequests();
  renderActivity();
  renderNotifications();
  renderApiKeys();
  renderWebhooks();
  renderDeliveries();
  renderBilling();
  renderSelects();
  renderSettings();
  renderRecordingSwitch();
  renderServiceAddress();
  renderSystemBoard();
  if (state.is_admin) loadSystem();
  renderEmailSettings();
  renderFlow();

  // Prefer the full number-scoped key. A legacy digits-only profile is usable
  // only when exactly one visible extension carries those digits; never guess.
  const assigned = String(state.assigned_extension || '');
  const shortMatches = assigned && !assigned.includes('@')
    ? state.extensions.filter(x => extensionDigitsOf(x.extension) === assigned) : [];
  const myExtension = assigned.includes('@')
    ? state.extensions.find(x => x.extension === assigned)
    : (shortMatches.length === 1 ? shortMatches[0] : null);
  $('profile-recording-form').hidden = !myExtension;
  $('profile-recording').checked = !!myExtension?.recording_enabled;
  // The platform's switch can veto every device. Say so, instead of leaving a
  // switch that silently does nothing.
  const platformRecording = platformRecordingAllowed();
  $('profile-recording').disabled = !platformRecording;
  $('profile-recording-help').textContent = !platformRecording
    ? 'Recording is switched off for this whole platform by your provider, so no device can record at the moment.'
    : myExtension?.recording_enabled
      ? 'Calls on this extension are recorded. Switch it off to stop recording this device.'
      : 'Recording is off for this extension. Switch it on to record calls on this device.';
  if (!profileEmailDirty) $('profile-email').value = state.email || '';
  markStagger();
}

/* --------------------------------------------------- 9. Render: customers */
function renderCustomers() {
  const query = val('customer-search').toLowerCase();
  const rows = state.customers.filter(c =>
    `${c.company_name} ${c.full_name} ${c.username} ${c.email} ${c.phone}`.toLowerCase().includes(query));
  $('customer-count').textContent = `${rows.length} customer${rows.length === 1 ? '' : 's'}`;
  paint('user-list', rows.map((c, i) => `
    <article class="glass-card card-enter" style="--i:${Math.min(i, 10)}">
      <div class="glass-card-head">
        <span class="ws-glyph">${esc((c.company_name || c.username || 'C')[0].toUpperCase())}</span>
        <div>
          <h3>${esc(c.company_name || c.username)}</h3>
          <p>${esc(c.full_name || c.username)} · ${esc(c.email)}</p>
        </div>
      </div>
      <div class="tags">
        ${c.active ? tag('Active', 'on') : tag('Disabled', 'off')}
        ${tag(`${c.number_count} number${c.number_count === 1 ? '' : 's'}`, '', '☎')}
        ${tag(`${c.sip_count} device${c.sip_count === 1 ? '' : 's'}`, '', '◈')}
        ${tag(`${c.extension_count} ext`, '', '⌁')}
        ${c.payment_status === 'current' ? tag('Paid up', 'on', '▣') : tag('Payment due', 'warn', '▣')}
      </div>
      <div class="ws-card-actions">
        <button class="btn primary sm" data-open-customer="${c.id}">Open workspace</button>
        <button class="btn ghost sm" data-edit-user="${c.id}">Edit details</button>
      </div>
    </article>`).join('') || empty('No customers yet', 'Create a customer, or wait for a public signup.', '◍', '',
      emptyAction('Create customer', 'data-open="user"', true)));

  paint('platform-admin-list', state.users.filter(u => u.role === 'admin').map(u => `
    <div class="row">
      <span class="row-icon">${esc((u.username || 'A')[0].toUpperCase())}</span>
      <div><h3>${esc(u.username)}</h3><p>${esc(u.email)}</p></div>
      <div class="tags">${u.active ? tag('Active', 'on') : tag('Disabled', 'off')}${tag('Administrator', 'violet')}</div>
      <div class="row-actions"><span class="cell-sub">Managed from the platform</span></div>
    </div>`).join('') || empty('No additional administrators', 'The bootstrap administrator remains active.', '⌂'));
  if (currentPage === 'routing') { renderScopeBars(); renderFlow(); renderGroups(); }
  markStagger();
}

/* -------------------------------------------------- 10. Render: extensions */
function extensionName(value) {
  // Records name the exact extension (its key). A payload that only carries the
  // digits is matched the same way - never guessed across numbers.
  const item = state.extensions.find(x => x.extension === value)
    || state.extensions.find(x => extensionDigitsOf(x.extension) === extensionDigitsOf(value)
      && (!extensionNumberOf(value) || x.number === extensionNumberOf(value)));
  return item?.display_name || `Extension ${extensionDigitsOf(value)}`;
}
/* The platform switch, as both consoles receive it. Absent means on, so an older
   payload never silently claims recording is stopped. */
function platformRecordingAllowed() {
  return state.recording_platform_enabled !== false;
}

/* An extension lives on one phone number, and every number carries its own set
   from 101 up - so the page a customer reads is grouped by number, and the same
   digits on two lines are told apart by the line they answer on. */
function renderExtensions() {
  const query = state.is_admin ? val('extension-search').toLowerCase() : '';
  const line = chosenCustomerNumber();
  // One flat list for the number on the bar: no accordion per line, no other
  // line's extensions beside it.
  const rows = state.extensions
    .filter(x => !state.is_admin || scopeOwner === null || Number(x.owner_user_id) === Number(scopeOwner))
    .filter(x => !line || String(x.number) === line)
    .filter(x => `${x.extension} ${x.display_name} ${x.sip_username}`.toLowerCase().includes(query));
  $('extension-count').textContent = `${rows.length} extension${rows.length === 1 ? '' : 's'}`;
  const card = x => `
    <div class="row extension-card">
      <span class="row-icon">${esc(extensionDigitsOf(x.extension))}</span>
      <div class="extension-identity"><span class="number-eyebrow">Extension ${esc(extensionDigitsOf(x.extension))}</span><h3>${esc(x.display_name || `Extension ${extensionDigitsOf(x.extension)}`)}</h3>
        <p>SIP username: ${esc(x.sip_username)} · ${esc(extensionLabel(x.extension))}</p></div>
      <div class="tags extension-tags">
        ${x.active ? tag('Active', 'on') : tag('Disabled', 'off')}
        ${x.recording_enabled
          ? (platformRecordingAllowed() ? tag('Recording on', 'on') : tag('Recording paused', 'warn'))
          : tag('Recording off')}
        ${x.voicemail_enabled ? tag('Voicemail on', 'info') : tag('Voicemail off')}
        ${x.webrtc_enabled ? tag('Browser phone', 'info') : ''}
      </div>
      <div class="row-actions extension-actions">
        ${x.webrtc_enabled ? `<button class="btn primary sm" data-softphone="${esc(x.key || x.extension)}" title="Open this extension in a separate softphone window">Open softphone ↗</button>` : ''}
        <button class="btn ghost sm" data-extension-credentials="${esc(x.key || x.extension)}">Credentials</button>
        <button class="btn ghost sm" data-extension-flow="${x.extension}">Call flow</button>
        <button class="btn ghost sm" data-edit-extension="${esc(x.key || x.extension)}">Edit</button>
        <button class="btn danger sm" data-delete-extension="${x.extension}">Delete</button>
      </div>
    </div>`;
  const none = state.is_admin || line
    ? empty(line ? 'No extensions on this number yet' : 'No extensions yet',
      line ? 'Add an extension to give this number an answering destination.' : 'Create an extension once a number is assigned.', '⌁', '',
      emptyAction('Add extension', 'data-open="extension"', true))
    : scopeNoLine('Extensions');
  paint('extension-list', rows.map(card).join('') || none);
  markStagger();
}


/* ----------------------------------------------------- 11. Render: numbers */
/* Customers an administrator can read, by company name. */
function ownerChoices() {
  return [...(state.customers || [])].sort((left, right) =>
    (left.company_name || left.username).localeCompare(right.company_name || right.username));
}

/* Nothing is chosen until the operator (or the data) picks: the first customer
   with something to show is read, and with none the page is simply empty. */
function resolvePickedOwner(current, rows) {
  const choices = ownerChoices();
  if (!choices.length) return null;
  if (current !== null && choices.some(c => c.id === current)) return current;
  const withRows = choices.find(c => rows(c.id));
  return (withRows || choices[0]).id;
}

function renderNumbers() {
  const query = val('number-search').toLowerCase();
  const owner = state.is_admin ? scopeOwner : null;
  const rows = state.phone_numbers
    .filter(x => !state.is_admin || x.owner_user_id === owner)
    .filter(x => `${x.number} ${x.provider} ${x.description} ${x.inbound_extension}`.toLowerCase().includes(query));
  $('number-count').textContent = `${rows.length} number${rows.length === 1 ? '' : 's'}`;
  paint('number-list', rows.map(x => {
    const owner = state.users.find(u => u.id === x.owner_user_id);
    const sip = state.sip_accounts.find(s => s.phone_number === x.number);
    const onLine = extensionsOnLine(x.number);
    const expiring = x.discontinue_at && x.discontinue_at <= new Date().toISOString().slice(0, 10);
    return `
    <div class="row number-row">
      <span class="row-icon number-icon" aria-hidden="true">☎</span>
      <div class="number-identity"><span class="number-eyebrow">Phone number</span><h3 class="number-title">${esc(x.number)}</h3><p class="number-owner">${esc(owner?.company_name || owner?.username || 'Unassigned number')}</p>${x.description ? `<p class="number-description">${esc(x.description)}</p>` : ''}</div>
      <div class="number-details">
        <p class="number-device">${state.is_admin ? esc(sip?.label || 'No device linked') : 'Managed by EIP'}${onLine.length ? ` · ${esc(onLine.map(row => extensionDigitsOf(row.extension)).join(', '))}` : ''}</p>
        <div class="tags number-tags">
          ${x.active ? tag('Active', 'on') : tag('Disabled', 'off')}
          ${tag(x.inbound_extension ? `Primary extension ${extensionDigitsOf(x.inbound_extension)}` : savedFlowFor('number', x.number) ? 'Shared number flow' : 'Routing not configured', 'info')}
          ${onLine.length ? tag(`${onLine.length} extension${onLine.length === 1 ? '' : 's'} on this number`, 'violet') : ''}
          ${tag(`${money(x.monthly_price_cents ?? 500)}/month`)}
          ${x.default_outbound ? tag('Default caller ID', 'violet') : ''}
          ${x.discontinue_at ? tag(`Ends ${fmtDay(x.discontinue_at)}`, expiring ? 'off' : 'warn') : ''}
        </div>
      </div>
      <div class="row-actions number-actions">
        ${x.owner_user_id
          ? `<button class="btn ghost sm" data-number-flow="${esc(x.number)}">Number flow</button>`
          : ''}
        ${(x.owner_user_id !== null && x.owner_user_id !== undefined)
          ? `<button class="btn ghost sm" data-add-extension="${esc(x.number)}">Add extension</button>`
          : ''}
        ${state.is_admin
          ? `<button class="btn ghost sm" data-edit-number="${x.id}">Manage</button><button class="btn danger sm" data-delete-number="${x.id}">Delete</button>`
          : (x.active && !x.default_outbound && x.inbound_extension
              ? `<button class="btn primary sm" data-default-number="${x.id}">Use for outbound</button>`
              : (x.active && !x.default_outbound
                ? '<span class="cell-sub">Assign an extension to set the caller ID</span>'
                : ''))}
      </div>
    </div>`;
  }).join('') || empty('No phone numbers', state.is_admin ? 'Assign a number from a customer workspace.' : 'Request a number to get started.', '☎', '',
      state.is_admin ? emptyAction('Assign a number', 'data-open="number"', true) : emptyAction('Request a number', 'data-open="request"', true)));
  markStagger();
}

/* --------------------------------------------------- 12. Render: providers */
function renderProviders() {
  paint('provider-list', state.providers.map(x => `
    <div class="row">
      <span class="row-icon">⇄</span>
      <div><h3>${esc(x.name)}</h3><p>${esc(x.server)}:${esc(x.port)} · ${esc(String(x.transport).toUpperCase())}</p></div>
      <div>
        <p style="font-size:12px;color:var(--text-2)">Gateway user: ${esc(x.username)}</p>
        <div class="tags" style="margin-top:7px">
          ${tag(x.codecs)}${x.allowed_ips ? tag(x.allowed_ips, 'violet') : tag('identify by hostname', 'violet')}
          ${x.active ? tag('Active', 'on') : tag('Disabled', 'off')}
        </div>
      </div>
      <div class="row-actions">
        <button class="btn ghost sm" data-edit-provider="${x.id}">Edit</button>
        <button class="btn danger sm" data-delete-provider="${x.id}">Delete</button>
      </div>
    </div>`).join('') || empty('No SIP providers', 'Add a carrier before assigning phone numbers.', '⇄', '',
      emptyAction('Add provider', 'data-open="provider"', true)));
  markStagger();
}

/* ------------------------------------------------ 13. Render: SIP accounts */
/* The customer's own page answers one question: which number, and which devices
   answer it. The platform generates the first extension with the first number,
   and that device is the account's primary one. */
function primaryExtensionIn(extensions) {
  const declared = String(state.primary_extension || '');
  if (declared) return declared;
  // A payload from before the field existed: the lowest extension is the one
  // provisioning created first, which is the rule the store itself uses. The
  // rows carry their key (`101@+13025550001`), so the digits decide the order.
  return (extensions || []).map(x => String(x.extension))
    .sort((left, right) => Number(extensionDigitsOf(left)) - Number(extensionDigitsOf(right)))[0] || '';
}

/* The API sends an extension the way the database holds it - the three digits
   in `extension`, the line in `number`, and the identity that names both in
   `key` (`101@+13025550001`). The console works with that identity everywhere,
   exactly as it always has, and shows the digits with the line beside them. */
function normaliseExtensions(rows = state.extensions) {
  (rows || []).forEach(row => {
    const digits = String(row.digits || extensionDigitsOf(row.extension) || '');
    const key = String(row.key || (row.number ? `${digits}@${row.number}` : digits));
    row.key = key;
    row.digits = digits;
    row.number = String(row.number || extensionNumberOf(key) || '');
    row.mailbox = String(row.mailbox || (row.number ? `${digits}-${String(row.number).replace(/[^0-9]/g, '')}` : digits));
    row.extension = key;
  });
}

/* An extension belongs to one phone number. It is stored as its key -
   `101@+13025550001` - while the three digits are what a caller dials, and the
   number is the line those digits belong to. Every number has its own set from
   101 up, so the number is what tells two 101s apart. */
function extensionDigitsOf(value) { return String(value ?? '').split('@')[0]; }
function extensionNumberOf(value) { return String(value ?? '').split('@')[1] || ''; }
function extensionLabel(value) {
  const number = extensionNumberOf(value);
  return number ? `${extensionDigitsOf(value)} · ${number}` : extensionDigitsOf(value);
}
function extensionOption(x) {
  return `<option value="${esc(x.extension)}">${esc(extensionLabel(x.extension))} — ${esc(x.display_name || 'Unnamed')}</option>`;
}
/* The mailbox a device's messages live in: `101-13025550001` for the key
   `101@+13025550001`, which is the name the platform files them under. Two lines'
   101s are two mailboxes, each with its own messages. */
function extensionMailbox(value) {
  const [digits, scope] = String(value ?? '').split('@');
  return scope ? `${digits}-${String(scope).replace(/[^0-9]/g, '')}` : digits;
}
/* And the way back, so a mailbox can be named the way an extension is. */
function extensionKeyOfMailbox(mailbox) {
  const [digits, ...rest] = String(mailbox ?? '').split('-');
  return rest.length ? `${digits}@+${rest.join('-')}` : digits;
}
function extensionsOnLine(number) {
  return (state.extensions || []).filter(x => String(x.number || '') === String(number || ''));
}
/* The lines an extension can be put on: the chosen customer's numbers.

   There is no account-wide choice any more - a three-digit extension is resolved
   only within the current phone number - so a customer with a line has to say
   which line it is. An account with no number at all has nothing to choose: the
   extension waits for the first one, and the dialog says that instead. */
function extensionNumberOptions(existing, item = null) {
  const owner = String(existing?.owner_user_id ?? item?.owner_user_id ?? (state.is_admin ? '' : state.user_id) ?? '');
  const numbers = (state.phone_numbers || []).filter(row =>
    row.active && (!state.is_admin || !owner || String(row.owner_user_id ?? '') === owner));
  const chosen = String(existing?.number || item?.create_on || item?.number || numbers[0]?.number || '');
  const options = numbers.map(row =>
    `<option value="${esc(row.number)}" ${String(row.number) === chosen ? 'selected' : ''}>${esc(row.number)}${row.description ? ` — ${esc(row.description)}` : ''}</option>`).join('');
  if (!numbers.length) {
    return '<option value="">No number yet - answers on the first number this account gets</option>';
  }
  return options;
}

function primaryNumberIn(numbers) {
  const rows = numbers || [];
  const primary = primaryExtensionIn(state.extensions);
  return String((rows.find(x => primary && String(x.inbound_extension) === primary) || rows[0] || {}).number || '');
}

function chosenDeviceNumber() { return chosenCustomerNumber(); }

/* The extensions one number is wired to: the one it answers, plus any device
   registered against it. */
function extensionsOnNumber(number) {
  const wired = new Set();
  const row = (state.phone_numbers || []).find(x => String(x.number) === String(number));
  if (row?.inbound_extension) wired.add(String(row.inbound_extension));
  (state.sip_accounts || []).forEach(account => {
    if (String(account.phone_number) === String(number) && account.extension) wired.add(String(account.extension));
  });
  return wired;
}

/* The picker on top of the page, and the heading that follows it. */
function renderDeviceNumbers() {
  const title = $('device-extension-title');
  const sub = $('device-extension-sub');
  const chosen = chosenDeviceNumber();
  if (!title) return;
  if (state.is_admin) {
    title.textContent = 'Extension credentials';
    if (sub) sub.textContent = 'The username and password each extension registers with';
    return;
  }
  title.textContent = chosen ? `Extensions on ${chosen}` : 'Extensions';
  if (sub) {
    sub.textContent = chosen
      ? 'The marked cards answer the number above. Every extension carries its own credentials.'
      : 'Extensions are created with your phone numbers, and each one gets SIP credentials and a call flow.';
  }
}

/* The customer's list: a card each, the ones answering the chosen number first
   and marked, the rest quiet. The device behind an extension is named on it, so
   there is no second box to cross-reference. */
function extensionCard(x, { wired, primary, index }) {
  const linked = (state.phone_numbers || []).filter(row => row.inbound_extension === x.extension).map(row => row.number);
  const account = (state.sip_accounts || []).find(row => String(row.extension) === String(x.extension));
  const onNumber = wired.has(String(x.extension));
  // Every extension belongs to one number, and its digits start again at 101 on
  // each line - so the card always names the line the digits live on.
  const line = String(x.number || '') || linked[0] || account?.phone_number || '';
  // Whether a phone is signed in as this extension, from Asterisk's own view of
  // its endpoints. A phone that is not registered is the usual reason a call
  // does not ring, so the card says it rather than leaving the customer to
  // guess - and it says which username to sign in with when there is no answer.
  const registered = { online: 'Phone registered', offline: 'No phone registered yet' }[x.registration_status] || '';
  const deviceLine = account?.label || registered || `Sign in as ${x.sip_username || x.extension}`;
  return `
  <article class="glass-card card-enter ext-card ${onNumber ? 'on-number' : 'other-number'}" style="--i:${Math.min(index, 10)}">
    <div class="glass-card-head">
      <span class="ws-glyph">${esc(extensionDigitsOf(x.extension))}</span>
      <div><h3>${esc(x.display_name || `Extension ${extensionDigitsOf(x.extension)}`)}</h3>
        <p>Registers as ${esc(x.sip_username || x.extension)}${account?.server ? ` · ${esc(account.server)}:${esc(account.port)}` : ''}</p></div>
      ${account ? registration(account) : ''}
    </div>
    <div class="tags">
      ${String(x.extension) === primary ? tag('Primary', 'violet') : ''}
      ${line ? tag(`On ${line}`, onNumber ? 'info' : 'off') : tag('No number yet', 'warn')}
      ${onNumber ? tag(linked.length ? `Answers ${linked.join(', ')}` : 'On this number', 'info') : tag('Other extension')}
      ${x.voicemail_enabled ? tag('Voicemail on', 'on') : tag('Voicemail off')}
      ${x.webrtc_enabled ? tag('Browser phone', 'info') : ''}
    </div>
    <div class="kv kv-2">
      ${kv('Numbers', linked.join(', ') || 'Not answering a number yet')}
      ${kv('Device', deviceLine)}
    </div>
    <div class="ws-card-actions">
      ${x.webrtc_enabled ? `<button class="btn primary sm" data-softphone="${esc(x.key || x.extension)}" title="Open the softphone signed in as this extension">Softphone</button>` : ''}
      <button class="btn primary sm" data-extension-credentials="${esc(x.key || x.extension)}">Show credentials</button>
      <button class="btn ghost sm" data-extension-flow="${esc(x.extension)}">Call flow</button>
    </div>
  </article>`;
}

/* The SIP identities the customer actually registers: one per extension, with the
   same reveal treatment as a device account. */
function renderExtensionCredentials() {
  const host = $('extension-credential-list');
  if (!host) return;
  const query = val('sip-search').toLowerCase();
  const owner = state.is_admin ? scopeOwner : null;
  const line = chosenCustomerNumber();
  const numbers = extension => (state.phone_numbers || []).filter(x => x.inbound_extension === extension).map(x => x.number);
  const rows = (state.extensions || [])
    .filter(x => !state.is_admin || x.owner_user_id === owner)
    .filter(x => !line || String(x.number) === line)
    .filter(x => x.active)
    .filter(x => `${x.extension} ${x.digits || ''} ${x.number || ''} ${x.display_name || ''} ${x.sip_username || ''} ${numbers(x.extension).join(' ')}`.toLowerCase().includes(query));  $('extension-credential-count').textContent = `${rows.length} extension${rows.length === 1 ? '' : 's'}`;
  if (!state.is_admin) {
    // A customer reads cards. The extensions answering the number they picked
    // come first and wear the accent; the rest stay quiet but reachable.
    const wired = extensionsOnNumber(chosenDeviceNumber());
    const primary = primaryKeyIn(rows);
    rows.sort((left, right) =>
      Number(wired.has(String(right.extension))) - Number(wired.has(String(left.extension)))
      || String(left.number || '').localeCompare(String(right.number || ''))
      || Number(extensionDigitsOf(left.extension)) - Number(extensionDigitsOf(right.extension)));
    host.className = 'cards';
    host.innerHTML = rows.map((x, index) => extensionCard(x, { wired, primary, index })).join('')
      || empty('No extensions yet', 'Extensions are created with your phone numbers, and each one gets SIP credentials and a call flow.', '⌁');
    markStagger();
    return;
  }
  host.className = 'rows';
  // The operator's list names the primary device the same way the customer's
  // cards do: the lowest extension of the customer being looked at.
  const primary = primaryKeyIn(rows);
  host.innerHTML = rows.map(x => {
    const linked = numbers(x.extension);
    const flows = (state.routing_flows || []).filter(flow => flow.target_type === 'extension' && flow.target === x.extension);
    return `<div class="row">
      <span class="row-icon">${esc(extensionDigitsOf(x.extension))}</span>
      <div><h3>${esc(x.display_name || `Extension ${extensionDigitsOf(x.extension)}`)}</h3>
        <p>Register with username ${esc(x.sip_username || extensionDigitsOf(x.extension))} · ${esc(extensionLabel(x.extension))}${linked.length ? ` · answers ${esc(linked.join(', '))}` : ''}</p></div>
      <div class="tags">${String(x.extension) === primary ? tag('Primary', 'violet') : ''}${x.number ? '' : (x.owner_user_id ? tag('No number yet', 'warn') : tag('Platform line', 'info'))}${flows.length ? tag('Call flow ready', 'info') : tag('No call flow', 'off')}${x.voicemail_enabled ? tag('Voicemail on', 'on') : ''}</div>
      <div class="row-actions">
        <button class="btn primary sm" data-extension-credentials="${esc(x.key || x.extension)}">Show credentials</button>
        <button class="btn ghost sm" data-extension-flow="${x.extension}">Call flow</button>
      </div>
    </div>`;
  }).join('') || empty('No extensions yet', 'Extensions are created with your phone numbers, and each one gets SIP credentials and a call flow.', '⌁');
  markStagger();
}

function renderSipAccounts() {
  renderDeviceNumbers();
  if (!state.is_admin) {
    // A customer reads their extensions - each one already carries its
    // credentials and the device registered against it. The platform's device
    // boxes are an administrator's list, so they are not painted for a customer.
    renderExtensionCredentials();
    return;
  }
  const query = state.is_admin ? val('sip-search').toLowerCase() : '';
  const owner = state.is_admin ? scopeOwner : null;
  const line = chosenCustomerNumber();
  const rows = (state.sip_accounts || []).filter(x => !state.is_admin || x.owner_user_id === owner)
    .filter(x => !line || String(x.phone_number) === line).filter(x =>
    `${x.label} ${x.sip_username} ${x.extension || ''} ${x.phone_number || ''}`.toLowerCase().includes(query));
  $('sip-count').textContent = `${rows.length} account${rows.length === 1 ? '' : 's'}`;
  paint('sip-account-list', rows.map((x, i) => {
    const owner = state.users.find(u => u.id === x.owner_user_id);
    return `
    <article class="glass-card card-enter" style="--i:${Math.min(i, 10)}">
      <div class="glass-card-head">
        <span class="ws-glyph">◈</span>
        <div><h3>${esc(x.label)}</h3><p>${esc(owner?.company_name || owner?.username || 'My account')}</p></div>
        ${registration(x)}
      </div>
      <div class="kv kv-2">
        ${kv('SIP username', x.sip_username)}
        ${kv('Server', `${x.server}:${x.port}`)}
        ${kv('Assigned number', x.phone_number || 'Not linked')}
        ${kv('Extension', x.extension ? extensionLabel(x.extension) : 'Not linked')}
      </div>
      <div class="ws-card-actions">
        <button class="btn primary sm" data-show-credentials="${x.id}">Credentials</button>
        ${state.is_admin ? `<button class="btn ghost sm" data-edit-sip="${x.id}">Edit</button><button class="btn danger sm" data-delete-sip="${x.id}">Delete</button>` : ''}
      </div>
    </article>`;
  }).join('') || empty('No devices yet', state.is_admin ? 'Assign SIP credentials here or from a customer workspace.' : 'Add the phone or softphone you want to connect.', '◈', '',
      emptyAction(state.is_admin ? 'Assign SIP service' : 'Add a device', 'data-open="sipaccount"', true)));
  renderExtensionCredentials();
  markStagger();
}

/* ------------------------------------------------- 14. Render: API & hooks */
/* Integrations belong to the customer who runs them. An administrator selects an
   account and manages what is there; creating one is the customer's action. */
function ownedIntegrations(rows) {
  if (!state.is_admin) return rows;
  // Ownerless rows predate customer-owned integrations; keep them reachable
  // rather than losing sight of a live key.
  return rows.filter(row => row.owner_user_id === scopeOwner || !row.owner_user_id);
}

function renderApiKeys() {
  paint('api-key-list', ownedIntegrations(state.api_keys || []).map(x => `
    <div class="row">
      <span class="row-icon">⌘</span>
      <div><h3>${esc(x.name)}</h3><p><code>${esc(x.prefix)}…</code> · created ${esc(fmtDay(x.created_at))}</p></div>
      <div class="tags">
        <span class="tag on">Active</span>
        ${tag(x.scopes === '*' ? 'Full access' : x.scopes, 'info')}
        ${tag(`Last used ${x.last_used_at ? fmtDate(x.last_used_at) : 'never'}`)}
      </div>
      <div class="row-actions">
        <button class="btn ghost sm" data-edit-apikey="${x.id}">Edit</button>
        <button class="btn danger sm" data-revoke-key="${x.id}">Revoke</button>
      </div>
    </div>`).join('') || empty(state.is_admin ? 'This customer has no API keys' : 'No API keys',
      state.is_admin ? 'Sign in as the customer to create one; you can revoke what they own here.'
        : 'Create a scoped key so your own software can call the EIP API.', '⌘', '',
      state.is_admin ? '' : emptyAction('Create API key', 'data-open="apikey"', true)));
  markStagger();
}

function renderWebhooks() {
  paint('webhook-list', ownedIntegrations(state.webhooks || []).map(x => `
    <div class="row">
      <span class="row-icon">◇</span>
      <div><h3>${esc(x.name)}</h3><p>${esc(x.url)}</p></div>
      <div class="tags">
        ${x.active ? tag('Active', 'on') : tag('Paused', 'off')}
        ${x.has_token ? tag('Signed with secret', 'violet', '⚿') : tag('No secret', 'warn')}
        ${tag(x.events === '*' ? 'All events' : x.events, 'info')}
      </div>
      <div class="row-actions">
        <button class="btn ghost sm" data-test-webhook="${x.id}">Test</button>
        <button class="btn ghost sm" data-edit-webhook="${x.id}">Edit</button>
        <button class="btn danger sm" data-delete-webhook="${x.id}">Delete</button>
      </div>
    </div>`).join('') || empty(state.is_admin ? 'This customer has no endpoints' : 'No webhook endpoints',
      state.is_admin ? 'Sign in as the customer to add one; you can manage what they own here.'
        : 'Add an endpoint to push call events to your CRM.', '◇', '',
      state.is_admin ? '' : emptyAction('Add webhook', 'data-open="webhook"', true)));
  markStagger();
}

function renderDeliveries() {
  const mine = state.is_admin
    ? new Set(ownedIntegrations(state.webhooks || []).map(hook => hook.id))
    : null;
  const rows = (state.webhook_deliveries || []).filter(x => !mine || mine.has(x.endpoint_id));
  $('delivery-count').textContent = `${rows.length} deliver${rows.length === 1 ? 'y' : 'ies'}`;
  paint('webhook-delivery-list', rows.length ? `
    <table class="data"><thead><tr><th>Event</th><th>Endpoint</th><th>Status</th><th>Attempts</th><th>Updated</th><th>Last error</th></tr></thead>
    <tbody>${rows.map(x => `<tr>
      <td class="cell-strong">${esc(x.event)}</td>
      <td>${esc(x.webhook_name || x.endpoint_id || '—')}</td>
      <td>${statusPill(x.status)}</td>
      <td>${esc(x.attempts)}</td>
      <td>${esc(fmtDate(x.updated_at))}</td>
      <td>${esc(x.last_error || '—')}</td>
    </tr>`).join('')}</tbody></table>` : empty('No deliveries yet', 'Delivery attempts appear here once calls trigger your endpoints.', '◇'));
}

/* ------------------------------------------------ 15. Render: requests etc */
function renderRequests() {
  const rows = state.requests || [];
  const pending = rows.filter(r => r.status === 'pending');
  $('request-count').textContent = `${pending.length} pending`;
  paint('request-list', rows.map(x => `
    <div class="row">
      <span class="row-icon">↗</span>
      <div><h3>${esc(x.company_name || x.username)} · ${esc(String(x.request_type).replaceAll('_', ' '))}</h3><p>${esc(x.details)}</p></div>
      <div>${statusPill(x.status, `request-${x.id}`)}<p style="font-size:11px;color:var(--text-3);margin-top:6px">${esc(fmtDate(x.created_at))}</p></div>
      <div class="row-actions">
        ${x.status === 'pending' ? `
          <button class="btn primary sm" data-resolve-request="${x.id}:approved">Approve</button>
          <button class="btn ghost sm" data-assign-request="${x.id}:${x.user_id}">Assign number</button>
          <button class="btn danger sm" data-resolve-request="${x.id}:rejected">Reject</button>` : ''}
      </div>
    </div>`).join('') || empty('No requests', 'Customer number and access requests will appear here.', '↗'));
  markStagger();
}

/* The customer's Overview draws one thing from this: the setup journey, and the
   number-request button that starts it. Requests themselves are the operator's
   list now, so there is no customer-side timeline to paint. */
function renderMyRequests() {
  // The journey is the customer's own checklist, and the request button it sits
  // beside is the customer's too - an administrator has the Requests page for
  // that. Nothing is computed or painted for them.
  if (state.is_admin) return;
  const rows = state.requests || [];
  const pendingNumber = rows.some(r => r.request_type === 'number' && r.status === 'pending');
  const button = $('request-number');
  if (button) {
    button.disabled = pendingNumber;
    button.textContent = pendingNumber ? 'Number request pending' : (state.phone_numbers.length ? 'Request another number' : 'Request a number');
  }

  /* Setup journey: completed steps are ticked, the first unfinished step is the
     current milestone, and every milestone links to the page that advances it. */
  // Customers raise requests from their dashboard; administrators review them
  // on the requests page, so each milestone points at the right surface.
  const requestPage = state.is_admin ? 'requests' : 'dashboard';
  // "Connect a device" means the customer can register a phone. Provisioning
  // mints an extension *with* credentials, so an active extension is a device
  // ready to register - counting only device accounts would leave the journey
  // stuck at 5 of 6 for a line that is already live.
  const hasDevice = state.extensions.some(x => x.active) || state.sip_accounts.length > 0;
  const steps = [
    ['request', 'Request a number', rows.some(r => r.request_type === 'number'), requestPage],
    ['number', 'Number assigned', !!state.phone_numbers.length, 'numbers'],
    ['sip', 'Register a device', hasDevice, 'extensions'],
    ['extensions', 'Extensions', !!state.extensions.length, 'extensions'],
    // A customer designs extension and group flows; number-level flows are
    // provisioned for them, so either kind means routing is in place.
    ['routing', 'Call routing', !!(state.call_routes.length || (state.routing_flows || []).length), 'routing'],
    ['api', 'APIs & webhooks', !!(state.api_keys.length || myWebhooks()), 'webhooks'],
  ];
  const currentIndex = steps.findIndex(([, , done]) => !done);
  const doneCount = steps.filter(([, , done]) => done).length;
  const percent = Math.round((doneCount / steps.length) * 100);
  const journey = [
    `<div class="journey-head"><b>${doneCount} of ${steps.length} steps complete</b>`,
    `<span class="journey-bar" role="progressbar" aria-valuenow="${percent}" aria-valuemin="0" aria-valuemax="100"` +
      `aria-label="Setup progress: ${doneCount} of ${steps.length} steps complete"><i style="--p:${percent}%"></i></span>`,
    `<small>${steps.length - doneCount === 0 ? 'Your phone system is fully live' : `Next: ${esc(steps[currentIndex][1])}`}</small></div>`,
    '<div class="journey-steps">',
  ];
  steps.forEach(([key, label, done, page], index) => {
    if (index) journey.push(`<i class="${steps[index - 1][2] ? 'done' : ''}" aria-hidden="true"></i>`);
    const state = done ? 'done' : (index === currentIndex ? 'current' : '');
    const glyph = done ? '✓' : index === currentIndex ? '◐' : index + 1;
    journey.push(`<button class="journey-step ${state}" data-page="${esc(page)}" data-journey="${esc(key)}" type="button"
      aria-label="${esc(label)} — ${done ? 'complete' : index === currentIndex ? 'in progress' : 'not started'}">
      <span class="tick" aria-hidden="true">${glyph}</span>${esc(label)}</button>`);
  });
  journey.push('</div>');
  paint('customer-journey', journey.join(''));
  renderJourneyVisibility();
  markStagger();
}

/* -------------------------------------------- the journey can be put away */
/* Keyed per account: one customer hiding their checklist must not hide it for
   the next person on the same browser. */
function journeyStorageKey() {
  return `eip-journey-hidden:${state?.user_id || 'anonymous'}`;
}
function journeyHidden() {
  try { return localStorage.getItem(journeyStorageKey()) === 'hidden'; } catch (error) { return false; }
}
function renderJourneyVisibility() {
  const hero = $('journey-hero');
  const restore = $('journey-restore');
  if (!hero || !restore) return;
  // One place decides this, and the role comes first: the journey is the
  // customer's own checklist, so an administrator sees neither it nor the panel
  // that offers to bring it back. (Setting `hidden` here used to outlive the
  // role pass in loadState, which is how it reached the administrator's
  // Overview in the first place.)
  const customerView = !state.is_admin;
  const hidden = !customerView || journeyHidden();
  hero.hidden = hidden;
  restore.hidden = !customerView || !hidden;
}
function setJourneyHidden(hidden) {
  try {
    if (hidden) localStorage.setItem(journeyStorageKey(), 'hidden');
    else localStorage.removeItem(journeyStorageKey());
  } catch (error) { /* storage unavailable: hide it for this page view only */ }
  renderJourneyVisibility();
  notify(hidden ? 'Setup journey hidden — bring it back from Overview whenever you like' : 'Setup journey back on Overview');
}


/* Webhooks are already scoped to the signed-in customer in non-admin payloads. */
function myWebhooks() {
  return (state.webhooks || []).length;
}

function renderActivity() {
  paint('activity-list', (state.activity || []).map(x => `
    <div class="tl-item"><b>${esc(x.description)}</b><p>${esc(String(x.action).replaceAll('.', ' '))} · ${esc(x.resource_type)}</p><small>${esc(fmtDate(x.created_at))}</small></div>
  `).join('') || empty('No activity yet', 'Important platform changes will be recorded here.', '◌'));
  markStagger();
}

function renderNotifications() {
  paint('notification-list', (state.notifications || []).map(x => `
    <div class="row">
      <span class="row-icon">${x.read_at ? '○' : '●'}</span>
      <div><h3>${esc(x.title)}</h3><p>${esc(x.message)}</p></div>
      <div>${x.read_at ? tag('Read') : tag('Unread', 'warn')}<p style="font-size:11px;color:var(--text-3);margin-top:6px">${esc(fmtDate(x.created_at))}</p></div>
      <div class="row-actions">${x.read_at ? '' : `<button class="btn ghost sm" data-read-notification="${x.id}">Mark read</button>`}</div>
    </div>`).join('') || empty('You are all caught up', 'New assignments and service events will appear here.', '●'));
  markStagger();
}

/* --------------------------------------------------- 16. Render: billing */
function renderBilling() {
  const selectedNumber = chosenCustomerNumber();
  const numbers = scopeNumbers().filter(x => !selectedNumber || String(x.number) === selectedNumber);
  paint('subscription-list', numbers.map(x => `
    <div class="row">
      <span class="row-icon">$</span>
      <div><h3>${esc(x.number)}</h3><p>${esc(x.description || 'EIP phone number')}</p></div>
      <div class="tags">
        ${tag(`${money(x.monthly_price_cents ?? 500)}/month`, 'on')}
        ${tag(`Renews day ${x.billing_cycle_day || 1}`)}
        ${x.discontinue_at ? tag(`Ends ${fmtDay(x.discontinue_at)}`, 'off') : ''}
      </div>
      <div class="row-actions">${!state.is_admin && !x.discontinue_at ? `<button class="btn danger sm" data-discontinue-number="${esc(x.number)}">Discontinue at renewal</button>` : ''}</div>
    </div>`).join('') || empty('No active subscriptions', state.is_admin ? 'Assign a number to start billing.' : 'An administrator will assign your phone numbers.', '▣'));

  // Invoices follow the same scope: the number on the bar, inside the customer.
  const inScope = number => scopeNumbers().some(n => String(n.number) === String(number));
  const invoices = (state.invoices || []).filter(x => inScope(x.number) && (!selectedNumber || String(x.number) === selectedNumber));
  paint('invoice-list', invoices.length ? `
    <table class="data"><thead><tr><th>Invoice</th><th>Number</th><th>Period</th><th>Amount</th><th>Status</th><th>Due</th><th>Action</th></tr></thead>
    <tbody>${invoices.map(x => `<tr>
      <td class="cell-strong">#${esc(x.id)}</td>
      <td>${esc(x.number)}</td>
      <td>${esc(x.period_start)} → ${esc(x.period_end)}</td>
      <td>${money(x.amount_cents)}</td>
      <td>${statusPill(x.status)}</td>
      <td>${esc(fmtDay(x.due_at))}</td>
      <td>${state.is_admin && x.status === 'open' ? `<button class="btn ghost sm" data-paid-invoice="${x.id}">Mark paid</button>` : '—'}</td>
    </tr>`).join('')}</tbody></table>` : empty('No invoices yet', 'Invoices appear automatically for assigned numbers.', '▣'));
  markStagger();
}

/* --------------------------------------------------- 17. Render: settings */
function optionList(includeEmpty = false) {
  return `${includeEmpty ? '<option value="">Use fallback extension</option>' : ''}${state.extensions.filter(x => x.active)
    .map(extensionOption).join('')}`;
}

/* The extension dropdowns of the call, recording and voicemail pages follow the
   scope: only the extensions on the chosen number, labelled by digits and name. */
function scopeExtensions() {
  if (state.is_admin && scopeOwner === null) return null;
  const line = chosenCustomerNumber();
  return (state.extensions || []).filter(x =>
    (!state.is_admin || Number(x.owner_user_id) === Number(scopeOwner))
    && (!line || String(x.number) === line));
}
function setSelectOptions(select, html) {
  if (!select) return;
  const prior = select.value;
  select.innerHTML = html;
  select.value = [...select.options].some(option => option.value === prior) ? prior : '';
}
function renderScopeExtensionSelects() {
  const rows = scopeExtensions();
  const pool = rows === null ? (state.extensions || []) : rows;
  const multiLine = new Set(pool.map(x => x.number)).size > 1;
  const option = x => `<option value="${esc(x.key || x.extension)}" title="${esc(extensionLabel(x.key || x.extension))}">${esc(extensionDigitsOf(x.extension))} — ${esc(scopeShort(x.display_name || 'Unnamed', 22))}${multiLine ? ` · ${esc(x.number)}` : ''}</option>`;
  const active = pool.filter(x => x.active).map(option).join('');
  renderGreetingNumbers();
  setSelectOptions($('call-extension'), `<option value="">All extensions</option>${active}`);
  setSelectOptions($('recording-extension'), `<option value="">All extensions</option>${active}`);
  setSelectOptions($('voicemail-extension'), `<option value="">All mailboxes</option>${pool.filter(x => x.voicemail_enabled).map(option).join('')}`);
}
function renderSelects() { renderScopeExtensionSelects(); }

/* The customer's own call defaults: which extension an API call without one
   uses, and where a number with no valid destination lands. Both selects are
   that customer's extensions, because an extension belongs to one customer. */
/* The address customers register with, and the base every API and webhook
   example is built from. It belongs to the platform, so only an administrator
   may change it; both consoles read it from the state payload. */
function renderServiceAddress() {
  const service = state.service_address || {};
  const configured = state.is_admin ? String((state.settings || {}).service_host || '') : '';
  const webConfigured = state.is_admin ? String((state.settings || {}).service_web_host || '') : '';
  const host = $('service-host');
  if (host && document.activeElement !== host) host.value = configured;
  const webHost = $('service-web-host');
  if (webHost && document.activeElement !== webHost) webHost.value = webConfigured;
  const port = $('service-sip-port');
  if (port && document.activeElement !== port) port.value = service.port || 5060;
  const digest = $('service-sip-digest');
  if (digest && document.activeElement !== digest) {
    digest.value = String((state.settings || {}).sip_auth_digest || 'md5').toLowerCase();
  }
  const ice = $('service-ice-servers');
  if (ice && document.activeElement !== ice) {
    const configured = String((state.settings || {}).ice_servers || '').trim();
    ice.value = configured ? JSON.stringify(JSON.parse(configured)) : '';
  }
  const stateTag = $('service-address-state');
  if (stateTag) {
    stateTag.textContent = service.configured ? 'Set by the platform' : (service.host ? 'Using this console\'s address' : 'Not set');
    stateTag.className = `tag ${service.configured ? 'on' : 'warn'}`;
  }
  paint('integration-api-base', service.api_base ? `<code>${esc(service.api_base)}/api/v1</code>` : 'not set yet', true);

  const preview = $('service-address-preview');
  if (!preview) return;
  const rows = [
    ['Phones register with', service.sip ? `<code>${esc(service.sip)}</code> — a direct DNS record, never a web proxy` : 'no address yet', '⇄'],
    ['Consoles & API base', service.api_base ? `<code>${esc(service.api_base)}/api/v1</code>` : 'no address yet', '⌘'],
    ['Documentation', service.api_base
      ? `<a href="/documentation" target="_blank" rel="noopener">${esc(service.api_base)}/documentation</a> — every example uses this address`
      : 'the page falls back to the address in your browser bar', '▤'],
  ];
  paint('service-address-preview', rows.map(([title, value, glyph]) => `
    <div class="row">
      <span class="row-icon">${glyph}</span>
      <div><h3>${esc(title)}</h3><p>${value}</p></div>
    </div>`).join(''), true);
}

/* The platform's recording switch: the one control that can stop recording
   everywhere. It is the administrator's veto, not the decision that a device
   records - that stays with the customer, per extension. */
function renderRecordingSwitch() {
  const toggle = $('platform-recording');
  if (!toggle) return;
  const enabled = !!state.recording_platform_enabled;
  if (document.activeElement !== toggle) toggle.checked = enabled;
  const tag = $('recording-platform-state');
  if (tag) {
    tag.textContent = enabled ? 'On' : 'Off — nobody records';
    tag.className = `tag ${enabled ? 'on' : 'off'}`;
  }
  const help = $('recording-platform-help');
  if (help) {
    help.textContent = enabled
      ? 'On. A device records while its own switch is on — the customer sets that per device under Extensions. Switch this off to stop every recording immediately.'
      : 'Off. No device records, whatever a customer set on their own extension. Switch it on to let each device follow its own switch again.';
  }
}

/* What remains on the platform settings page: facts, not controls. Call defaults
   belong to the customer who owns the extensions, so the page says where they
   went and reports what is configured. */
function renderSettings() {
  const rows = [
    ['Recording', 'Each device records only when its own switch is on, and only while the platform switch above is on. The customer turns the device switch on under Extensions.', '◉'],
    ['Call defaults', "Each customer chooses the extension an API call uses and where an unmatched number lands, on their Numbers page.", '☎'],
  ];
  const legacy = state.settings || {};
  const legacyDefaults = [legacy.default_extension, legacy.inbound_fallback_extension].filter(Boolean);
  if (legacyDefaults.length) {
    rows.push(['Legacy platform defaults', `${legacyDefaults.join(', ')} — still honoured where a customer has not chosen their own.`, '⚑']);
  }
  const email = state.email_config || {};
  rows.push(['Voicemail email delivery', email.enabled ? `Enabled as ${esc(email.from_email || 'configured sender')}` : 'Disabled. Configure it under Email Delivery.', '✉']);
  paint('platform-policy', rows.map(([title, copy, glyph]) => `
    <div class="row">
      <span class="row-icon">${glyph}</span>
      <div><h3>${esc(title)}</h3><p>${copy}</p></div>
    </div>`).join(''));
  markStagger();
}

function updateEmailKeyStatus() {
  const config = state.email_config || {};
  $('email-key-status').textContent = config.has_api_key ? 'API key configured — leave blank to keep it' : 'No API key configured';
  $('email-key').placeholder = config.has_api_key ? 'Leave blank to keep existing' : 'Enter Elastic Email API key';
}
function renderEmailSettings() {
  const config = state.email_config || {};
  if (!emailSettingsDirty && !emailSettingsBusy) {
    $('email-enabled').checked = !!config.enabled;
    $('email-from').value = config.from_email || '';
    $('email-name').value = config.from_name || 'EIP Telephony Voicemail';
    $('transcription-enabled').checked = !!config.transcription_enabled;
  }
  updateEmailKeyStatus();
  const rows = state.email_deliveries || [];
  paint('email-delivery-list', rows.length ? `
    <table class="data"><thead><tr><th>Mailbox</th><th>Recipient</th><th>Status</th><th>Transcript</th><th>Attempts</th><th>Updated</th><th>Error</th></tr></thead>
    <tbody>${rows.map(x => `<tr>
      <td class="cell-strong">${esc(x.mailbox)}</td><td>${esc(x.recipient)}</td><td>${esc(x.status === 'delivered' ? 'Accepted by email provider' : x.status)}</td><td>${esc((x.transcription_status || 'disabled').replaceAll('_', ' '))}</td>
      <td>${esc(x.attempts)}</td><td>${esc(fmtDate(x.updated_at))}</td><td>${esc(x.last_error || '—')}</td>
    </tr>`).join('')}</tbody></table>` : empty('No delivery attempts', 'New voicemail email attempts will appear here.', '✎'));
}

/* ------------------------------------------------------ 18. Call tables */
function callTable(calls, compact = false) {
  if (!calls.length) return empty('No calls found', 'Calls will appear here once activity begins.', '◷');
  return `<table class="data"><thead><tr>
      <th>Caller / destination</th><th>Direction</th><th>Assigned number</th><th>Extension</th><th>Status</th><th>Started</th><th>Duration</th>${compact ? '' : '<th>Recording / reference</th>'}
    </tr></thead><tbody>${calls.map(x => `<tr>
      <td class="cell-strong">${esc(x.phone)}<span class="cell-sub">${esc(x.provider || 'EIP network')}</span></td>
      <td>${tag(x.direction || 'outbound', x.direction === 'inbound' ? 'info' : '')}</td>
      <td>${esc(x.caller_id_number || '—')}</td>
      <td>${esc(extensionLabel(x.extension))}<span class="cell-sub">${esc(extensionName(x.extension))}</span></td>
      <td>${statusPill(x.status, `call-${x.call_id}`)}</td>
      <td>${esc(fmtDate(x.started_at))}</td>
      <td>${fmtDuration(x.duration_seconds)}</td>
      ${compact ? '' : `<td>${x.recording_status === 'finalized' ? tag('Available', 'on') : tag('None')}<span class="cell-sub">${esc(x.contact_id || x.call_id || '—')}</span></td>`}
    </tr>`).join('')}</tbody></table>`;
}

async function loadCalls() {
  const params = new URLSearchParams({ limit: String(listPageSize('call-pager')), offset: String(callOffset) });
  if (val('call-extension')) params.set('extension', val('call-extension'));
  if (val('call-status')) params.set('status', val('call-status'));
  if (val('call-search')) params.set('q', val('call-search'));
  if (chosenCustomerNumber()) params.set('number', chosenCustomerNumber());
  if (scopeBlocked()) {
    paint('call-list', scopeNoLine('Calls'));
    $('call-count').textContent = '0 calls';
    return;
  }
  if (!quietRender) {
    paint('call-list', skeletonRows(6), true);
    setLoading($('call-list'), true);
  }
  try {
    const data = await api(`/admin/api/calls?${params}`);
    $('call-count').textContent = `${fmtNum(data.total)} call${data.total === 1 ? '' : 's'}`;
    paint('call-list', callTable(data.calls));
    renderPager('call-pager', data.total, callOffset, value => { callOffset = value; loadCalls(); });
    markStagger();
  } catch (error) {
    paint('call-list', errorState('Calls could not be loaded', error.message, 'calls'));
    notify(error.message, true);
  } finally {
    setLoading($('call-list'), false);
  }
}

function listPageSize(id) {
  try { const size = Number(localStorage.getItem(`page-size:${id}`)); return [10, 25, 50, 100].includes(size) ? size : 10; }
  catch (_) { return 10; }
}
function renderPager(id, total, offset, callback) {
  const target = $(id);
  const size = listPageSize(id);
  target.innerHTML = '';
  const label = document.createElement('label');
  label.textContent = 'Rows per page ';
  const select = document.createElement('select');
  select.setAttribute('aria-label', 'Rows per page');
  [10, 25, 50, 100].forEach(value => select.add(new Option(String(value), String(value), false, value === size)));
  select.onchange = () => {
    try { localStorage.setItem(`page-size:${id}`, select.value); } catch (_) {}
    callback(0);
  };
  label.append(select);
  const summary = document.createElement('span');
  summary.setAttribute('aria-live', 'polite');
  summary.textContent = total ? `${offset + 1}–${Math.min(offset + size, total)} of ${total}` : '0 results';
  const previous = document.createElement('button'), next = document.createElement('button');
  previous.type = next.type = 'button';
  previous.className = next.className = 'btn ghost sm';
  previous.textContent = '← Previous'; next.textContent = 'Next →';
  previous.disabled = offset === 0; next.disabled = offset + size >= total;
  previous.onclick = () => callback(Math.max(0, offset - size));
  next.onclick = () => callback(offset + size);
  target.append(label, summary, previous, next);
}

/* ------------------------------------------------------- 19. Recordings */
function waveform() {
  return `<span class="wave">${Array.from({ length: 30 }, (_, i) => `<i style="height:${7 + (i * 11) % 24}px"></i>`).join('')}</span>`;
}

async function loadRecordings() {
  const hint = $('recording-policy-hint');
  const candidates = (scopeExtensions() ?? state.extensions ?? []).filter(row => row.active);
  const enabled = candidates.filter(row => row.recording_enabled);
  if (hint) hint.textContent = !platformRecordingAllowed()
    ? 'Recording is OFF at platform level. An administrator must enable it in Settings; the answering extension must also opt in.'
    : !enabled.length
      ? 'Recording is OFF for the extensions in this scope. Open Extensions → Edit and enable “Record calls on this device”, then save and make a new answered call.'
      : `Recording enabled on ${enabled.length} of ${candidates.length} active extensions in this scope. The extension that answers must have recording enabled. Incoming, outgoing external, and extension-to-extension calls from bound SIP/browser accounts are tracked. Recording requires both the global and extension recording switches. Unbound legacy device calls are not included.`;
  const params = new URLSearchParams({ limit: String(listPageSize('recording-pager')), offset: String(recordingOffset), recordings: 'true' });
  if (val('recording-extension')) params.set('extension', val('recording-extension'));
  if (val('recording-search')) params.set('q', val('recording-search'));
  if (chosenCustomerNumber()) params.set('number', chosenCustomerNumber());
  if (scopeBlocked()) {
    paint('recording-list', scopeNoLine('Recordings'));
    $('recording-count').textContent = '0 recordings';
    return;
  }
  if (!quietRender) setLoading($('recording-list'), true);
  try {
    const data = await api(`/admin/api/calls?${params}`);
    const from = val('recording-from'), to = val('recording-to');
    // An administrator reading one customer keeps that customer's recordings only.
    const owned = state.is_admin && scopeOwner !== null
      ? new Set(state.extensions.filter(x => Number(x.owner_user_id) === Number(scopeOwner)).map(x => x.key || x.extension)) : null;
    const calls = data.calls.filter(x =>
      (!owned || owned.has(x.extension)) &&
      (!from || String(x.started_at).slice(0, 10) >= from) &&
      (!to || String(x.started_at).slice(0, 10) <= to));
    $('recording-count').textContent = `${calls.length} recording${calls.length === 1 ? '' : 's'}`;
    const groups = groupBy(calls, x => x.extension);
    paint('recording-list', Object.entries(groups).map(([ext, items]) => `
      <div class="acc-item open recording-group">
        <div class="acc-head">
          <span class="row-icon">◉</span>
          <div><h3 class="recording-group-title">Extension ${esc(extensionDigitsOf(ext))} · ${esc(extensionName(ext))}</h3>
            <p class="recording-group-summary">${esc(extensionNumberOf(ext) || '')} · ${items.length} recording${items.length === 1 ? '' : 's'}</p></div>
          <span class="chev">›</span>
        </div>
        <div class="acc-body recording-group-body">${items.map(x => `
          <div class="row rec-row recording-card">
            <div class="recording-identity"><span class="number-eyebrow">${esc(x.direction || 'Call')} call</span><h3>${esc(x.direction === 'internal' ? `Extension ${extensionDigitsOf(x.phone)}` : x.phone)}</h3><p>${esc(fmtDate(x.started_at))} · ${fmtDuration(x.duration_seconds)}</p></div>
            <div class="recording-status">${statusPill(x.recording_status, `rec-${x.call_id}`)}<span class="cell-sub">Call ${esc(x.call_id)}</span></div>
            <div class="recording-playback">
              ${waveform()}
              ${['finalized','available'].includes(x.recording_status)
                ? `<audio controls preload="none" src="/admin/api/recordings/${encodeURIComponent(x.call_id)}/file"></audio>
                   <a class="btn ghost sm" download href="/admin/api/recordings/${encodeURIComponent(x.call_id)}/file?download=1">Download</a>`
                : x.recording_status === 'failed'
                  ? `<small class="recording-error">${esc(x.recording_error || 'Recording failed. Check the ARI worker and Asterisk recording logs for this call ID. The worker will check for recoverable saved audio.')}</small>`
                  : '<small style="color:var(--text-3)">Audio becomes available after finalisation.</small>'}
              ${x.ended_at && !['recording','finalizing','deleted'].includes(x.recording_status) ? `<button class="btn danger sm" data-delete-recording="${esc(x.call_id)}">Delete</button>` : ''}
            </div>
          </div>`).join('')}</div>
      </div>`).join('') || empty('No recordings found', 'Try another extension, or complete a recorded call.', '◉'));
    renderPager('recording-pager', data.total, recordingOffset, value => { recordingOffset = value; loadRecordings(); });
    markStagger();
  } catch (error) {
    paint('recording-list', errorState('Recordings could not be loaded', error.message, 'recordings'));
    notify(error.message, true);
  } finally {
    setLoading($('recording-list'), false);
  }
}

/* -------------------------------------------------------- 20. Voicemail */
let greetingBusy = false;
function renderGreetingNumbers(preferred) {
  const select = $('greeting-number');
  if (!select) return;
  setSelectOptions(select, '<option value="">Select a phone number</option>' + scopeNumbers().map(row =>
    `<option value="${esc(row.number)}">${esc(numberLabel(row))}</option>`).join(''));
  if (preferred && [...select.options].some(option => option.value === preferred)) select.value = preferred;
  renderGreetingExtensions();
}
function renderGreetingExtensions() {
  const number = val('greeting-number');
  const rows = (state.extensions || []).filter(row => number && row.active && String(row.number) === number
    && (!state.is_admin || scopeOwner === null || Number(row.owner_user_id) === Number(scopeOwner)));
  const select = $('greeting-extension');
  const previous = select.value;
  setSelectOptions(select, `<option value="">${!number ? 'Select a phone number first' : rows.length ? 'Select an extension' : 'No active extensions available'}</option>` + rows.map(row =>
    `<option value="${esc(row.key || row.extension)}">${esc(extensionDigitsOf(row.extension))} — ${esc(row.display_name || 'Unnamed extension')}</option>`).join(''));
  select.disabled = !number || !rows.length || greetingBusy;
  $('greeting-number').disabled = greetingBusy;
  if (previous !== select.value) $('greeting-upload').value = '';
  $('greeting-upload').disabled = !select.value || greetingBusy;
  if (previous !== select.value || !$('greeting-modal').classList.contains('open')) loadGreeting();
}
async function loadGreeting() {
  const select = $('greeting-extension');
  if (!select) return;
  const key = select.value;
  const preview = $('greeting-preview');
  preview.pause(); preview.hidden = true; preview.removeAttribute('src'); preview.load();
  $('greeting-upload').disabled = !key || greetingBusy;
  $('greeting-save').disabled = !key || greetingBusy;
  $('greeting-reset').disabled = true;
  $('greeting-status').textContent = key ? 'Loading greeting…' : 'Select a phone number and extension to manage the greeting.';
  if (!key) return;
  try {
    const url = `/admin/api/voicemail-greetings/${encodeURIComponent(key)}`;
    const data = await api(url);
    if (select.value !== key) return;
    $('greeting-status').textContent = data.custom ? 'Personal greeting is active.' : 'Automated greeting is active (no personal greeting set).';
    $('greeting-reset').disabled = !data.custom || greetingBusy;
    if (data.custom) { preview.src = `${url}/file?t=${Date.now()}`; preview.hidden = false; }
  } catch (error) { if (select.value === key) $('greeting-status').textContent = error.message; }
}

async function greetingWav(file) {
  if (file.size > 20 * 1024 * 1024) throw Error('Audio file must be smaller than 20 MB');
  const context = new AudioContext();
  let decoded;
  try { decoded = await context.decodeAudioData(await file.arrayBuffer()); }
  finally { await context.close(); }
  if (decoded.duration < 0.1 || decoded.duration > 120) throw Error('Greeting must be between 0.1 and 120 seconds');
  const render = new OfflineAudioContext(1, Math.ceil(decoded.duration * 8000), 8000);
  const source = render.createBufferSource(); source.buffer = decoded;
  source.connect(render.destination); source.start();
  const samples = (await render.startRendering()).getChannelData(0);
  const buffer = new ArrayBuffer(44 + samples.length * 2), view = new DataView(buffer);
  const text = (offset, value) => [...value].forEach((character, i) => view.setUint8(offset + i, character.charCodeAt(0)));
  text(0, 'RIFF'); view.setUint32(4, buffer.byteLength - 8, true); text(8, 'WAVE'); text(12, 'fmt ');
  view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, 8000, true); view.setUint32(28, 16000, true); view.setUint16(32, 2, true); view.setUint16(34, 16, true);
  text(36, 'data'); view.setUint32(40, samples.length * 2, true);
  samples.forEach((value, i) => { const v = Math.max(-1, Math.min(1, value)); view.setInt16(44 + i * 2, v * (v < 0 ? 32768 : 32767), true); });
  return new Blob([buffer], {type:'audio/wav'});
}

async function changeGreeting(reset = false) {
  const key = val('greeting-extension');
  if (!key || greetingBusy) return;
  if (reset && !confirm('Remove this extension’s personal greetings and restore the automated greeting? Messages and PIN stay unchanged.')) return;
  greetingBusy = true;
  $('greeting-extension').disabled = true;
  $('greeting-number').disabled = true;
  $('greeting-upload').disabled = true;
  $('greeting-save').disabled = $('greeting-reset').disabled = true;
  try {
    let body;
    if (!reset) {
      const file = $('greeting-upload').files[0];
      if (!file) throw Error('Choose your greeting audio first');
      $('greeting-status').textContent = 'Preparing and uploading greeting…';
      body = new FormData(); body.append('greeting', await greetingWav(file), 'greeting.wav');
    }
    await api(`/admin/api/voicemail-greetings/${encodeURIComponent(key)}`, {method:reset ? 'DELETE' : 'POST', body});
    $('greeting-upload').value = '';
    notify(reset ? 'Automated greeting restored' : 'Personal greeting saved');
  } catch (error) { notify(error.message, true); }
  finally { greetingBusy = false; renderGreetingExtensions(); await loadGreeting(); }
}

async function loadVoicemails() {
  const params = new URLSearchParams();
  if (val('voicemail-extension')) params.set('extension', val('voicemail-extension'));
  if (val('voicemail-folder')) params.set('folder', val('voicemail-folder'));
  if (!quietRender) setLoading($('voicemail-list'), true);
  try {
    const data = await api(`/admin/api/voicemails?${params}`);
    const query = state.is_admin ? val('voicemail-search').toLowerCase() : '';
    // The messages name their mailbox (`101-13025550001`); the scope's extensions
    // are keys (`101@+13025550001`). Both are compared by mailbox, so the page shows
    // the messages of the extensions on the chosen number, and nothing else.
    const scoped = scopeExtensions();
    const selectedMailboxes = scoped ? new Set(scoped.map(x => extensionMailbox(x.key || x.extension))) : null;
    const messages = data.voicemails.filter(x =>
      (!selectedMailboxes || selectedMailboxes.has(String(x.mailbox))) &&
      `${x.caller_id} ${x.message} ${x.mailbox}`.toLowerCase().includes(query));
    $('voicemail-count').textContent = `${messages.length} message${messages.length === 1 ? '' : 's'}`;
    const groups = groupBy(messages, x => x.mailbox);
    paint('voicemail-list', Object.entries(groups).map(([mailbox, items]) => `
      <div class="acc-item open">
        <div class="acc-head">
          <span class="row-icon">✉</span>
          <div><h3 style="font-size:13px">Mailbox ${esc(extensionLabel(extensionKeyOfMailbox(mailbox)))} · ${esc(extensionName(extensionKeyOfMailbox(mailbox)))}</h3>
            <p style="font-size:11px;color:var(--text-3)">${items.filter(x => x.folder === 'inbox').length} new of ${items.length}</p></div>
          <span class="chev">›</span>
        </div>
        <div class="acc-body" style="padding:0 18px 16px">${items.map(x => `
          <div class="row" style="grid-template-columns:minmax(150px,1fr) minmax(220px,1.3fr) auto">
            <div><h3>${esc(x.caller_id)}</h3><p>${esc(fmtDate(x.received_at))} · ${fmtDuration(x.duration_seconds)}</p></div>
            <div style="display:flex;align-items:center;gap:10px">
              ${tag(x.folder, x.folder === 'inbox' ? 'warn' : x.folder === 'urgent' ? 'off' : '')}
              <audio controls preload="none" src="/admin/api/voicemails/${esc(x.mailbox)}/${esc(x.folder)}/${esc(x.message)}/file"></audio>
            </div>
            <div class="row-actions">
              ${x.folder === 'inbox' ? `<button class="btn ghost sm" data-read-voicemail="${esc(x.mailbox)}:${esc(x.folder)}:${esc(x.message)}">Mark read</button>` : ''}
              <button class="btn danger sm" data-delete-voicemail="${esc(x.mailbox)}:${esc(x.folder)}:${esc(x.message)}">Delete</button>
            </div>
          </div>`).join('')}</div>
      </div>`).join('') || empty('No voicemail messages', 'Enable voicemail on an extension and unanswered callers can leave a message.', '✉'));
    markStagger();
  } catch (error) {
    paint('voicemail-list', errorState('Voicemail could not be loaded', error.message, 'voicemails'));
    notify(error.message, true);
  } finally {
    setLoading($('voicemail-list'), false);
  }
}

async function voicemailAction(action, value) {
  const [mailbox, folder, message] = value.split(':');
  const suffix = action === 'read' ? '/read' : '';
  if (action === 'delete' && !confirm('Delete this voicemail permanently?')) return;
  try {
    await api(`/admin/api/voicemails/${mailbox}/${folder}/${message}${suffix}`, { method: action === 'read' ? 'POST' : 'DELETE' });
    notify(action === 'read' ? 'Voicemail marked as read' : 'Voicemail deleted');
    await loadVoicemails();
    await loadState();
  } catch (error) { notify(error.message, true); }
}

/* ---------------------------------------------------- 21. Call flow studio */
const FLOW_ICONS = { ivr: '⌨', business_hours: '◷', simultaneous: '⇉', sequential: '⇢', ring_group: '◎', extension: '⌁', voicemail: '✉', forward: '↗' };
const FLOW_TILES = { ivr: 'tile-ivr', business_hours: 'tile-hours', simultaneous: 'tile-ring', sequential: 'tile-seq', ring_group: 'tile-group', extension: 'tile-ext', voicemail: 'tile-vm', forward: 'tile-fwd' };
const FLOW_LABELS = { ivr: 'Phone menu', business_hours: 'Business hours', simultaneous: 'Simultaneous ring', sequential: 'Sequential ring', ring_group: 'Ring group', extension: 'Extension', voicemail: 'Voicemail', forward: 'Forward number' };
const flowLabel = type => FLOW_LABELS[type] || String(type || '').replaceAll('_', ' ');
/* Shown if the server has not sent its own wording yet; the server default is
   the same sentence and stays the one that reaches the caller. */
const IVR_FALLBACK_PROMPT = 'Welcome to EngineerIP. Please enter the extension you wish to reach.';

/* ------------------------------------------------- 21a. Flow targets */
/* Numbers, extensions and groups all get a call flow. Numbers stay in
   state.call_routes (their own API contract), the other two in
   state.routing_flows, and the builder treats them identically. */
const flowKey = (type, target) => `${type}:${target}`;
function flowTargetParts(raw) {
  const [type, ...rest] = String(raw || '').split(':');
  return { type, target: rest.join(':') };
}
/* Call flows describe one customer's lines, so the builder always works inside
   a customer: a customer session is that customer, an administrator picks one. */
function routingOwner() {
  if (!state.is_admin) return Number(state.user_id) || null;
  return scopeOwner;
}

function flowOwnerId() {
  if (!state.is_admin) return routingOwner();
  const { type, target } = flowTargetParts($('route-target')?.value);
  if (type === 'number') return (state.phone_numbers || []).find(x => x.number === target)?.owner_user_id ?? routingOwner();
  if (type === 'extension') return (state.extensions || []).find(x => (x.key || x.extension) === target)?.owner_user_id ?? routingOwner();
  if (type === 'group') return (state.groups || []).find(x => String(x.id) === String(target))?.owner_user_id ?? routingOwner();
  return routingOwner();
}
function routeTargets() {
  const targets = [];
  const owner = routingOwner();
  // The journey belongs to the main number: it is the one the engine runs when
  // the line rings, and it is what carries menus, hours, voicemail and
  // forwarding. A desk keeps a smaller flow of its own - ring, then take a
  // message - and groups stay in the list below.
  const mine = row => !state.is_admin || owner === null || row.owner_user_id === owner;
  (state.phone_numbers || []).filter(x => x.active && mine(x)).forEach(x => targets.push({
    key: flowKey('number', x.number), section: 'Main numbers', type: 'number', target: String(x.number),
    label: `Main line ${x.number} — incoming journey`,
  }));
  (state.extensions || []).filter(x => x.active && mine(x)).forEach(x => targets.push({
    key: flowKey('extension', x.key || x.extension), section: 'Extensions', type: 'extension', target: x.key || x.extension,
    label: `${extensionLabel(x.extension)} — ${x.display_name || 'Extension'}`,
  }));
  (state.groups || []).filter(mine).forEach(group => targets.push({
    key: flowKey('group', group.id), section: 'Groups', type: 'group', target: String(group.id),
    label: `${group.name} — ${group.members.length} member${group.members.length === 1 ? '' : 's'}`,
  }));
  return targets;
}

/* Every flow that belongs to one owner, in the shape the pickers expect. */
function allFlowsFor(ownerUserId) {
  const owns = row => ownerUserId === undefined || row.owner_user_id === ownerUserId;
  return [
    ...(state.call_routes || []).filter(row => owns(row)).map(row => ({
      key: flowKey('number', row.phone_number), type: 'number', target: row.phone_number,
      name: row.name || 'Main call flow', nodes: row.route?.nodes || [], owner_user_id: row.owner_user_id, active: row.active,
    })),
    ...(state.routing_flows || []).filter(row => owns(row)).map(row => ({
      key: flowKey(row.target_type, row.target), type: row.target_type, target: String(row.target),
      name: row.name || (row.target_type === 'group' ? 'Group call flow' : 'Extension call flow'),
      nodes: row.route?.nodes || [], owner_user_id: row.owner_user_id, active: row.active,
    })),
  ];
}

function savedFlowFor(type, target) {
  if (type === 'number') return (state.call_routes || []).find(row => row.phone_number === target);
  return (state.routing_flows || []).find(row => row.target_type === type && String(row.target) === String(target));
}
function renderRouteTargets(preferred) {
  const select = $('route-target');
  if (!select) return '';
  // Compatibility select, kept in sync with the visible workflow chooser.
  // Both roles use the same searchable number/extension cards.
  if (!state.is_admin) { select.innerHTML = ''; return ''; }
  const prior = preferred ?? select.value;
  const targets = routeTargets().filter(t => t.type === routingMode || (t.type === 'group' && t.key === preferred));
  const sections = ['Main numbers', 'Extensions', 'Groups'].filter(section => targets.some(t => t.section === section));
  select.innerHTML = sections.map(section => `<optgroup label="${section}">${targets.filter(t => t.section === section)
    .map(t => `<option value="${esc(t.key)}">${esc(t.label)}</option>`).join('')}</optgroup>`).join('');
  if (targets.some(t => t.key === prior)) select.value = prior;
  else if (targets.length) select.value = targets[0].key;
  else select.innerHTML = '<option value="">No target yet</option>';
  return select.value;
}

/* Who owns a target, for an administrator landing on the right customer. */
function flowTargetOwner(type, target) {
  if (type === 'number') return (state.phone_numbers || []).find(row => row.number === target)?.owner_user_id;
  if (type === 'extension') return (state.extensions || []).find(row => row.extension === target)?.owner_user_id;
  return (state.groups || []).find(row => String(row.id) === String(target))?.owner_user_id;
}

/* Open the exact workflow from any page; never redirect a number to its desk.
   Confirm before discarding a draft, and follow the target's customer scope. */
function focusRouteTarget(key) {
  if (!key || key === currentFlowKey()) return;
  if (!allowRoutingNavigation()) return;
  const { type, target } = flowTargetParts(key);
  const number = type === 'number' ? String(target) : numberAnsweredBy(target);
  const resolved = key;
  routingMode = type === 'extension' ? 'extension' : 'number';
  if (state.is_admin) {
    // The scope follows the target: its customer, then the number it answers.
    const picked = flowTargetParts(resolved);
    const owner = flowTargetOwner(picked.type, picked.target);
    if (owner) scopeOwner = Number(owner);
    if (picked.type === 'number') customerNumber = String(picked.target);
    if (picked.type === 'extension') {
      const line = (state.extensions || []).find(x => String(x.extension) === String(picked.target))?.number;
      if (line) customerNumber = String(line);
    }
    renderScopeBars();
    renderRouteTargets(resolved);
    applyFlowTarget(resolved);
  } else {
    // The customer's pickers follow: the number they were sent to, then the
    // extension's workflow.
    if (number) customerNumber = number;
    renderCustomerRoutePickers(resolved);
    applyFlowTarget(resolved);
  }
  renderGroups();
}

/* One exact target, independent of the compatibility selects. Both roles use
   the searchable chooser; external links can also open an owned workflow. */
let flowTargetKey = '';
let routingMode = 'number';
let deskRingSources = null;
let routingDirty = false;
const routingSearch = {number:'', extension:''};
const routingLastTarget = new Map();

function currentFlowKey() {
  return flowTargetKey;
}

/* The name shown on the canvas's incoming-call node. */
function flowEntryLabel(type, target) {
  if (type === 'number') return `Main line ${target} — incoming journey`;
  if (state.is_admin) {
    const select = $('route-target');
    if (select && select.value === flowTargetKey) return select.selectedOptions[0]?.textContent || String(target);
  }
  if (type === 'extension') {
    const row = (state.extensions || []).find(x => String(x.extension) === String(target));
    return `${target}${row?.display_name ? ` — ${row.display_name}` : ''}`;
  }
  if (type === 'group') {
    const group = (state.groups || []).find(g => String(g.id) === String(target));
    return `${group?.name || 'Group'} (group)`;
  }
  return String(target || '');
}

function applyFlowTarget(key) {
  const changed = flowTargetKey !== (key || '');
  routingDirty = false;
  flowTargetKey = key || '';
  const { type, target } = flowTargetParts(flowTargetKey);
  if (type) routingMode = type === 'extension' ? 'extension' : 'number';
  deskRingSources = null;
  if (flowTargetKey) routingLastTarget.set(`${routingOwner()}:${routingMode}`, flowTargetKey);
  const saved = flowTargetKey ? savedFlowFor(type, target) : null;
  // A draft must not share nested IVR mappings or destination arrays with state.
  flowNodes = JSON.parse(JSON.stringify(saved?.route?.nodes || []));
  // Never re-label a button that is mid-save or showing its confirmation.
  const save = $('save-route');
  if (save && !saveFlowBusy && (changed || save.dataset.state !== 'saved')) {
    setSaveFlowState(canDesignFlows() ? 'ready' : 'blocked');
  }
  const entry = $('flow-entry-number');
  if (entry) {
    entry.textContent = flowTargetKey
      ? (flowEntryLabel(type, target) || flowTargetKey)
      : (state.is_admin ? 'Choose a main line, extension or group' : 'Choose the main line or a desk');
  }
  renderRoutingMode();
  renderFlowNodes();
  renderFlowPalette();
  renderIvrHint();
}

function renderFlow(preferred) {
  if (!preferred && routingDirty && flowTargetKey) {
    const {type, target} = flowTargetParts(flowTargetKey);
    const owner = flowTargetOwner(type, target);
    if ((!state.is_admin || Number(owner) === Number(routingOwner())) && (type !== 'number' || target === chosenCustomerNumber())) return;
  }
  if (saveFlowBusy) return;
  if (preferred) routingMode = flowTargetParts(preferred).type === 'extension' ? 'extension' : 'number';
  if (!routingResources().length) { applyFlowTarget(''); return; }
  if (state.is_admin) {
    if (!$('route-target')) return;
    const wanted = preferred || (routingMode === 'number' ? flowKey('number', chosenCustomerNumber()) : undefined);
    applyFlowTarget(renderRouteTargets(wanted));
    return;
  }
  applyFlowTarget(renderCustomerRoutePickers(preferred));
}

/* --- The customer's navigation: number → the extension answering it. --- */
function numberRow(number) {
  return (state.phone_numbers || []).find(x => String(x.number) === String(number));
}

/* Every extension the customer can edit a workflow for. A number is only the
   way in: the workflow belongs to the extension that answers it, and the
   customer's own list is what they choose from. */
function extensionsForNumber(number) {
  // The extensions on one number: the workflow of each one belongs to it.
  const mine = (state.extensions || []).filter(x => x.active && String(x.number) === String(number)
    && (!state.is_admin || x.owner_user_id === routingOwner()));
  return { all: mine, answered: extensionAnsweringNumber(number) };
}

/* The extension that answers a number, for a call routed from elsewhere. */
function extensionAnsweringNumber(number) {
  if (!number) return '';
  const row = numberRow(number);
  if (row?.inbound_extension) return String(row.inbound_extension);
  const account = (state.sip_accounts || []).find(x => String(x.phone_number) === String(number) && x.extension);
  return account ? String(account.extension) : '';
}

/* The number an extension answers, so the pickers can follow a flow opened from
   the extensions or numbers page. */
function numberAnsweredBy(extension) {
  // A spare number has no extension yet, so an empty key must not match it.
  if (!extension) return '';
  const row = (state.phone_numbers || []).find(x => String(x.inbound_extension) === String(extension));
  if (row) return String(row.number);
  const account = (state.sip_accounts || []).find(x => String(x.extension) === String(extension) && x.phone_number);
  return account ? String(account.phone_number) : '';
}

function renderCustomerRoutePickers(preferred) {
  const extensionSelect = $('route-extension');
  if (!extensionSelect) return '';
  // The number is the one on the scope bar. Its journey answers the line; each
  // desk below it owns only its no-answer behaviour.
  const effectiveNumber = chosenCustomerNumber();
  if (!state.is_admin) {
    customerNumber = effectiveNumber;
    renderScopeBars();
  }
  const all = (state.extensions || []).filter(x => x.active);
  const deskOption = x => `<option value="${esc(flowKey('extension', x.key || x.extension))}">${esc(extensionLabel(x.key || x.extension))} — ${esc(x.display_name || 'Desk')}</option>`;
  const options = routingMode === 'extension' ? all.map(deskOption) : (effectiveNumber
    ? [`<option value="${esc(flowKey('number', effectiveNumber))}">${esc(effectiveNumber)} — number flow</option>`] : []);
  extensionSelect.innerHTML = options.join('') || '<option value="">No number selected yet</option>';

  const wanted = String(preferred || flowTargetKey || '');
  const known = options.length && [...extensionSelect.options].map(option => option.value);
  const effective = known && known.includes(wanted)
    ? wanted
    : (known[0] || '');
  extensionSelect.value = effective;
  return effective;
}

function renderGroups() {
  const host = $('group-list');
  if (!host) return;
  const owner = state.is_admin ? routingOwner() : null;
  const groups = (state.groups || []).filter(group => !state.is_admin || owner === null || group.owner_user_id === owner);
  const editing = flowTargetParts(currentFlowKey());
  const rows = groups.map(group => {
    const active = editing.type === 'group' && String(editing.target) === String(group.id);
    const flow = savedFlowFor('group', group.id);
    return `<div class="row${active ? ' selected' : ''}">
      <span class="row-icon">◎</span>
      <div><h3>${esc(group.name)}</h3><p>${group.members.length ? group.members.map(ext => esc(extensionLabel(ext))).join(' · ') : 'No members yet'} · rings for ${group.timeout}s</p></div>
      <div class="tags">${tag('Department', 'info')}${group.active ? '' : tag('Paused', 'off')}</div>
      <div class="row-actions">
        <button class="btn ghost sm" data-edit-group="${group.id}">Edit</button>
        <button class="btn danger sm" data-delete-group="${group.id}">Delete</button>
      </div>
    </div>`;
  }).join('');
  host.innerHTML = rows || empty(
    state.is_admin && owner === null ? 'Choose a customer' : 'No groups yet',
    state.is_admin && owner === null
      ? 'Pick the customer whose groups you want to see or change.'
      : 'A group rings its members together and can carry its own call flow.',
    '◎',
  );
}

/* Ring steps can target a saved group; picking one fills in its members. */
function flowGroupOptions(selected = '') {
  // Only groups belonging to the target's owner: a ring step may not use
  // somebody else's group, and validation rejects it if it does.
  const owner = flowOwnerId();
  const groups = state.is_admin && owner ? (state.groups || []).filter(g => g.owner_user_id === owner) : (state.groups || []);
  return `<option value="">Individual extensions</option>${groups.map(group =>
    `<option value="${group.id}" ${String(selected) === String(group.id) ? 'selected' : ''}>${esc(group.name)} — ${group.members.length} member${group.members.length === 1 ? '' : 's'}</option>`).join('')}`;
}

/* What each kind of flow may carry. The journey - menu, hours, rings,
   voicemail, forwarding - belongs to the main number's flow, because that is
   the flow the engine runs for its calls. A desk's flow is its no-answer
   policy: ring the desk, then its mailbox. A menu or a forward on a desk is
   not a smaller journey; it is a step nothing will ever run. */
const DESK_NODE_TYPES = new Set(['extension', 'voicemail', 'forward']);
function nodeTypeAllowed(kind, targetType = flowTargetParts(currentFlowKey()).type) {
  return targetType !== 'extension' || DESK_NODE_TYPES.has(kind);
}
function syncIvrMapMode() {
  const mode = document.querySelector('[data-map-mode]');
  const rows = document.getElementById('ivr-map-rows');
  const show = !!mode && mode.value === 'keys';
  if (rows) rows.hidden = !show;
  document.querySelectorAll('[data-add-map]').forEach(button => { button.hidden = !show; });
}
document.getElementById('flow-config-fields')?.addEventListener('click', event => {
  if (event.target.closest('[data-add-map]')) {
    const rows = document.getElementById('ivr-map-rows');
    const mode = document.querySelector('[data-map-mode]');
    if (mode) mode.value = 'keys';
    if (rows) rows.insertAdjacentHTML('beforeend', ivrMapRow());
    syncIvrMapMode();
    return;
  }
  const remove = event.target.closest('[data-remove-map]');
  if (remove) remove.closest('.map-row')?.remove();
});
document.getElementById('flow-config-fields')?.addEventListener('change', event => {
  if (event.target.matches('[data-map-mode]')) syncIvrMapMode();
  if (event.target.matches('[name=group_id]')) {
    const group = (state.groups || []).find(group => String(group.id) === event.target.value);
    if (group) document.querySelectorAll('#flow-config-fields [name=extensions]').forEach(input => { input.checked = group.members.includes(input.value); });
  }
});

function renderFlowPalette() {
  const { type } = flowTargetParts(currentFlowKey());
document.querySelectorAll('[data-node-type]').forEach(button => {
    const allowed = nodeTypeAllowed(button.dataset.nodeType, type);
    button.hidden = !allowed;
    button.draggable = allowed;
  });
  const hint = $('palette-logic-hint');
  if (hint) {
    hint.textContent = type === 'extension'
      ? 'Ring devices and handle unanswered calls here. Business hours and IVR belong to Number flow.'
      : '';
    hint.hidden = !hint.textContent;
  }
}

function routingResources(mode = routingMode) {
  const owner = routingOwner();
  if (state.is_admin && owner === null) return [];
  const owns = row => !state.is_admin || Number(row.owner_user_id) === Number(owner);
  return (mode === 'number' ? state.phone_numbers || [] : state.extensions || [])
    .filter(row => row.active && owns(row)).map(row => {
      const target = mode === 'number' ? String(row.number) : String(row.key || row.extension);
      return {key:flowKey(mode, target), target, row,
        title:mode === 'number' ? target : `Extension ${extensionDigitsOf(target)}`,
        name:mode === 'number' ? (row.description || 'Business number') : (row.display_name || 'Unnamed extension'),
        detail:mode === 'number' ? 'Incoming number' : `Primary number ${row.number || 'not assigned'}`};
    });
}

function allowRoutingNavigation() {
  if (saveFlowBusy) { notify('Please wait for this workflow to finish saving', true); return false; }
  if (routingDirty && !confirm('Discard unsaved changes to this workflow?')) return false;
  routingDirty = false;
  return true;
}

function renderRoutingChoices() {
  const host = $('routing-workflow-options');
  if (!host) return;
  const resources = routingResources();
  const query = (routingSearch[routingMode] || '').trim().toLowerCase();
  const compact = text => String(text).toLowerCase().replace(/[^a-z0-9]/g, '');
  const matches = resources.filter(item => !query || `${item.title} ${item.name} ${item.detail}`.toLowerCase().includes(query)
    || (compact(query) && compact(`${item.target} ${item.row.number || ''}`).includes(compact(query))));
  const selected = currentFlowKey();
  const tabKey = matches.some(item => item.key === selected) ? selected : matches[0]?.key;
  host.innerHTML = matches.map(item => {
    const saved = savedFlowFor(routingMode, item.target);
    const status = saved ? saved.active === false || saved.active === 0 ? 'Paused' : 'Saved flow' : 'Default';
    return `<button type="button" role="option" aria-selected="${item.key === selected}" tabindex="${item.key === tabKey ? '0' : '-1'}" data-workflow-key="${esc(item.key)}" ${saveFlowBusy ? 'disabled' : ''}>
      <span class="workflow-choice-icon" aria-hidden="true">${routingMode === 'number' ? '☎' : '⌁'}</span>
      <span class="workflow-choice-copy"><b>${esc(item.title)}</b><span>${esc(item.name)}</span>${routingMode === 'extension' ? `<small>${esc(item.detail)}</small>` : ''}</span>
      <span class="workflow-choice-state"><span>${status}</span><i aria-hidden="true">${item.key === selected ? '✓' : ''}</i></span>
    </button>`;
  }).join('');
  $('routing-workflow-count').textContent = `${matches.length}${query ? ` of ${resources.length}` : ''} ${routingMode === 'number' ? 'number' : 'extension'}${matches.length === 1 ? '' : 's'}`;
  const empty = $('routing-no-results');
  empty.hidden = matches.length > 0;
  empty.textContent = resources.length ? 'No matches. Try a different number, extension or name.'
    : state.is_admin && routingOwner() === null ? 'Choose a customer to see their workflows.'
    : routingMode === 'number' ? 'No active numbers yet. Assign a number before setting up its flow.'
    : 'No active extensions yet. Add an extension before setting up call handling.';
}

function renderRoutingMode() {
  const desk = routingMode === 'extension';
  const {type, target} = flowTargetParts(currentFlowKey());
  const item = routingResources().find(item => item.key === currentFlowKey());
  const valid = !!item || type === 'group';
  $('page-routing').dataset.flowMode = routingMode;
  $('page-routing').dataset.hasTarget = String(valid);
  document.querySelectorAll('[data-routing-mode]').forEach(button => {
    const active = button.dataset.routingMode === routingMode;
    button.setAttribute('aria-selected', String(active));
    button.tabIndex = active ? 0 : -1;
  });
  for (const mode of ['number', 'extension']) {
    const count = routingResources(mode).length;
    $(`${mode}-flow-count`).textContent = `${count} ${mode === 'number' ? 'number' : 'extension'}${count === 1 ? '' : 's'}`;
  }
  $('routing-workspace').setAttribute('aria-labelledby', desk ? 'extension-flow-tab' : 'number-flow-tab');
  $('routing-editor-kicker').textContent = desk ? 'EXTENSION CALL HANDLING' : 'NUMBER FLOW';
  $('routing-editor-title').textContent = item ? `${item.title}${desk ? ` · ${item.name}` : ''}` : type === 'group' ? flowEntryLabel(type, target) : 'Choose a workflow';
  $('routing-selected-meta').textContent = item ? (desk ? item.detail : item.name) : '';
  $('routing-editor-description').textContent = desk
    ? 'Ring device → No answer → Voicemail or forwarding'
    : 'Business hours → IVR → Department or extension → Fallback';
  $('routing-choose-title').textContent = desk ? 'Choose an extension' : 'Choose a number';
  $('routing-target-caption').textContent = desk ? 'Extension' : 'Number';
  $('routing-editor-empty').hidden = valid;
  const input = $('routing-workflow-search');
  input.placeholder = desk ? 'Search by extension, name or primary number' : 'Search by number or label';
  input.setAttribute('aria-label', desk ? 'Search extensions' : 'Search numbers');
  input.value = routingSearch[routingMode] || '';
  renderRoutingChoices();
  if (!saveFlowBusy) $('save-route').disabled = !valid;
}

function markRoutingDirty() {
  routingDirty = true;
  setSaveFlowState('ready', 'Unsaved changes — save to apply to incoming calls');
}

function addRoutingStep(kind) {
  if (!canDesignFlows() || routingMode === 'extension') return;
  const existing = flowNodes.findIndex(node => node.type === kind);
  if (['business_hours', 'ivr', 'voicemail', 'forward'].includes(kind) && existing >= 0) {
    openFlowConfig(existing);
    return;
  }
  if (['voicemail', 'forward'].includes(kind)) {
    const fallbackIndex = flowNodes.findIndex(node => ['voicemail', 'forward'].includes(node.type));
    if (fallbackIndex >= 0) {
      if (!confirm('Replace the existing number fallback with this action?')) return;
      flowNodes[fallbackIndex] = flowStepDefaults({type:kind, configured:false});
      markRoutingDirty(); renderFlowNodes(); openFlowConfig(fallbackIndex);
      return;
    }
  }
  const rank = type => ({business_hours:0, ivr:1, extension:2, simultaneous:2, sequential:2, ring_group:2, voicemail:3, forward:3}[type] ?? 2);
  let index = flowNodes.findIndex(node => rank(node.type) > rank(kind));
  if (index < 0) index = flowNodes.length;
  const node = flowStepDefaults({type:kind, configured:false});
  flowNodes.splice(index, 0, node);
  markRoutingDirty();
  renderFlowNodes();
  openFlowConfig(index);
}

function directRingSources(key) {
  const owner = flowOwnerId();
  return (state.phone_numbers || []).filter(number => number.active && (!state.is_admin || Number(number.owner_user_id) === Number(owner))).filter(number => {
    const flow = savedFlowFor('number', number.number);
    if (!flow) return String(number.inbound_extension) === key;
    return (flow.route?.nodes || []).some(node => {
      if (node.enabled === false) return false;
      if (node.type === 'extension') return node.extension === key;
      if (!['ring_group','simultaneous','sequential'].includes(node.type)) return false;
      const group = (state.groups || []).find(group => String(group.id) === String(node.group_id));
      return (node.extensions?.length ? node.extensions : group?.members || []).includes(key);
    });
  }).map(number => number.number);
}

function renderDeskHandling() {
  const {target:key} = flowTargetParts(currentFlowKey());
  const row = (state.extensions || []).find(row => String(row.key || row.extension) === key);
  if (!row) {
    $('flow-nodes').innerHTML = '<div class="routing-blank"><h3>Choose an extension</h3><p>Add a desk to this customer to configure its incoming calls.</p></div>';
    return;
  }
  const ring = flowNodes.find(node => node.type === 'extension' && node.extension === key) || {};
  const vm = flowNodes.find(node => node.type === 'voicemail' && node.enabled !== false);
  const nextDesk = flowNodes.find(node => node.type === 'extension' && node.extension !== key);
  const forward = flowNodes.find(node => node.type === 'forward');
  const action = ring.no_answer || (nextDesk ? 'extension' : vm ? 'voicemail' : forward ? 'forward' : row.voicemail_enabled ? 'voicemail' : 'hangup');
  const checked = deskRingSources || directRingSources(key);
  const owner = flowOwnerId();
  const numbers = (state.phone_numbers || []).filter(number => number.active && (!state.is_admin || Number(number.owner_user_id) === Number(owner)));
  const choices = [['voicemail','Send to voicemail'],['extension','Forward to another extension'],['forward','Forward to an external number'],['hangup','End the call']];
  $('flow-canvas').classList.add('has-nodes');
  $('flow-nodes').innerHTML = `<div class="desk-editor">
    <div class="desk-policy">
      <section class="handling-card"><header><span class="handling-step">01</span><div><h4>Ring this device</h4><p>All registered phones for this extension.</p></div><label class="routing-toggle"><input id="desk-ring-enabled" type="checkbox" ${ring.ring_enabled !== false ? 'checked' : ''}><span>Ring device</span></label></header>
        <div class="handling-body"><label class="field">Ring for<select id="desk-ring-timeout">${[5,10,15,20,25,30,45,60,90,120,...(ring.timeout && ![5,10,15,20,25,30,45,60,90,120].includes(Number(ring.timeout)) ? [Number(ring.timeout)] : [])].sort((a,b)=>a-b).map(seconds => `<option value="${seconds}" ${Number(ring.timeout || 25) === seconds ? 'selected' : ''}>${seconds} seconds</option>`).join('')}</select></label><p class="routing-field-note" id="desk-ring-note">When ringing is off, the no-answer action runs immediately. A shorter number-workflow timer caps this setting.</p></div>
      </section>
      <div class="handling-connector"><span>↓</span> No answer or device unavailable</div>
      <section class="handling-card"><header><span class="handling-step">02</span><div><h4>Choose what happens next</h4><p>A clear ending, never a dead end.</p></div></header>
        <div class="handling-body"><label class="field">No-answer action<select id="desk-no-answer">${choices.map(([value,label]) => `<option value="${value}" ${action === value ? 'selected' : ''}>${label}</option>`).join('')}</select></label>
          <div data-desk-action="voicemail"><div class="routing-inline-note">✉ Messages go to <b>${esc(extensionLabel(key))}</b>'s private mailbox.</div><label class="field">Mailbox PIN<input id="desk-mailbox-pin" type="password" inputmode="numeric" autocomplete="new-password" pattern="[0-9]{4,10}" maxlength="10" value="${esc(vm?.pin || '')}" placeholder="Keep existing PIN"></label><p class="routing-field-note">On your IP phone, set the voicemail access number/code to <b>*97</b> (not the PIN). Dial *97 from this extension, then enter this PIN when prompted. Upload a personal greeting in <b>Voicemail → Personal voicemail greeting</b>, or dial <b>*97</b> from this desk to record it. Without a personal greeting, callers hear the automated greeting.</p></div>
          <div data-desk-action="extension"><label class="field">Forward to extension<select id="desk-next-extension"><option value="">Choose an extension</option>${flowExtensionOptions(nextDesk?.extension || '')}</select></label><label class="field">Forward ring for (seconds)<input id="desk-next-timeout" type="number" min="5" max="120" value="${Number(nextDesk?.timeout || 25)}" required></label><p class="routing-field-note">One forwarding round. The destination desk's shorter timer still applies.</p></div>
          <div data-desk-action="forward"><label class="field">Forward to number<input id="desk-forward-number" type="tel" value="${esc(forward?.phone || '')}" placeholder="+13025550123" pattern="\\+[1-9][0-9]{7,14}"></label><label class="field">Forward ring for (seconds)<input id="desk-forward-timeout" type="number" min="5" max="120" value="${Number(forward?.timeout || 25)}" required></label><p class="routing-field-note">Use international E.164 format. Carrier charges may apply.</p></div>
        </div>
      </section>
      <div class="routing-policy-note">Number-level fallback takes precedence when configured. This desk's policy follows it across assigned incoming numbers.</div>
    </div>
    <aside class="ring-sources"><div class="routing-eyebrow">CONNECTED NUMBERS</div><h4>Numbers that ring this desk</h4><p>Choose a primary line, a shared company number, or both. Each selected number adds this desk to its direct ring stage.</p><div class="ring-source-list">${numbers.map(number => `<label class="ring-source"><input type="checkbox" name="desk-ring-source" value="${esc(number.number)}" ${checked.includes(number.number) ? 'checked' : ''}><span><b>${esc(number.number)}</b><small>${String(row.number) === String(number.number) ? 'Primary number' : esc(number.description || 'Shared incoming number')}</small></span>${String(row.number) === String(number.number) ? '<span class="source-primary">PRIMARY</span>' : ''}</label>`).join('') || '<p>No active numbers assigned yet.</p>'}</div><div class="ring-source-footnote">Your primary number, SIP credentials and outbound caller ID stay unchanged.<br><br>Numbers with an IVR still follow their menu first; these checkboxes control the direct ring stage, not IVR key mappings.</div></aside>
  </div>`;
  $('desk-next-extension')?.querySelectorAll('option').forEach(option => { if (option.value === key) option.remove(); });
  syncDeskActionVisibility();
}

function syncDeskActionVisibility() {
  const action = $('desk-no-answer')?.value;
  document.querySelectorAll('[data-desk-action]').forEach(section => { section.hidden = section.dataset.deskAction !== action; });
}

function syncDeskHandling() {
  const {target:key} = flowTargetParts(currentFlowKey());
  if (!$('desk-ring-enabled')) return false;
  const action = $('desk-no-answer').value;
  const timeout = Number($('desk-ring-timeout').value);
  const nodes = [{type:'extension', extension:key, timeout, ring_enabled:$('desk-ring-enabled').checked, no_answer:action, configured:true, label:`Ring device ${$('desk-ring-enabled').checked ? 'on' : 'off'} · ${timeout}s`}];
  if (action === 'voicemail') {
    const pin = $('desk-mailbox-pin').value.trim();
    if (pin && !/^[0-9]{4,10}$/.test(pin)) { notify('The mailbox PIN must be 4 to 10 digits', true); return false; }
    nodes.push({type:'voicemail', mailbox:key, enabled:true, pin, configured:true, label:'Send to voicemail'});
  } else if (action === 'extension') {
    const destination = $('desk-next-extension').value;
    if (!destination || destination === key) { notify('Choose another extension for unanswered calls', true); return false; }
    const nextTimeout = Number($('desk-next-timeout').value);
    if (!Number.isInteger(nextTimeout) || nextTimeout < 5 || nextTimeout > 120) { notify('Forward ring time must be between 5 and 120 seconds', true); return false; }
    nodes.push({type:'extension', extension:destination, timeout:nextTimeout, configured:true, label:'Forward unanswered call'});
  } else if (action === 'forward') {
    const phone = $('desk-forward-number').value.trim();
    if (!/^\+[1-9]\d{7,14}$/.test(phone)) { notify('Use an international number, for example +13025550123', true); return false; }
    const forwardTimeout = Number($('desk-forward-timeout').value);
    if (!Number.isInteger(forwardTimeout) || forwardTimeout < 5 || forwardTimeout > 120) { notify('Forward ring time must be between 5 and 120 seconds', true); return false; }
    nodes.push({type:'forward', phone, timeout:forwardTimeout, configured:true, label:'Forward unanswered call'});
  }
  flowNodes = nodes;
  deskRingSources = [...document.querySelectorAll('[name="desk-ring-source"]:checked')].map(input => input.value);
  return true;
}

function renderFlowNodes() {
  const host = $('flow-nodes');
  if (!host) return;
  host.innerHTML = flowNodes.map((node, index) => `
    <div role="button" tabindex="0" aria-label="Configure ${esc(flowLabel(node.type))}" class="flow-node type-${esc(node.type)} ${node.configured ? 'configured' : ''}" draggable="${canDesignFlows()}" data-flow-index="${index}" style="--i:${Math.min(index, 8)}">
      <span class="icon ${FLOW_TILES[node.type] || 'tile-ext'}">${FLOW_ICONS[node.type] || '◇'}</span>
      <div class="copy"><b>${esc(flowLabel(node.type))}</b><small>${esc(node.label || (canDesignFlows() ? 'Click to configure this step' : 'Step in this call flow'))}</small></div>
      <span class="step">${String(index + 1).padStart(2, '0')}</span>
      ${canDesignFlows() ? `<button class="remove" data-remove-node="${index}" aria-label="Remove step">✕</button>` : ''}
    </div>`).join('');
  $('flow-canvas').classList.toggle('has-nodes', flowNodes.length > 0);
  if (routingMode === 'extension') renderDeskHandling();
}

/* The voices the platform can read a prompt in, from the server, so the list
   and the sound files stay one thing. */
function ivrVoiceOptions(selected) {
  const voices = (state.ivr_voices || []).length
    ? state.ivr_voices
    : [{ id: 'platform', label: 'English (US) — platform voice' }];
  return voices.map(voice => `<option value="${esc(voice.id)}" ${String(selected) === String(voice.id) ? 'selected' : ''}>${esc(voice.label)}</option>`).join('');
}

/* Past five extensions the operator's rule adds a menu to every flow; say so
   where the block lives instead of letting it appear unexplained. */
function renderIvrHint() {
  const hint = $('ivr-palette-hint');
  if (!hint) return;
  const owner = flowOwnerId();
  if (state.is_admin && !owner) {   // no customer chosen: nothing to count yet
    hint.hidden = true;
    hint.textContent = '';
    return;
  }
  const extensions = (state.extensions || []).filter(x => x.active && (!owner || x.owner_user_id === owner));
  const threshold = Number(state.ivr_auto_above || 5);
  if (extensions.length > threshold) {
    hint.textContent = `This account has ${extensions.length} extensions, so a phone menu is added to every main line automatically. Edit its text and voice here whenever you like.`;
    hint.hidden = false;
  } else {
    hint.hidden = true;
    hint.textContent = '';
  }
}

/* The phone number a flow belongs to: a number's own, an extension's line. A
   group can ring members on several lines, so it has no single line. */
function flowLineNumber() {
  const { type, target } = flowTargetParts(currentFlowKey());
  if (type === 'number') return String(target);
  if (type === 'extension') {
    return String((state.extensions || []).find(x => String(x.extension) === String(target))?.number || '');
  }
  return '';
}

/* A flow can only reach the extensions on its own number: typing 104 on a number
   reaches 104 on that same number, never another line's 104. */
function flowExtensionOptions(selected = []) {
  const values = Array.isArray(selected) ? selected : [selected];
  const owner = flowOwnerId();
  const line = flowLineNumber();
  const available = (state.is_admin && owner
    ? state.extensions.filter(x => x.owner_user_id === owner)
    : state.extensions);
  return available.filter(x => x.active).map(x =>
    `<option value="${esc(x.extension)}" ${values.includes(x.extension) ? 'selected' : ''}>${esc(extensionLabel(x.extension))} — ${esc(x.display_name || 'Extension')}${x.number ? ` · ${esc(x.number)}` : ''}</option>`).join('');
}

/* What a freshly added step should already contain. A ring step on a number
   starts with every device the customer owns, which is how their main line
   behaves: add an extension and its phone joins the ring. An extension step
   rings that device; a group step rings its members. */
function flowDestinationCards(selected = []) {
  const owner = flowOwnerId();
  return `<div class="routing-destination-grid">${(state.extensions || []).filter(row => row.active && (!state.is_admin || Number(row.owner_user_id) === Number(owner))).map(row => {
    const key = row.key || row.extension;
    return `<label class="routing-destination"><input type="checkbox" name="extensions" value="${esc(key)}" ${selected.includes(key) ? 'checked' : ''}><span><b>${esc(extensionLabel(key))} — ${esc(row.display_name || 'Desk')}</b><small>Primary line ${esc(row.number || 'Unassigned')}</small></span></label>`;
  }).join('')}</div>`;
}

function flowStepDefaults(node) {
  if (node?.type === 'ivr' && !node.prompt) {
    // The menu is usable the moment it is dropped in: the platform wording and
    // voice, and editing is what changes them.
    return {
      ...node, prompt: state.ivr_default_prompt || IVR_FALLBACK_PROMPT, voice: node.voice || 'platform',
      input_timeout: node.input_timeout || 6, attempts: node.attempts || 2, fallback: node.fallback || '',
    };
  }
  if (node?.type === 'extension' && !node.extension) {
    const { type, target } = flowTargetParts(currentFlowKey() || $('route-target')?.value);
    return {
      ...node,
      extension: type === 'extension' ? String(target) : '',
      timeout: node.timeout || 25,
    };
  }
  if (node?.type === 'voicemail' && !node.mailbox) {
    const { type, target } = flowTargetParts(currentFlowKey() || $('route-target')?.value);
    return { ...node, mailbox: type === 'extension' ? String(target) : '', enabled: node.enabled !== false, pin: node.pin || '' };
  }
  if (node?.type === 'ivr') {
    return { ...node, keys: Array.isArray(node.keys) ? node.keys : [] };
  }
  if (!['simultaneous', 'sequential', 'ring_group'].includes(node?.type)) return node;
  if ((node.extensions || []).length) return node;
  // The target is the workflow being edited, whichever picker opened it: the
  // administrator's list or the customer's main-line-then-desk pair.
  const { type, target } = flowTargetParts(currentFlowKey() || $('route-target')?.value);
  if (type === 'number') {
    // A new ring step must be configured explicitly, never silently all desks.
    return { ...node, extensions: [] };
  }
  if (type === 'extension') return { ...node, extensions: [target] };
  const group = (state.groups || []).find(x => String(x.id) === String(target));
  if (type === 'group' && group) return { ...node, extensions: [...group.members] };
  return node;
}

function ivrMapRow(entry = {}) {
  const keyOptions = ['1','2','3','4','5','6','7','8','9','0']
    .map(digit => `<option value="${digit}" ${String(entry.key) === digit ? 'selected' : ''}>${digit}</option>`).join('');
  return `<div class="map-row" style="display:flex;gap:8px;align-items:center;margin:6px 0">
    <select name="map_key" aria-label="Key">${keyOptions}</select>
    <span aria-hidden="true">→</span>
    <select name="map_target" aria-label="Destination"><option value="">Choose destination</option>${flowExtensionOptions(entry.target || '')}</select>
    <button type="button" class="icon-btn" data-remove-map aria-label="Remove mapping">✕</button>
  </div>`;
}

function openFlowConfig(index) {
  flowConfigIndex = index;
  const node = flowStepDefaults(flowNodes[index]);
  if (node && node !== flowNodes[index]) {
    flowNodes[index] = node;
    renderFlowNodes();
  }
  if (!node) return;
  const common = `<label class="field">Step label<input name="label" maxlength="80" value="${esc(node.label === 'Click to configure' ? '' : node.label || '')}"></label>`;
  let fields = '';
  if (node.type === 'business_hours') {
    fields = `<div class="field-row">
        <label class="field">Open time<input type="time" name="start" value="${esc(node.start || '09:00')}" required></label>
        <label class="field">Close time<input type="time" name="end" value="${esc(node.end || '17:00')}" required></label>
      </div>
      <label class="field">Business days<select name="days" multiple size="7">${['Mon','Tue','Wed','Thu','Fri','Sat','Sun']
        .map((day, i) => `<option value="${i + 1}" ${(node.days || [1,2,3,4,5]).includes(i + 1) ? 'selected' : ''}>${day}</option>`).join('')}</select>
        <small>Use Ctrl/Cmd to select multiple days.</small></label>`;
  } else if (['simultaneous', 'sequential', 'ring_group'].includes(node.type)) {
    fields = `<label class="field">Ring a saved group<select name="group_id">${flowGroupOptions(node.group_id)}</select>
        <small>Choosing a group fills in its members below; you can still adjust them for this step.</small></label>
      <div class="field"><span>Ring these extensions</span>${flowDestinationCards(node.extensions || [])}<small>Choose one or more desks from this customer's numbers.</small></div>
      <label class="field">Ring timeout (seconds)<input type="number" name="timeout" min="5" max="120" value="${node.timeout || 25}" required><small>${node.type === 'sequential' ? 'Per extension, in the selected order.' : 'All selected extensions ring together.'} A shorter extension call-handling timer takes priority.</small></label>`;
  } else if (node.type === 'extension') {
    const desk = flowTargetParts(currentFlowKey()).type === 'extension';
    fields = `<label class="field">Destination extension<select name="extension" required><option value="">Choose extension</option>${flowExtensionOptions(node.extension || '')}</select>
        <small>${desk ? 'The first step rings this desk itself; a later step is where an unanswered call is handed.' : 'The extension this step rings.'}</small></label>
      <label class="field">Ring timeout (seconds)<input type="number" name="timeout" min="5" max="120" value="${node.timeout || 25}" required>
        <small>Maximum ring time before moving on. A shorter destination desk timer takes priority; busy or unavailable devices can finish early.</small></label>`;
  } else if (node.type === 'voicemail') {
    fields = `<label class="field switch-line"><input type="checkbox" name="enabled" ${node.enabled !== false ? 'checked' : ''}> Take messages (voicemail on)</label>
      <label class="field">Voicemail mailbox<select name="mailbox" required><option value="">Choose mailbox</option>${flowExtensionOptions(node.mailbox || '')}</select></label>
      <label class="field">Mailbox PIN (4–10 digits)<input name="pin" inputmode="numeric" pattern="[0-9]{4,10}" maxlength="8" value="${esc(node.pin || '')}" placeholder="Leave empty to keep the stored PIN"></label>
      <p class="field-hint">Phone voicemail number/code: <b>*97</b>, not the PIN. Enter the PIN only after connecting. Dial <b>*97</b> from the mailbox's own phone to record or change it. Messages and greetings live in the mailbox until deleted.</p>`;
  } else if (node.type === 'forward') {
    fields = `<label class="field">Forward to E.164 number<input name="phone" type="tel" pattern="\\+[1-9][0-9]{7,14}" placeholder="+13025550123" value="${esc(node.phone || '')}" required></label>
      <label class="field">Ring timeout (seconds)<input type="number" name="timeout" min="5" max="120" value="${node.timeout || 25}" required></label>`;
  } else if (node.type === 'ivr') {
    const mapRows = (node.keys || []).map(entry => ivrMapRow(entry)).join('');
    fields = `<label class="field">Key mappings<select name="map_mode" data-map-mode>
        <option value="keys" ${(node.keys || []).length ? 'selected' : ''}>Press a key (1, 2, 3 …) for a destination</option>
        <option value="digits" ${(node.keys || []).length ? '' : 'selected'}>Callers type the full extension number</option>
      </select>
        <small>Mapped keys answer immediately; with no mappings the classic menu accepts full extension numbers.</small></label>
      <div class="map-rows" id="ivr-map-rows">${mapRows}</div>
      <button type="button" class="btn ghost sm" data-add-map>＋ Add key mapping</button>
      <label class="field">Prompt script (recording reference)<textarea name="prompt" rows="3" maxlength="400" required>${esc(node.prompt || '')}</textarea>
        <small>Reference text only — editing this does not synthesize audio. Install the matching recording for the chosen voice; otherwise callers hear the stock extension prompt.</small></label>
      <div class="field-row">
        <label class="field">Voice<select name="voice">${ivrVoiceOptions(node.voice)}</select></label>
        <label class="field">Input timeout (seconds)<input type="number" name="input_timeout" min="2" max="30" value="${node.input_timeout || 6}" required><small>Wait after the greeting and between digits. Each attempt has its own timeout.</small></label>
        <label class="field">Attempts<input type="number" name="attempts" min="1" max="5" value="${node.attempts || 2}" required></label>
      </div>
      <label class="field">Fallback extension<select name="fallback"><option value="">Continue with the steps below</option>${flowExtensionOptions(node.fallback || '')}</select>
        <small>Where a caller goes when no valid extension is entered. Leave it empty to run the rest of the flow.</small></label>`;
  }
  $('flow-config-title').textContent = `Configure ${flowLabel(node.type)}`;
  $('flow-config-fields').innerHTML = common + fields;
  if (node.type === 'ivr') syncIvrMapMode();
  openOverlay('flow-config-modal');
}

function saveFlowConfig(event) {
  event.preventDefault();
  const node = flowNodes[flowConfigIndex];
  const form = new FormData(event.target);
  if (!node) return closeOverlay('flow-config-modal');
  node.label = String(form.get('label') || '').trim();
  if (node.type === 'business_hours') {
    node.start = form.get('start');
    node.end = form.get('end');
    node.days = form.getAll('days').map(Number);
    if (!node.days.length) return notify('Select at least one business day', true);
    node.label = node.label || `${node.start}–${node.end} · ${node.days.length} days`;
  } else if (['simultaneous', 'sequential', 'ring_group'].includes(node.type)) {
    const groupId = String(form.get('group_id') || '');
    const group = (state.groups || []).find(x => String(x.id) === groupId);
    node.extensions = form.getAll('extensions');
    node.enabled = true;
    delete node.auto_expand; // explicit selection must never be auto-expanded
    node.timeout = Number(form.get('timeout'));
    if (group) node.group_id = groupId; else delete node.group_id;
    if (!node.extensions.length) return notify('Select at least one extension', true);
    node.label = node.label || `${group ? `${group.name} · ` : ''}${node.extensions.join(', ')} · ${node.timeout}s`;
  } else if (node.type === 'extension') {
    node.extension = form.get('extension');
    node.timeout = Number(form.get('timeout')) || 25;
    const deskKey = String(flowTargetParts(currentFlowKey()).type === 'extension' ? flowTargetParts(currentFlowKey()).target : '');
    node.label = !deskKey
      ? (node.label || `Extension ${node.extension}`)
      : (String(node.extension) === deskKey
        ? `Ring ${extensionDigitsOf(node.extension)} · ${node.timeout}s`
        : `If unanswered: ring ${extensionDigitsOf(node.extension)}`);
  } else if (node.type === 'voicemail') {
    node.mailbox = form.get('mailbox');
    node.enabled = form.get('enabled') === 'on';
    node.pin = String(form.get('pin') || '').trim();
    if (node.pin && !/^[0-9]{4,10}$/.test(node.pin)) return notify('The mailbox PIN must be 4 to 10 digits', true);
    node.label = node.enabled ? (node.label || `Mailbox ${node.mailbox}`) : 'Voicemail off';
  } else if (node.type === 'forward') {
    node.phone = form.get('phone');
    node.timeout = Number(form.get('timeout'));
    node.label = node.label || `${node.phone} · ${node.timeout}s`;
  } else if (node.type === 'ivr') {
    node.prompt = String(form.get('prompt') || '').trim().slice(0, 400) || state.ivr_default_prompt || IVR_FALLBACK_PROMPT;
    node.voice = String(form.get('voice') || 'platform');
    node.input_timeout = Number(form.get('input_timeout')) || 6;
    node.attempts = Number(form.get('attempts')) || 2;
    node.fallback = String(form.get('fallback') || '');
    const mode = String(form.get('map_mode') || 'digits');
    const mapKeys = form.getAll('map_key'), mapTargets = form.getAll('map_target');
    node.keys = mode === 'keys'
      ? mapKeys.map((key, index) => ({ key: String(key), target: String(mapTargets[index] || '') })).filter(row => row.target)
      : [];
    if (node.keys.length && new Set(node.keys.map(row => row.key)).size !== node.keys.length) {
      return notify('Each IVR key can be used only once', true);
    }
    node.label = node.keys.length
      ? node.keys.map(row => `Press ${row.key}`).join(' · ')
      : (node.label === 'Enter an extension' ? '' : node.label) || 'Enter an extension';
  }
  node.configured = true;
  markRoutingDirty();
  renderFlowNodes();
  closeOverlay('flow-config-modal');
  notify('Routing step configured');
}

/* ------------------------------------------------------ 22. Overlay engine */
function openOverlay(id) {
  const node = $(id);
  node.classList.add('open');
  node.setAttribute('aria-hidden', 'false');
}
function closeOverlay(id) {
  const node = $(id);
  node.classList.remove('open');
  node.setAttribute('aria-hidden', 'true');
}
/* Extension numbers are unique platform-wide, so the suggestion comes from the
   server rather than from whatever this session can see. */
async function prefillNextExtension() {
  const field = $('modal-fields')?.querySelector('[name=extension]');
  if (!field || editing?.extension) return;
  const number = $('modal-fields')?.querySelector('#extension-number')?.value || '';
  try {
    // Every number starts its own set at 101, so the suggestion is that line's
    // next free extension - never another line's 101.
    const { extension } = await api(`/admin/api/extensions/next${number ? `?number=${encodeURIComponent(number)}` : ''}`);
    if (!$('modal').classList.contains('open') || field.value) return;
    field.value = extension;
    field.placeholder = extension;
  } catch { /* the field stays editable by hand */ }
}

/* "Add extension" on a number card: the next extension of that very line. The
   dialog is a create - `create_on` carries the line, and nothing else. */
async function addExtensionToNumber(number) {
  const digits = await api(`/admin/api/extensions/next?number=${encodeURIComponent(number)}`).catch(() => null);
  openModal('extension', { create_on: number, suggested: digits?.extension || '' });
  if (!digits?.extension) prefillNextExtension();
}

function closeModal() {
  closeOverlay('modal');
  $('modal-form').reset();
  $('modal-save').hidden = false;
  $('modal-card').classList.remove('wide');
  editing = null;
  pendingFulfilRequest = null;
}

/* ------------------------------------------------- 23a. Groups & credentials */
function groupMemberOptions(item) {
  const owner = state.is_admin ? item?.owner_user_id : null;
  const available = state.is_admin && owner
    ? state.extensions.filter(x => x.owner_user_id === Number(owner))
    : state.extensions;
  const selected = item?.members || [];
  return available.filter(x => x.active).map(x => `<option value="${esc(x.extension)}" ${selected.includes(x.extension) ? 'selected' : ''}>${esc(extensionLabel(x.extension))} — ${esc(x.display_name || 'Extension')}${x.number ? ` · ${esc(x.number)}` : ''}</option>`).join('');
}

/* The credentials a device registers with. One sheet per extension: the whole
   set in a single table, every value copyable on its own or as one block ready
   to paste into a softphone, and the password rotatable without leaving it. */
let credentialSheet = null;   // { extension, credentials, rotating }

/* Where a phone registers, in one value: "sip.example.com:5060 · UDP". */
function registrationAddress(c) {
  if (!c.server) return 'Ask EIP for your registration host';
  return `${c.server}:${c.port} · ${String(c.transport || 'udp').toUpperCase()}`;
}

/* What a person actually types into a phone, in the order they type it. */
function credentialLines(c) {
  return [
    `Extension: ${extensionLabel(c.extension)}`,
    `SIP username: ${c.sip_username}`,
    `SIP password: ${c.sip_password}`,
    ...(c.webrtc_enabled ? [`Browser softphone username: ${c.webrtc_sip_username}`] : []),
    `Registration server: ${c.server ? `${c.server}:${c.port}` : 'ask EIP for your registration host'}`,
    `Transport: ${String(c.transport || 'udp').toUpperCase()}`,
    `Number: ${(c.numbers || []).join(', ') || 'none assigned yet'}`,
  ].join('\n');
}

function credentialSheetBody({ credentials: c, rotating }) {
  const source = c.registration === 'device'
    ? `Device account${c.device_label ? ` · ${esc(c.device_label)}` : ''}`
    : 'This extension';
  const rows = [
    ['Extension', extensionLabel(c.extension), false],
    ['SIP username', c.sip_username, true],
    ['SIP password', c.sip_password, true],
    // The browser softphone signs in on its own identity - the plain one
    // belongs to desk phones and Zoiper. Shown only when this extension
    // answers in the browser; the softphone fills it in on its own.
    ...(c.webrtc_enabled ? [['Browser softphone username', c.webrtc_sip_username, true]] : []),
    ['Registration server', c.server ? `${c.server}:${c.port} · ${String(c.transport || 'udp').toUpperCase()}` : 'Ask EIP for your registration host', true],
    ['Numbers', (c.numbers || []).join(', ') || 'None assigned yet', false],
    ['Answers calls to', (c.answers || []).join(', ') || 'No number rings this yet. Set it as a number\'s incoming extension on the Numbers page.', false],
  ];
  return `<div class="cred-sheet">
    <div class="cred-identity">
      <span class="ws-glyph">${esc(extensionDigitsOf(c.extension))}</span>
      <div><b>${esc(c.display_name || `Extension ${extensionDigitsOf(c.extension)}`)}</b>
        <small>Register a phone or softphone with these ${rows.filter(row => row[2]).length} values · password from ${esc(source.toLowerCase())}${c.managed_address ? '' : ' — this is the console\'s own address, ask EIP for the public one'}</small></div>
      <span class="tag ${c.active ? 'on' : 'off'}">${c.active ? 'Active' : 'Disabled'}</span>
    </div>
    <table class="cred-table">
      <tbody>${rows.map(([label, value, copyable]) => `
        <tr><th>${esc(label)}</th>
          <td><code>${esc(String(value ?? '—'))}</code></td>
          <td class="cred-copy">${copyable ? `<button class="btn ghost sm" type="button" data-copy-value="${esc(String(value))}" data-copy-label="${esc(label)}">Copy</button>` : ''}</td>
        </tr>`).join('')}</tbody>
    </table>
    <div class="cred-actions">
      ${c.webrtc_enabled ? `<button class="btn primary sm" type="button" data-softphone="${esc(c.key || c.extension)}" title="Open a softphone window signed in as this extension">Open softphone</button>` : ''}
      <button class="btn ghost sm" type="button" data-cred-copy-all>Copy everything</button>
      <button class="btn ghost sm" type="button" data-cred-rotate="${esc(c.extension)}" aria-expanded="${rotating ? 'true' : 'false'}">${rotating ? 'Cancel' : 'Change password'}</button>
      <small>Anyone with these can place calls as this extension.</small>
    </div>
    <div class="cred-rotate" ${rotating ? '' : 'hidden'}>
      <label class="field">New SIP password
        <input type="text" id="cred-new-password" autocomplete="new-password" placeholder="Leave blank to generate a strong one"></label>
      <div class="cred-rotate-actions">
        <button class="btn primary sm" type="button" data-cred-save="${esc(c.extension)}">Save password</button>
        <button class="btn ghost sm" type="button" data-cred-generate="${esc(c.extension)}">Generate a strong one</button>
        <small>${c.registration === 'device'
          ? 'This device account is what Asterisk authenticates, so its password is the one that changes.'
          : 'Registered phones keep their current session until they register again with the new password.'}</small>
      </div>
    </div>
  </div>`;
}

function paintCredentialSheet() {
  const sheet = credentialSheet;
  if (!sheet) return;
  showSecret({
    title: `Extension ${extensionLabel(sheet.credentials.extension)} credentials`,
    subtitle: 'Everything a phone needs, in one place',
    body: credentialSheetBody(sheet),
  });
}

async function showExtensionCredentials(extension) {
  try {
    const { credentials } = await api(`/admin/api/extensions/${encodeURIComponent(extension)}/credentials`);
    credentialSheet = { extension: credentials.extension, credentials, rotating: false };
    paintCredentialSheet();
  } catch (error) { notify(error.message, true); }
}

/* The softphone (/phone) signed in as one extension. The window opens at once,
   from the click itself, so the browser does not block it. The extension's
   sign-in then goes to that window by postMessage - never into a URL, the
   history or storage - and only after the window says it is ready. */
const softphoneWindows = [];
/* A new popup can be autoplay-locked even though the operator clicked Open
   softphone in this window. Prepare a console-side fallback on that trusted
   click, and use it only while a registered phone window says its own ringer
   is blocked. No caller information or SIP credentials cross this channel. */
let consoleRingerContext = null, consoleRingerSource = null, consoleRingerWatch = null;
const consoleRingingPhones = new Set();
function prepareConsoleRinger() {
  try {
    const Context = window.AudioContext || window.webkitAudioContext;
    if (!Context) return;
    if (!consoleRingerContext || consoleRingerContext.state === 'closed') consoleRingerContext = new Context();
    if (consoleRingerContext.state !== 'running') {
      const pending = consoleRingerContext.resume();
      if (pending?.then) pending.then(updateConsoleRinger).catch(() => {});
    }
  } catch { /* The phone still presents its own enable-sound prompt. */ }
}
function updateConsoleRinger() {
  for (const entry of consoleRingingPhones) if (entry.win.closed) consoleRingingPhones.delete(entry);
  if (!consoleRingingPhones.size) {
    if (consoleRingerSource) {
      try { consoleRingerSource.stop(); } catch { /* already stopped */ }
      try { consoleRingerSource.disconnect(); } catch { /* already disconnected */ }
      consoleRingerSource = null;
    }
    clearInterval(consoleRingerWatch); consoleRingerWatch = null;
    return;
  }
  if (!consoleRingerWatch) consoleRingerWatch = setInterval(updateConsoleRinger, 2000);
  if (consoleRingerSource || !consoleRingerContext || consoleRingerContext.state !== 'running') return;
  try {
    const context = consoleRingerContext, rate = context.sampleRate;
    const buffer = context.createBuffer(1, rate * 4, rate), samples = buffer.getChannelData(0);
    for (let i = 0; i < rate * 1.5; i++) {
      const t = i / rate, segment = t < .65 ? t : t >= .85 ? t - .85 : -1;
      if (segment < 0) continue;
      const envelope = Math.min(1, segment / .02, (.65 - segment) / .02);
      samples[i] = .22 * envelope * (Math.sin(2 * Math.PI * 440 * t) + Math.sin(2 * Math.PI * 480 * t));
    }
    const source = context.createBufferSource(); source.buffer = buffer; source.loop = true; source.connect(context.destination);
    consoleRingerSource = source; source.start();
  } catch { consoleRingerSource = null; }
}

/* The softphone window is the size of a phone (390 x 860 - the browser's own
   frame takes a little of it), centred on the screen, with no toolbars. The page
   inside it lays itself out for any size, so a smaller window still works. */
const SOFTPHONE_FEATURES = (() => {
  const width = 390;
  const height = 860;
  const left = Math.max(0, Math.round(((window.screen?.availWidth || 1280) - width) / 2));
  const top = Math.max(0, Math.round(((window.screen?.availHeight || 800) - height) / 2));
  return `popup=yes,width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=no,menubar=no,toolbar=no,location=no,status=no`;
})();

async function openSoftphone(key) {
  const row = (state.extensions || []).find(x => (x.key || x.extension) === key);
  if (!row) return notify('That extension is no longer on this account', true);
  if (!row.webrtc_enabled) {
    return notify('Tick Browser phone on this extension first - the softphone signs in over the browser connection', true);
  }
  // Keep this inside the operator's click, before the asynchronous credential
  // request; browsers may not allow a newly opened window to autoplay later.
  prepareConsoleRinger();
  // One softphone window per extension: a second click brings the first one forward
  // and hands it fresh credentials, rather than opening a window that never hears.
  const open = softphoneWindows.find(item => item.key === key && !item.win.closed);
  const win = open ? open.win : window.open('/phone?connect=extension', `eip-softphone-${key.replace(/[^A-Za-z0-9]/g, '-')}`, SOFTPHONE_FEATURES);
  if (!win) return notify('Your browser blocked the softphone window - allow pop-ups for this site', true);
  try { win.focus(); } catch { /* a browser may refuse to focus a popup; the window is open either way */ }
  const entry = open || { key, win, ready: false, payload: null };
  if (!open) {
    softphoneWindows.splice(0, softphoneWindows.length, ...softphoneWindows.filter(item => !item.win.closed), entry);
  }
  try {
    const { credentials } = await api(`/admin/api/extensions/${encodeURIComponent(key)}/credentials`);
    if (!credentials.server || !credentials.managed_address) {
      if (!open) win.close();
      return notify('Set the service host in Settings first, so a browser can reach the platform', true);
    }
    entry.payload = {
      type: 'eip-softphone:connect',
      extension: credentials.key || key,
      label: `${credentials.digits} · ${credentials.number || ''}`.replace(/ · $/, ''),
      // The browser signs in on its own identity (`AUMPNO_101-webrtc`); the
      // plain username belongs to desk phones and softphones like Zoiper.
      sip_username: credentials.webrtc_sip_username || credentials.sip_username,
      sip_password: credentials.sip_password,
      domain: credentials.server,
      // The WebSocket rides the console's own host - the SIP address may be
      // a bare IP (the media rules require it resolves straight to this VM),
      // and an IP cannot hold a TLS certificate. One proxied /ws path on the
      // web vhost carries it. (Set a different address in the phone's
      // settings for unusual topologies.)
      wss: `wss://${location.host}/ws`,
      // The platform's ICE servers (blank = the phone's built-in STUN default).
      ...(Array.isArray(credentials.ice_servers) && credentials.ice_servers.length
        ? { iceServers: credentials.ice_servers } : {}),
    };
    sendSoftphone(entry);
  } catch (error) {
    if (!open) win.close();
    notify(error.message, true);
  }
}

function sendSoftphone(entry) {
  if (entry.ready && entry.payload && !entry.win.closed) entry.win.postMessage(entry.payload, location.origin);
}

window.addEventListener('message', event => {
  if (event.origin !== location.origin) return;
  const entry = softphoneWindows.find(item => item.win === event.source);
  if (!entry) return;
  if (event.data?.type === 'eip-softphone:ready') {
    entry.ready = true; sendSoftphone(entry);
  } else if (event.data?.type === 'eip-softphone:ring-start') {
    consoleRingingPhones.add(entry); updateConsoleRinger();
  } else if (event.data?.type === 'eip-softphone:ring-stop') {
    consoleRingingPhones.delete(entry); updateConsoleRinger();
  }
});

/* Rotate the password a device registers with, then show the new one. */
async function rotateExtensionPassword(extension, password = "") {
  try {
    const result = await api(`/admin/api/extensions/${encodeURIComponent(extension)}/password`, {
      method: 'POST', body: JSON.stringify({ password }),
    });
    const { credentials } = await api(`/admin/api/extensions/${encodeURIComponent(extension)}/credentials`);
    credentialSheet = { extension: credentials.extension, credentials, rotating: false };
    paintCredentialSheet();
    notify(password ? 'SIP password changed' : 'New SIP password generated');
    await loadState();
    return result;
  } catch (error) {
    notify(error.message, true);
    return null;
  }
}

/* What the platform built when a number was assigned: the extension, its
   credentials and the flows that are already handling calls. */
function showProvisioned(provisioned) {
  const items = [
    `Extension <b>${esc(extensionDigitsOf(provisioned.extension))}</b> created on <b>${esc(provisioned.number)}</b>${provisioned.display_name ? ` — ${esc(provisioned.display_name)}` : ''}`,
    `SIP credentials generated (username <b>${esc(provisioned.sip_username)}</b>)`,
    `Inbound calls to <b>${esc(provisioned.number)}</b> now ring that extension`,
    provisioned.default_outbound ? 'Set as the default caller ID for the new extension' : 'Caller ID left as it was',
    'Default call flow written for the number and for the extension',
  ];
  showSecret({
    title: `Line ready — ${provisioned.number}`,
    subtitle: 'The extension, its credentials and the call flows were created automatically',
    value: provisioned.sip_password,
    body: `<div class="notice ok"><span class="glyph">✓</span><div><b>Created for the customer</b><ul class="plain">${items.map(item => `<li>${item}</li>`).join('')}</ul></div></div>
      <div class="grid cols-2">
        <label class="field">Extension<input readonly value="${esc(extensionLabel(provisioned.extension))}"></label>
        <label class="field">SIP username<input readonly value="${esc(provisioned.sip_username)}"></label>
      </div>
      <label class="field">SIP password<div class="secret"><input id="created-api-key" readonly><button class="btn primary" type="button" data-copy-secret>Copy</button></div></label>
      <article class="notice"><span class="glyph">⌘</span><div><b>Both flows are editable</b>Open the flow builder to adjust how the number answers, or how the extension itself rings, at any time.</div></article>`,
  });
}

/* --------------------------------------------------- 23. Modal templates */
const activeCustomers = () => state.users.filter(x => x.role === 'user' && x.active);

const templates = {
  call: () => ({
    title: 'New outbound call',
    subtitle: 'Your phone rings first. The customer sees the selected callback number.',
    fields: `<label class="field">Customer phone number<input name="phone" type="tel" placeholder="+13025550123" required></label>
      <div class="field-row">
        <label class="field">Extension<select name="extension" ${state.is_admin ? '' : 'disabled'}>${state.extensions.filter(x => x.active)
          .map(extensionOption).join('')}</select></label>
        <label class="field">Callback / caller ID<select name="caller_id_number"><option value="">Automatic - the line this extension belongs to</option>${state.phone_numbers.filter(x => x.active)
          .map(x => `<option value="${esc(x.number)}" ${x.default_outbound ? 'selected' : ''}>${esc(x.number)} — ${esc(x.description || '')}</option>`).join('')}</select></label>
      </div>
      <div class="field-row">
        <label class="field">CRM contact ID (optional)<input name="contact_id"></label>
        <label class="field">CRM member ID (optional)<input name="member_id"></label>
      </div>`,
  }),
  extension: item => {
    // An extension lives on one phone number, and every number has its own set
    // starting at 101 - so the dialog asks which line the digits belong to. The
    // key is only spelled out where it has to be, in the API.
    const existing = item && item.extension ? item : null;
    const digits = existing ? extensionDigitsOf(existing.extension) : (item?.suggested || '');
    // Opening the dialog from a number already says whose line it is, so the
    // account picker starts on that customer instead of on the platform.
    const lineOwner = existing?.owner_user_id
      ?? (state.phone_numbers.find(x => String(x.number) === String(item?.create_on || '')) || {}).owner_user_id
      ?? (state.is_admin ? null : Number(state.user_id) || null);
    return {
    title: existing ? 'Edit extension' : 'Add extension',
    subtitle: existing
      ? `Configure extension ${extensionLabel(existing.extension)}`
      : 'Every phone number has its own extensions, starting at 101',
    fields: `${state.is_admin ? `<label class="field">Customer account<select name="owner_user_id"><option value="">Platform / administrator</option>${activeCustomers()
      .map(x => `<option value="${x.id}" ${Number(lineOwner) === x.id ? 'selected' : ''}>${esc(x.username)} — ${esc(x.email)}</option>`).join('')}</select>
      <small>The customer will be able to manage this extension.</small></label>` : ''}
      <div class="field-row">
        <label class="field">Extension<input name="extension" inputmode="numeric" maxlength="3" ${existing ? 'readonly' : ''} placeholder="101" required value="${esc(digits)}"><small id="extension-note" class="warn" hidden></small></label>
        <label class="field">Number it belongs to<select name="number" id="extension-number">${extensionNumberOptions(existing, item)}</select>
          <small>101 on one number is a different phone from 101 on another.</small></label>
      </div>
      <label class="field">Employee / display name<input name="display_name" maxlength="120" placeholder="Sales desk" value="${esc(existing?.display_name || '')}"></label>
      <div class="field-row">
        <label class="field">SIP username<input name="sip_username" readonly value="${esc(existing?.sip_username || '')}" placeholder="Equals the extension number" aria-describedby="sip-username-note"><small id="sip-username-note">Fixed by the platform — this is what the device authenticates with.</small></label>
        <label class="field">SIP password<input name="sip_password" type="password" autocomplete="new-password" placeholder="${item ? 'Leave blank to keep existing' : 'Leave blank to generate one'}"></label>
      </div>
      <div class="credential-note">${existing
        ? `<span>Credentials are created automatically. The username never changes; the password is yours to set.</span><button class="btn ghost sm" type="button" data-reveal-extension="${esc(existing.extension)}">Reveal credentials</button>`
        : '<span>A SIP password is generated for this extension, and it gets a default call flow straight away.</span>'}</div>
      <label class="check" style="margin-bottom:13px"><input name="active" type="checkbox" ${!existing || existing.active ? 'checked' : ''}> Active and allowed to make calls</label>
      <label class="check" style="margin-bottom:13px"><input name="recording_enabled" type="checkbox" ${existing?.recording_enabled ? 'checked' : ''}> Record calls on this device</label>
      <div class="field-row">
        <label class="check"><input name="voicemail_enabled" type="checkbox" ${existing?.voicemail_enabled ? 'checked' : ''}> Enable voicemail</label>
        <label class="field">Voicemail PIN<input name="voicemail_pin" type="password" inputmode="numeric" pattern="[0-9]{4,10}" placeholder="${existing ? 'Leave blank to keep existing' : '4 to 10 digits'}"></label>
      </div>
      <label class="field">Voicemail email delivery<select name="voicemail_email_mode">
        <option value="auto" ${existing?.voicemail_email_mode !== 'off' ? 'selected' : ''}>Send to the associated account (or address below)</option>
        <option value="off" ${existing?.voicemail_email_mode === 'off' ? 'selected' : ''}>Do not send voicemail email</option>
      </select><small>Automatic delivery must also be enabled under Email Delivery. Switching to the account address or re-enabling after an opt-out sends new recordings only.</small></label>
      <label class="field">Override notification email (optional)<input name="voicemail_email" type="email" placeholder="Use associated account email" value="${esc(existing?.voicemail_email || '')}"><small>Leave blank to use the associated customer's account email. A specified address takes priority.</small></label>
      <label class="check"><input name="webrtc_enabled" type="checkbox" ${existing?.webrtc_enabled ? 'checked' : ''}> Answers in the browser (WebRTC)<small>Browser softphones sign in on their own WebRTC identity beside this extension's phones, so a desk phone or Zoiper keeps working here too - each device rings on the media it speaks. The Softphone button appears only while this is on.</small></label>`,
    };
  },
  group: item => ({
    title: item ? `Edit group ${item.name}` : 'Add a ring group',
    subtitle: 'Group the extensions that ring together, then give the group its own call flow',
    fields: `${state.is_admin ? `<label class="field">Customer account<select name="owner_user_id" required>${activeCustomers()
      .map(x => `<option value="${x.id}" ${Number(item?.owner_user_id) === x.id ? 'selected' : ''}>${esc(x.company_name || x.username)}</option>`).join('')}</select>
      <small>Groups belong to one customer and can only ring that customer's extensions.</small></label>` : ''}
      <div class="field-row">
        <label class="field">Group name<input name="name" maxlength="80" required placeholder="Sales desk" value="${esc(item?.name || '')}"></label>
        <label class="field">Ring timeout (seconds)<input type="number" name="timeout" min="5" max="120" value="${item?.timeout || 25}" required></label>
      </div>
      <label class="field">Members<select name="members" multiple size="6">${groupMemberOptions(item)}</select>
        <small>Extensions that ring together. A group can also be the target of its own call flow.</small></label>
      <label class="check"><input name="active" type="checkbox" ${!item || item.active ? 'checked' : ''}> Group is active</label>`,
  }),
  number: item => ({
    title: item ? 'Manage phone number' : 'Assign phone number',
    subtitle: 'Assign the carrier, owner, routing and monthly billing',
    fields: `<label class="field">Customer account<select name="owner_user_id"><option value="">Platform / administrator</option>${activeCustomers()
      .map(x => `<option value="${x.id}" ${item?.owner_user_id === x.id ? 'selected' : ''}>${esc(x.username)} — ${esc(x.email)}</option>`).join('')}</select></label>
      <label class="field">Phone number (E.164)<input name="number" type="tel" ${item ? 'readonly' : ''} placeholder="+13025551234" required value="${esc(item?.number || '')}"></label>
      <div class="field-row">
        <label class="field">SIP provider<select name="provider" required><option value="">Select provider</option>${state.providers.filter(x => x.active)
          .map(x => `<option value="${esc(x.name)}" ${item?.provider === x.name ? 'selected' : ''}>${esc(x.name)}</option>`).join('')}</select></label>
        <label class="field">Inbound extension<select name="inbound_extension">${item ? '' : '<option value="auto" selected>Auto-create extension, SIP credentials and call flow</option>'}<option value="">Choose after creating an extension</option>${state.extensions.filter(x => x.active && String(x.owner_user_id ?? '') === String(item?.owner_user_id ?? ''))
          .map(x => `<option value="${x.extension}" ${item?.inbound_extension === x.extension ? 'selected' : ''}>${esc(extensionLabel(x.extension))} — ${esc(x.display_name || 'Unnamed')}</option>`).join('')}</select>
          ${item ? '' : '<small>Leave it on auto-create and the platform builds the whole line: a 3-digit extension, its SIP password, the DID link and default call flows for both the number and the extension.</small>'}</label>
      </div>
      <label class="field">Description<input name="description" maxlength="160" placeholder="Customer primary number" value="${esc(item?.description || '')}"></label>
      <div class="field-row">
        <label class="field">Monthly price (USD)<input name="monthly_price" type="number" min="0" step="0.01" value="${((item?.monthly_price_cents ?? 500) / 100).toFixed(2)}"></label>
        <label class="field">Billing cycle day<input name="billing_cycle_day" type="number" min="1" max="28" value="${item?.billing_cycle_day || 1}"></label>
      </div>
      <div class="field-row">
        <label class="field">Billing start<input name="billing_start" type="date" value="${esc(item?.billing_start || '')}"></label>
        <label class="field">Discontinue on<input name="discontinue_at" type="date" value="${esc(item?.discontinue_at || '')}"><small>Leave blank to keep active.</small></label>
      </div>
      <label class="check" style="margin-bottom:13px"><input name="default_outbound" type="checkbox" ${item?.default_outbound ? 'checked' : ''}> Default outbound caller ID for this extension</label>
      <label class="check"><input name="active" type="checkbox" ${!item || item.active ? 'checked' : ''}> Number is active</label>`,
  }),
  sipaccount: item => ({
    title: item ? 'Edit SIP service' : 'Assign SIP service',
    subtitle: 'Secure credentials and device mapping for one customer device',
    fields: `<label class="field">Customer<select name="owner_user_id" required>${activeCustomers()
      .map(x => `<option value="${x.id}" ${item?.owner_user_id === x.id ? 'selected' : ''}>${esc(x.company_name || x.username)}</option>`).join('')}</select></label>
      <div class="field-row">
        <label class="field">Label<input name="label" required value="${esc(item?.label || 'Primary softphone')}"></label>
        <label class="field">SIP username<input name="sip_username" required readonly value="${esc(item?.sip_username || '')}" placeholder="Extension or account name" aria-describedby="sip-device-note"><small id="sip-device-note">Fixed by the platform. Linked to an extension it equals that extension's number.</small></label>
      </div>
      <div class="field-row">
        <label class="field">SIP password<input name="sip_password" type="password" autocomplete="new-password" placeholder="${item ? 'Leave blank to keep existing' : 'Required'}"></label>
        <label class="field">Server<input name="server" required value="${esc(item?.server || (state.service_address || {}).host || location.hostname)}"></label>
      </div>
      <div class="field-row">
        <label class="field">Port<input name="port" type="number" value="${item?.port || 5060}"></label>
        <label class="field">Transport<select name="transport"><option value="udp">UDP</option><option value="tcp" ${item?.transport === 'tcp' ? 'selected' : ''}>TCP</option><option value="tls" ${item?.transport === 'tls' ? 'selected' : ''}>TLS</option></select></label>
      </div>
      <div class="field-row">
        <label class="field">Assigned number<select name="phone_number"><option value="">None</option>${state.phone_numbers
          .map(x => `<option value="${esc(x.number)}" ${item?.phone_number === x.number ? 'selected' : ''}>${esc(x.number)}</option>`).join('')}</select></label>
        <label class="field">Extension<select name="extension"><option value="">None</option>${state.extensions
          .map(x => `<option value="${x.extension}" ${item?.extension === x.extension ? 'selected' : ''}>${esc(extensionLabel(x.extension))} — ${esc(x.display_name || 'Extension')}${x.number ? ` · ${esc(x.number)}` : ''}</option>`).join('')}</select></label>
      </div>
      <label class="check"><input name="active" type="checkbox" ${!item || item.active ? 'checked' : ''}> Device is active</label>`,
  }),
  provider: item => ({
    title: item ? 'Edit SIP provider' : 'Add SIP provider',
    subtitle: 'Administrator-only carrier credentials and trusted source networks',
    fields: `<label class="field">Provider name<input name="name" maxlength="80" placeholder="IPComms" ${item ? 'readonly' : ''} required value="${esc(item?.name || '')}"></label>
      <div class="field-row">
        <label class="field">SIP server<input name="server" placeholder="sip.example.com" required value="${esc(item?.server || '')}"></label>
        <label class="field">Port<input name="port" type="number" min="1" max="65535" required value="${item?.port || 5060}"></label>
      </div>
      <div class="field-row">
        <label class="field">Username<input name="username" required value="${esc(item?.username || '')}"></label>
        <label class="field">Password<input name="password" type="password" autocomplete="new-password" placeholder="${item ? 'Leave blank to keep existing' : 'Required'}"></label>
      </div>
      <div class="field-row">
        <label class="field">Transport<select name="transport"><option value="udp" ${item?.transport !== 'tcp' ? 'selected' : ''}>UDP</option><option value="tcp" ${item?.transport === 'tcp' ? 'selected' : ''}>TCP</option></select></label>
        <label class="field">Codecs<input name="codecs" value="${esc(item?.codecs || 'ulaw,alaw')}" required><small>Preference order. Put <b>g722</b> first for HD (wideband) calls when the carrier supports it; always keep <b>ulaw</b> or <b>alaw</b> behind it so calls still connect.</small></label>
      </div>
      <label class="field">Allowed provider IPs / CIDRs<input name="allowed_ips" placeholder="203.0.113.10/32,203.0.113.0/24" required value="${esc(item?.allowed_ips || '')}"><small>Required. Only these networks may identify as this provider.</small></label>
      <label class="check"><input name="active" type="checkbox" ${!item || item.active ? 'checked' : ''}> Provider is active</label>`,
  }),
  webhook: item => ({
    title: item ? 'Edit webhook endpoint' : 'Add webhook endpoint',
    subtitle: 'Deliver authenticated call lifecycle events to your CRM',
    fields: `<label class="field">Name<input name="name" maxlength="80" placeholder="Production CRM" required value="${esc(item?.name || '')}"></label>
      <label class="field">Endpoint URL<input name="url" type="url" maxlength="1000" placeholder="https://crm.example.com/api/telephony/events" required value="${esc(item?.url || '')}"></label>
      <label class="field">Signing secret<input name="token" type="password" autocomplete="new-password" placeholder="${item ? 'Leave blank to keep existing' : 'Optional shared secret'}"><small>When set, each delivery is signed with an HMAC-SHA256 header so your service can verify authenticity.</small></label>
      <label class="field">Events<select name="events" multiple size="8" required>${['*','sms.received','call.started','call.ringing','call.employee_ringing','call.employee_answered','call.customer_dialing','call.answered','call.bridged','call.ivr_extension_selected','call.ivr_fallback','call.voicemail','call.forwarding','call.missed','call.recording_started','call.recording_finished','call.recording_failed','call.recording_announcement_failed','call.recording_deleted','call.completed','call.failed','call.disposition']
        .map(ev => `<option value="${ev}" ${(item?.events || '*').split(',').includes(ev) ? 'selected' : ''}>${ev === '*' ? 'All call events' : ev}</option>`).join('')}</select>
        <small>Select only the events this integration needs.</small></label>
      <label class="check"><input name="active" type="checkbox" ${!item || item.active ? 'checked' : ''}> Endpoint is active</label>`,
  }),
  apikey: item => ({
    title: item ? `Edit key ${item.name}` : 'Create API key',
    subtitle: item
      ? 'Change what this key is called or what it may do. Its secret is not affected.'
      : 'The secret is displayed exactly once, immediately after creation',
    fields: `<label class="field">Integration name<input name="name" required placeholder="Production CRM" value="${esc(item?.name || '')}"></label>
      <label class="field">Scopes<select name="scopes" multiple size="8">
        <option value="calls:read" ${(item?.scopes || '').split(',').includes('calls:read') ? 'selected' : ''}>Read calls</option>
        <option value="calls:write" ${(item?.scopes || '').split(',').includes('calls:write') ? 'selected' : ''}>Create / update calls</option>
        <option value="config:read" ${(item?.scopes || '').split(',').includes('config:read') ? 'selected' : ''}>Read extensions and numbers</option>
        <option value="recordings:read" ${(item?.scopes || '').split(',').includes('recordings:read') ? 'selected' : ''}>Read recordings</option>
        <option value="voicemail:read" ${(item?.scopes || '').split(',').includes('voicemail:read') ? 'selected' : ''}>Read voicemail</option>
        <option value="voicemail:write" ${(item?.scopes || '').split(',').includes('voicemail:write') ? 'selected' : ''}>Manage voicemail</option>
        <option value="webhooks:manage" ${(item?.scopes || '').split(',').includes('webhooks:manage') ? 'selected' : ''}>Manage webhooks</option>
        <option value="*" ${(item?.scopes || '').split(',').includes('*') ? 'selected' : ''}>Full access</option>
      </select><small>Use Ctrl/Cmd to select multiple. Prefer only calls:read, calls:write and config:read for a normal CRM.</small></label>`,
  }),
  user: item => ({
    title: item ? 'Edit customer' : 'Add customer',
    subtitle: 'Login details only — numbers, devices and SIP service are assigned separately',
    fields: `<div class="field-row">
        <label class="field">Name<input name="full_name" required value="${esc(item?.full_name || '')}"></label>
        <label class="field">Company<input name="company_name" required value="${esc(item?.company_name || '')}"></label>
      </div>
      <div class="field-row">
        <label class="field">Role<input name="job_role" required value="${esc(item?.job_role || '')}"></label>
        <label class="field">Phone<input name="phone" type="tel" required value="${esc(item?.phone || '')}"></label>
      </div>
      <div class="field-row">
        <label class="field">Username<input name="username" required value="${esc(item?.username || '')}"></label>
        <label class="field">Email<input name="email" type="email" required value="${esc(item?.email || '')}"></label>
      </div>
      <label class="field">Password<input name="password" type="password" autocomplete="new-password" placeholder="${item ? 'Leave blank to keep existing' : 'Minimum 14 characters'}"></label>
      <label class="check"><input name="active" type="checkbox" ${!item || item.active ? 'checked' : ''}> Customer can sign in</label>`,
  }),
  request: () => ({
    title: 'Request a phone number',
    subtitle: 'Tell the administrator what your business needs',
    fields: `<label class="field">Request type<select name="request_type">
        <option value="number">New phone number</option>
        <option value="routing">Routing assistance</option>
        <option value="billing">Billing question</option>
        <option value="access">Access support</option>
      </select></label>
      <label class="field">Requirements<textarea name="details" rows="5" maxlength="2000" required placeholder="Preferred country, area code, local or toll-free number, and how it will be used"></textarea>
        <small>Include the area code or region and any timing requirements.</small></label>`,
  }),
  platformadmin: () => ({
    title: 'Add platform administrator',
    subtitle: 'Privileged account with access to every customer and carrier setting',
    fields: `<div class="field-row">
        <label class="field">Username<input name="username" required></label>
        <label class="field">Email<input name="email" type="email" required></label>
      </div>
      <label class="field">Password<input name="password" type="password" minlength="14" autocomplete="new-password" required></label>`,
  }),
};

function openModal(type, item = null) {
  modalType = type;
  editing = item;
  const template = templates[type](item);
  $('modal-title').textContent = template.title;
  $('modal-subtitle').textContent = template.subtitle;
  $('modal-fields').innerHTML = template.fields;
  $('modal-save').hidden = false;
  $('modal-save').textContent = item && !item.create_on ? 'Save changes' : 'Save';
  // Wider canvas for the resource-heavy forms.
  $('modal-card').classList.toggle('wide', ['number', 'extension', 'sipaccount', 'webhook'].includes(type));
  openOverlay('modal');

  if (type === 'call') {
    const extension = $('modal-fields').querySelector('[name=extension]');
    const number = $('modal-fields').querySelector('[name=caller_id_number]');
    // Any number of the same account can be presented - which is how an
    // extension with no line of its own still makes a call: the line is named
    // and is what the customer sees. Another account's number is never offered.
    const update = () => {
      const chosen = state.extensions.find(x => String(x.extension) === String(extension.value));
      const visible = option => {
        const row = state.phone_numbers.find(x => x.number === option.value);
        if (!row) return false;
        if (String(row.inbound_extension || '') === String(extension.value)) return true;
        return Boolean(row.owner_user_id && chosen?.owner_user_id
          && String(row.owner_user_id) === String(chosen.owner_user_id));
      };
      [...number.options].forEach((option, index) => { if (index) option.hidden = !visible(option); });
      const shown = [...number.options].filter(o => !o.hidden && o.value);
      const own = shown.find(o => state.phone_numbers.find(x => x.number === o.value)?.inbound_extension === extension.value
        && state.phone_numbers.find(x => x.number === o.value)?.default_outbound);
      const preferred = own || shown.find(o => state.phone_numbers.find(x => x.number === o.value)?.default_outbound);
      number.value = preferred?.value || '';
    };
    extension?.addEventListener('change', update);
    update();
  }
  if (type === 'extension') {
    const number = $('modal-fields').querySelector('[name=extension]');
    const username = $('modal-fields').querySelector('[name=sip_username]');
    // "Add an extension to this number" opens the create dialog with the line
    // already chosen; only a row that carries an extension is an edit.
    const existing = editing && editing.extension ? editing : null;
    if (!existing) {
      const mirror = () => { username.value = number.value; };
      number.addEventListener('input', mirror);
      mirror();
    }
    // The digits are only unique on their own number now: the dialog says which
    // line already holds the 101 being typed, so the save never surprises the
    // operator, and it offers that line's own numbers while editing.
    const owner = $('modal-fields').querySelector('[name=owner_user_id]');
    const line = $('modal-fields').querySelector('#extension-number');
    const note = $('modal-fields').querySelector('#extension-note');
    const accountName = id => {
      const account = state.users.find(u => String(u.id) === String(id));
      return account?.company_name || account?.username || 'the platform';
    };
    const describe = () => {
      if (!note) return;
      const digits = number.value.trim();
      const scope = String(line?.value ?? '');
      const chosenOwner = String(owner?.value ?? '');
      const known = state.extensions.filter(x => extensionDigitsOf(x.extension) === digits);
      // 1. The same digits already on the line this extension is being put on:
      //    one line holds an extension number once.
      const onLine = known.find(x =>
        String(x.extension) !== String(existing?.extension || '')
        && String(x.number || '') === scope
        && (!state.is_admin || String(x.owner_user_id ?? '') === chosenOwner));
      if (onLine) {
        note.hidden = false;
        note.textContent = scope
          ? `Extension ${digits} is on this number already — use a free number, or add the device to another line.`
          : `Extension ${digits} has no number of its own yet — choose the phone number this device belongs to.`;
        return;
      }
      // 2. Editing this very extension and moving it to another account: that is
      //    a deliberate move, and the dialog says so.
      const editingSame = known.find(x => String(x.extension) === String(existing?.extension || ''));
      if (existing && editingSame && String(editingSame.owner_user_id ?? '') !== chosenOwner) {
        note.hidden = false;
        note.textContent = `Saving moves extension ${digits} from ${accountName(editingSame.owner_user_id)} to ${accountName(chosenOwner)}.`;
        return;
      }
      // 3. Digits another account answers to: refused by the API, so it is said
      //    here rather than letting the save surprise the operator.
      const theirs = known.find(x => String(x.owner_user_id ?? '') !== chosenOwner);
      if (theirs) {
        note.hidden = false;
        note.textContent = `Extension ${digits} already belongs to ${accountName(theirs.owner_user_id)}. `
          + 'An extension number is not taken from another account — pick a free one, or name the number it belongs to.';
        return;
      }
      note.hidden = true;
      note.textContent = '';
    };
    number?.addEventListener('input', describe);
    owner?.addEventListener('change', () => {
      // The numbers on offer follow the customer the operator picked.
      if (line) line.innerHTML = extensionNumberOptions(null, { owner_user_id: owner?.value });
      describe();
    });
    line?.addEventListener('change', describe);
    describe();
  }
  if (type === 'number') {
    const owner = $('modal-fields').querySelector('[name=owner_user_id]');
    const extension = $('modal-fields').querySelector('[name=inbound_extension]');
    owner?.addEventListener('change', () => {
      // Keep auto-create selected when assigning a new number: dropping it
      // here used to silently store an unlinked number that rang nobody.
      const auto = editing ? '' : '<option value="auto" selected>Auto-create extension, SIP credentials and call flow</option>';
      extension.innerHTML = auto + '<option value="">Choose an extension</option>' + state.extensions
        .filter(x => String(x.owner_user_id ?? '') === owner.value && x.active)
        .map(x => `<option value="${x.extension}">${esc(extensionLabel(x.extension))} — ${esc(x.display_name || 'Unnamed')}</option>`).join('');
    });
  }
  if (type === 'sipaccount') {
    const owner = $('modal-fields').querySelector('[name=owner_user_id]');
    const number = $('modal-fields').querySelector('[name=phone_number]');
    const extension = $('modal-fields').querySelector('[name=extension]');
    const username = $('modal-fields').querySelector('[name=sip_username]');
    // Picking an extension hands the device that extension's identity, so the
    // name follows the extension instead of being typed.
    const syncUsername = () => { username.value = extension.value || (item?.sip_username && !item.extension ? item.sip_username : ''); };
    extension?.addEventListener('change', syncUsername);
    syncUsername();
    const update = () => {
      const id = Number(owner.value);
      number.innerHTML = '<option value="">None</option>' + state.phone_numbers.filter(x => x.owner_user_id === id)
        .map(x => `<option value="${esc(x.number)}" ${item?.phone_number === x.number ? 'selected' : ''}>${esc(x.number)}</option>`).join('');
      extension.innerHTML = '<option value="">None</option>' + state.extensions.filter(x => x.owner_user_id === id)
        .map(x => `<option value="${x.extension}" ${item?.extension === x.extension ? 'selected' : ''}>${esc(extensionLabel(x.extension))} — ${esc(x.display_name || 'Extension')}${x.number ? ` · ${esc(x.number)}` : ''}</option>`).join('');
    };
    owner?.addEventListener('change', update);
    update();
  }
  if (modalType === 'group' && state.is_admin) {
    // The members a group can ring are the chosen customer's extensions.
    const owner = $('modal-fields').querySelector('[name=owner_user_id]');
    const members = $('modal-fields').querySelector('[name=members]');
    if (owner && members && !editing) {
      const fill = () => {
        members.innerHTML = state.extensions
          .filter(x => x.active && String(x.owner_user_id ?? '') === String(owner.value))
          .map(x => `<option value="${esc(x.extension)}">${esc(extensionLabel(x.extension))} — ${esc(x.display_name || 'Extension')}${x.number ? ` · ${esc(x.number)}` : ''}</option>`).join('');
      };
      owner.addEventListener('change', fill);
      fill();
    }
  }
  setTimeout(() => $('modal-fields').querySelector('input,select')?.focus(), 80);
}

/* One-time secret reveals (API key, device credentials). */
function showSecret({ title, subtitle, body, value, label }) {
  modalType = 'secret';
  $('modal-title').textContent = title;
  $('modal-subtitle').textContent = subtitle;
  $('modal-fields').innerHTML = body;
  $('modal-save').hidden = true;
  $('modal-card').classList.add('wide');
  openOverlay('modal');
  if (value !== undefined) {
    const input = $('created-api-key');
    if (input) input.value = value;
  }
}

/* --------------------------------------------------------- 24. Mutations */
async function saveModal(event) {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.target));
  event.target.querySelectorAll('input[type=checkbox]').forEach(x => (data[x.name] = x.checked));
  if (modalType === 'apikey') data.scopes = [...event.target.querySelector('[name=scopes]').selectedOptions].map(x => x.value).join(',');
  if (modalType === 'webhook') data.events = [...event.target.querySelector('[name=events]').selectedOptions].map(x => x.value).join(',');
  if (['webhook', 'user', 'group', 'apikey'].includes(modalType) && editing) data.id = editing.id;
  if (modalType === 'sipaccount' && editing) data.id = editing.id;
  // Moving an extension number changes who answers it for every phone that
  // already dials it, so the move must be the administrator's deliberate edit of
  // that extension - never a side effect of creating a new line on a number
  // another account holds.
  if (modalType === 'extension' && editing?.extension) {
    // The digits are only unique on their number: an edit names the row itself.
    data.extension = String(editing.extension);
    if (state.is_admin && String(editing.owner_user_id ?? '') !== String(data.owner_user_id ?? '')) data.reassign = true;
  }
  if (modalType === 'group') data.members = [...event.target.querySelector('[name=members]').selectedOptions].map(x => x.value);
  if (modalType === 'group' && state.is_admin && !data.owner_user_id) data.owner_user_id = String(routingOwner() || '');
  try {
    const collection = { number: 'numbers', webhook: 'webhooks', apikey: 'api-keys', sipaccount: 'sip-accounts' }[modalType] || `${modalType}s`;
    // An existing record is updated at its own address; only a new one is created
    // on the collection.
    const url = modalType === 'apikey' && editing ? `/admin/api/api-keys/${editing.id}` : `/admin/api/${collection}`;
    const result = await api(url, { method: 'POST', body: JSON.stringify(data) });

    if (modalType === 'number' && pendingFulfilRequest) {
      await api(`/admin/api/requests/${pendingFulfilRequest}/resolve`, { method: 'POST', body: JSON.stringify({ status: 'fulfilled', admin_note: `Number ${data.number} assigned` }) });
      pendingFulfilRequest = null;
    }
    if (modalType === 'number' && result.provisioned) {
      // The platform built the whole line: show the administrator exactly what
      // now exists, credentials included, so they can hand them over.
      const refreshed = workspace?.customer?.id, refreshedTab = wsTab;
      closeModal();
      await loadState();
      if (refreshed) await openCustomer(refreshed, refreshedTab, true);
      showProvisioned(result.provisioned);
      notify(`Extension ${extensionDigitsOf(result.provisioned.extension)} provisioned for ${result.number}`);
      return;
    }
    if (modalType === 'extension' && result.created && result.credentials) {
      closeModal();
      await loadState();
      const id = workspace?.customer?.id, tab = wsTab;
      if (id) await openCustomer(id, tab, true);
      showSecret({
        title: `Extension ${extensionLabel(result.extension)} created`,
        subtitle: 'A SIP password and a default call flow were generated automatically',
        value: result.credentials.sip_password,
        body: `<div class="notice ok"><span class="glyph">✓</span><div><b>Ready to register</b>Enter these into a phone or softphone. Change the password from Edit at any time — the generated Asterisk configuration follows it.</div></div>
          <div class="grid cols-2">
            <label class="field">Extension<input readonly value="${esc(extensionLabel(result.credentials.extension))}"></label>
            <label class="field">SIP username<input readonly value="${esc(result.credentials.sip_username)}"></label>
            <label class="field">Registration server<input readonly value="${esc(result.credentials.server || 'Ask EIP for your registration host')}"></label>
            <label class="field">Port · transport<input readonly value="${esc(`${result.credentials.port} · ${String(result.credentials.transport).toUpperCase()}`)}"></label>
          </div>
          <label class="field">SIP password<div class="secret"><input id="created-api-key" readonly><button class="btn primary" type="button" data-copy-secret>Copy</button></div></label>
          <article class="notice"><span class="glyph">⌘</span><div><b>Call flow included</b>Extension ${esc(extensionLabel(result.extension))} already has a default flow. Open the flow builder and choose it to customise how it rings.</div></article>`,
      });
      notify(`Extension ${extensionLabel(result.extension)} created`);
      return;
    }
    if (modalType === 'apikey' && editing) {
      closeModal();
      await loadState();
      notify(`Key ${data.name} updated`);
      return;
    }
    if (modalType === 'apikey') {
      const refreshedCustomer = workspace?.customer?.id, refreshedTab = wsTab;
      closeModal();
      await loadState();
      if (refreshedCustomer) await openCustomer(refreshedCustomer, refreshedTab, true);
      showSecret({
        title: 'API key created',
        subtitle: 'Copy and store this credential now — for security it cannot be shown again.',
        value: result.token,
        body: `<div class="notice warn"><span class="glyph">⚿</span><div><b>Store this key safely</b>Use it as a Bearer token from your own server. Never embed it in browser code, mobile apps or public repositories.</div></div>
          <label class="field">Secret key<div class="secret"><input id="created-api-key" readonly><button class="btn primary" type="button" data-copy-secret>Copy</button></div></label>`,
      });
      notify('API key created');
      return;
    }
    const messages = {
      group: 'Group saved', call: 'Outbound call started', extension: 'Extension saved', number: 'Phone number saved',
      sipaccount: 'SIP service saved', provider: 'Provider saved', webhook: 'Webhook saved',
      user: 'Customer saved', platformadmin: 'Administrator added',
    };
    notify(messages[modalType] || 'Saved');
    const keepCustomer = workspace?.customer?.id, keepTab = wsTab;
    closeModal();
    await loadState();
    if (keepCustomer) await openCustomer(keepCustomer, keepTab, true);
    if (modalType === 'call') loadCalls();
  } catch (error) { notify(error.message, true); }
}

async function remove(type, id, label) {
  if (!confirm(`Delete ${label}? This cannot be undone.`)) return;
  try {
    const path = type === 'number' ? `/admin/api/numbers/${encodeURIComponent(label)}` : `/admin/api/${type}s/${id}`;
    await api(path, { method: 'DELETE' });
    notify(`${type[0].toUpperCase() + type.slice(1)} deleted`);
    const keepCustomer = workspace?.customer?.id, keepTab = wsTab;
    await loadState();
    if (keepCustomer) await openCustomer(keepCustomer, keepTab, true);
  } catch (error) { notify(error.message, true); }
}

/* Device credentials — the only place a customer sees their SIP password. */
async function showCredentials(id) {
  try {
    const data = await api(`/admin/api/sip-accounts/${id}/credentials`);
    const x = data.sip_account;
    const rows = [
      ['Number', x.phone_number], ['SIP username', x.sip_username], ['Password', x.sip_password],
      ['Server', x.server], ['Port', x.port], ['Transport', String(x.transport).toUpperCase()],
      ['Extension', x.extension ? extensionLabel(x.extension) : 'Not linked'],
    ];
    showSecret({
      title: 'Device credentials',
      subtitle: 'Enter these into your phone or softphone. Share them only with the person using this device.',
      body: `<div class="notice warn"><span class="glyph">⚿</span><div><b>Treat these as secrets</b>Anyone with these credentials can place calls as this device. Rotate them from the console if they are ever exposed.</div></div>
        <div class="grid cols-2">${rows.map(([label, value]) => `
          <label class="field">${esc(label)}
            <div style="display:flex;gap:8px">
              <input ${label === 'Password' ? 'type="password" data-secret' : ''} readonly value="${esc(value || '—')}">
              ${label === 'Password' ? '<button type="button" class="btn ghost" data-toggle-secret>Show</button>' : ''}
              <button type="button" class="btn ghost" data-copy-value="${esc(value || '')}">Copy</button>
            </div>
          </label>`).join('')}</div>`,
    });
  } catch (error) { notify(error.message, true); }
}

/* ================================================== 25. CUSTOMER WORKSPACE
   The administrator's primary control centre. Every tab reads from the
   existing endpoints — no new backend surface is introduced. */
const WS_TABS = [
  ['overview', '▦', 'Overview'],
  ['numbers', '☎', 'Numbers'],
  ['extensions', '⌁', 'Extensions'],
  ['routing', '⌘', 'Routing'],
  ['calls', '◷', 'Calls'],
  ['recordings', '◉', 'Recordings'],
  ['requests', '↗', 'Requests'],
  ['billing', '▣', 'Billing'],
  ['integrations', '◇', 'Integrations'],
  ['activity', '◌', 'Activity'],
];

const wsOwned = key => (state[key] || []).filter(row => row.owner_user_id === workspace?.customer?.id);
const wsCalls = () => workspace?.calls || [];
const wsRecordings = () => wsCalls().filter(c => (c.recording_name || c.recording_status === 'failed') && c.recording_status !== 'deleted');

async function openCustomer(customerId, tab = 'overview', silent = false) {
  if (!state.is_admin) return;
  try {
    if (!silent) {
      paint('ws-body', skeletonPanel(4));
      paint('ws-status', '<div class="skeleton line w-60" style="margin:0"></div>');
      paint('ws-quick', '');
      paint('ws-recent', '');
    }
    workspace = await api(`/admin/api/customers/${customerId}`);
    // The drawer reads the customer's extensions by the same identity as the
    // console: the key, with the digits and the line beside it.
    normaliseExtensions(workspace.extensions);
    if (silent) {
      // Called from a background refresh, which already holds body.updating. The
      // scroll position is kept so a live update never moves the page someone is
      // reading.
      const scroll = $('ws-scroll')?.scrollTop || 0;
      renderWsHeader();
      renderWsTabs();
      wsTab = WS_TABS.some(t => t[0] === tab) ? tab : 'overview';
      renderWsTab(wsTab, { keepScroll: true });
      if ($('ws-scroll')) $('ws-scroll').scrollTop = scroll;
      return;
    }
    endQuiet();
    renderWsHeader();
    renderWsTabs();
    wsTab = WS_TABS.some(t => t[0] === tab) ? tab : 'overview';
    renderWsTab(wsTab, { keepScroll: true });
    resetWsScroll();
    openOverlay('workspace');
    $('scrim').classList.add('open');
    setTimeout(() => $('ws-close').focus(), 90);
  } catch (error) { notify(error.message, true); }
}

/* The workspace header is a compact command centre: identity, account state,
   live device count, billing position and the customer's latest activity, with
   shortcuts into the flows an administrator reaches for most often. */
/* Opening the drawer starts at the top of the scroll region: identity first,
   then the account summary, with the tab row pinned below it. */
function resetWsScroll() {
  const scroll = $('ws-scroll');
  if (scroll) scroll.scrollTop = 0;
}

/* Bring a tab's content into view: the drawer scrolls just far enough that the
   pinned tab row sits at the top of the scroll box. */
function revealWsTabs() {
  const scroll = $('ws-scroll'), tabs = $('ws-tabs');
  if (!scroll || !tabs) return;
  const top = tabs.offsetTop;
  if (scroll.scrollTop > top) scroll.scrollTop = top;
}

function renderWsHeader() {
  if (!workspace) return;
  const c = workspace.customer;
  const today = new Date().toISOString().slice(0, 10);
  const openInvoices = workspace.invoices.filter(i => i.status === 'open');
  const overdue = openInvoices.filter(i => i.due_at && i.due_at < today);
  const pendingRequests = workspace.requests.filter(r => r.status === 'pending').length;
  const devices = workspace.sip_accounts || [];
  const online = devices.filter(d => d.registration_status === 'online').length;

  const avatar = $('ws-avatar');
  avatar.textContent = (c.company_name || c.full_name || c.username || 'C').trim()[0].toUpperCase();
  avatar.classList.toggle('muted', !c.active);
  avatar.classList.add('pop');
  $('ws-title').textContent = c.company_name || c.username;
  $('ws-meta').textContent = `${c.full_name || c.username} · ${c.email}`;
  paint('ws-flags', [
    c.active ? tag('Active', 'on') : tag('Access disabled', 'off'),
    c.username ? tag(c.username, '', '@') : '',
    c.job_role ? tag(c.job_role, 'violet') : '',
    overdue.length ? tag(`${overdue.length} payment due`, 'warn', '▣') : tag('Paid up', 'on', '▣'),
  ].join(''));

  const deviceTone = !devices.length ? '' : online === devices.length ? 'ok' : online ? 'warn' : 'bad';
  const paymentTone = overdue.length ? 'bad' : openInvoices.length ? 'warn' : 'ok';
  paint('ws-status', [
    ['user', c.active ? 'Active account' : 'Access disabled', c.active ? 'ok' : 'bad',
      `Member since ${fmtDay(c.created_at)}`],
    ['devices', devices.length ? `${online} of ${devices.length} registered` : 'No devices yet',
      deviceTone, devices.length ? 'Live SIP registration' : 'Add a device to go live'],
    ['payments', overdue.length ? `${overdue.length} invoice overdue`
      : openInvoices.length ? `${openInvoices.length} invoice open` : 'Paid up', paymentTone,
      `${workspace.invoices.length} invoice${workspace.invoices.length === 1 ? '' : 's'} on file`],
    ['requests', pendingRequests ? `${pendingRequests} awaiting decision` : 'Nothing pending',
      pendingRequests ? 'warn' : 'ok', `${workspace.requests.length} request${workspace.requests.length === 1 ? '' : 's'} raised`],
  ].map(([key, value, tone, hint]) => `<div class="ws-chip ${tone}" data-chip="${key}">
      <i>${WS_CHIP_GLYPHS[key]}</i><p><small>${esc(hint)}</small><b>${esc(value)}</b></p></div>`).join(''));

  // Quick actions reuse the existing modals and pages — nothing new is created.
  paint('ws-quick', [
    ['extension', 'Add extension', '⌁', 'data-open="extension"'],
    ['sipaccount', 'Add device', '◈', 'data-open="sipaccount"'],
    ['number', 'Assign number', '☎', 'data-open="number"'],
    ['routing', state.is_admin ? 'Edit call flows' : 'Open call flow', '⌘', `data-ws-goto="routing"`],
    ['customer', 'Edit customer', '✎', 'data-ws-edit-customer="1"'],
  ].map(([, label, glyph, attr]) => `<button type="button" ${attr}><span class="glyph">${glyph}</span>${label}</button>`).join(''));

  const recent = (workspace.activity || []).slice(0, 3);
  paint('ws-recent', recent.length
    ? recent.map(x => `<div class="tl-item"><b>${esc(x.description)}</b>
        <p>${esc(String(x.action).replaceAll('.', ' '))} · ${esc(x.resource_type)}</p>
        <small>${esc(fmtDate(x.created_at))}</small></div>`).join('')
    : '<div class="tl-item"><b>No recorded activity yet</b><p>Provisioning and access changes will appear here.</p></div>');

  paint('ws-metrics', [
    ['☎', 'Numbers', workspace.numbers.length, 'ws-metric-numbers'],
    ['◈', 'Devices', devices.length, 'ws-metric-devices'],
    ['⌁', 'Extensions', workspace.extensions.length, 'ws-metric-extensions'],
    ['↗', 'Pending requests', pendingRequests, 'ws-metric-requests'],
  ].map(([glyph, label, value, id]) => `
    <div class="ws-metric"><span class="glyph">${glyph}</span><p><small>${label}</small><b id="${id}">0</b></p></div>`).join(''));
  [['ws-metric-numbers', workspace.numbers.length], ['ws-metric-devices', devices.length],
    ['ws-metric-extensions', workspace.extensions.length], ['ws-metric-requests', pendingRequests]]
    .forEach(([id, value]) => countTo($(id), value));
}

const WS_CHIP_GLYPHS = { user: '◍', devices: '◈', payments: '▣', requests: '↗' };
let wsTabCounts = {};

/* Live registration polls update the device chip in place, so neither header
   re-animates every eight seconds. */
function syncDeviceChip(rootSelector, accounts) {
  const chip = document.querySelector(`${rootSelector} [data-chip="devices"]`);
  if (!chip) return;
  const devices = accounts || [];
  const online = devices.filter(d => d.registration_status === 'online').length;
  const next = devices.length ? `${online} of ${devices.length} registered` : 'No devices yet';
  const tone = !devices.length ? '' : online === devices.length ? 'ok' : online ? 'warn' : 'bad';
  const label = chip.querySelector('b');
  if (!label || label.textContent === next) return;
  label.textContent = next;
  chip.classList.remove('ok', 'warn', 'bad');
  if (tone) chip.classList.add(tone);
  label.classList.remove('bump');
  void label.offsetWidth;
  label.classList.add('bump');
}
function updateWsDeviceChip() {
  if (workspace) syncDeviceChip('#ws-status', workspace.sip_accounts);
}

/* Customer dashboard summary: the same chips as the administrator's workspace,
   limited to what a customer owns and can act on. */
function renderCustomerStatus() {
  const host = $('customer-status');
  if (!host) return;
  const devices = state.sip_accounts || [];
  const online = devices.filter(d => d.registration_status === 'online').length;
  const numbers = state.phone_numbers || [];
  const invoices = (state.invoices || []).filter(i => i.status === 'open');
  const overdue = invoices.filter(i => i.due_at && i.due_at < new Date().toISOString().slice(0, 10));
  const deviceTone = !devices.length ? '' : online === devices.length ? 'ok' : online ? 'warn' : 'bad';
  host.innerHTML = [
    ['user', 'Account', `${state.username} · active`, 'ok', `${state.extensions?.length || 0} extension${state.extensions?.length === 1 ? '' : 's'} ready`],
    ['numbers', 'Phone numbers', numbers.length ? `${numbers.length} assigned` : 'None yet',
      numbers.length ? 'ok' : 'warn', numbers.length ? 'Receiving calls' : 'Request a number to begin'],
    ['devices', 'Devices', devices.length ? `${online} of ${devices.length} registered` : 'No devices yet',
      deviceTone, devices.length ? 'Live SIP registration' : 'Add the phone or softphone you use'],
    ['payments', 'Billing', overdue.length ? `${overdue.length} overdue`
      : invoices.length ? `${invoices.length} open` : 'Paid up',
      overdue.length ? 'bad' : invoices.length ? 'warn' : 'ok',
      `${(state.invoices || []).length} invoice${(state.invoices || []).length === 1 ? '' : 's'} on file`],
  ].map(([key, label, value, tone, hint]) => `<div class="ws-chip ${tone}" data-chip="${key}">
      <i>${WS_CHIP_GLYPHS[key] || '•'}</i><p><small>${esc(hint)}</small><b>${esc(value)}</b></p></div>`).join('');
}

function renderWsTabs() {
  const pending = workspace.requests.filter(r => r.status === 'pending').length;
  const counts = { numbers: workspace.numbers.length, devices: workspace.sip_accounts.length, requests: pending, integrations: wsOwned('webhooks').length + wsOwned('api_keys').length };
  const pulse = key => (counts[key] !== wsTabCounts[key] ? ' pulse' : '');
  paint('ws-tabs', WS_TABS.map(([key, glyph, label]) => `
    <button class="ws-tab ${key === wsTab ? 'active' : ''}" data-ws-tab="${key}">
      <span class="glyph">${glyph}</span>${esc(label)}
      ${counts[key] ? `<span class="dot${pulse(key)}">${counts[key]}</span>` : ''}
    </button>`).join('') + '<span class="ws-tab-ink" id="ws-tab-ink" aria-hidden="true"></span>');
  wsTabCounts = { ...counts };
  moveTabInk();
}

/* One indicator glides between tabs instead of an underline per tab. */
function moveTabInk() {
  const ink = $('ws-tab-ink');
  const active = document.querySelector('#ws-tabs .ws-tab.active');
  if (!ink || !active) return;
  ink.style.setProperty('--ink-x', `${active.offsetLeft}px`);
  ink.style.setProperty('--ink-w', `${active.offsetWidth}px`);
}

function wsEmpty(title, text, glyph) { return `<div class="ws-empty">${empty(title, text, glyph)}</div>`; }

function renderWsTab(tab, { keepScroll = false } = {}) {
  if (!workspace) return;
  if (tab === 'devices') tab = 'extensions'; // legacy workspace links
  wsTab = tab;
  document.querySelectorAll('[data-ws-tab]').forEach(b => b.classList.toggle('active', b.dataset.wsTab === tab));
  const body = $('ws-body');
  const scoped = ['extensions', 'routing', 'calls', 'recordings'].includes(tab);
  const html = ({
    overview: wsOverview(), numbers: wsNumbers(), extensions: wsDevices(), routing: wsRouting(),
    calls: wsCallsTab(), recordings: wsRecordingsTab(), requests: wsRequestsTab(),
    billing: wsBilling(), integrations: wsIntegrations(), activity: wsActivityTab(),
  }[tab] || wsOverview());
  body.innerHTML = (scoped ? wsScopeBar() : '') + html;
  if (!keepScroll) revealWsTabs();
  body.classList.remove('swapping');
  void body.offsetWidth;
  body.classList.add('swapping');
  moveTabInk();
  markStagger();
}

/* --- Overview: everything that needs attention, at a glance. --- */
function wsOverview() {
  const c = workspace.customer;
  const openInvoices = workspace.invoices.filter(i => i.status === 'open');
  const overdue = openInvoices.filter(i => i.due_at && i.due_at < new Date().toISOString().slice(0, 10));
  const answered = wsCalls().filter(x => x.answered).length;
  const routes = wsOwned('call_routes');
  const unlinked = workspace.numbers.filter(n => !workspace.sip_accounts.some(s => s.phone_number === n.number));
  return `
  <section class="ws-section">
    <div class="ws-section-head"><div><h3>Account profile</h3><p>Login identity and primary business contact.</p></div>
      <button class="btn ghost sm" data-edit-user="${c.id}">Edit customer</button></div>
    <div class="panel" style="background:transparent;border:0;box-shadow:none">
      <div class="kv kv-2">
        ${kv('Full name', c.full_name)}${kv('Company', c.company_name)}
        ${kv('Business role', c.job_role)}${kv('Phone', c.phone)}
        ${kv('Username', c.username)}${kv('Email', c.email)}
      </div>
    </div>
  </section>

  <section class="ws-section">
    <div class="ws-section-head"><div><h3>Needs attention</h3><p>Resource gaps and billing items for this customer.</p></div></div>
    <div class="ws-cards">
      ${overdue.length ? `<article class="ws-card"><div class="ws-card-head"><span class="ws-glyph" style="background:linear-gradient(140deg,#b45309,#d97706)">!</span>
        <div><small>Billing</small><h4>${overdue.length} invoice${overdue.length === 1 ? '' : 's'} past due</h4></div>
        <button class="btn ghost sm" data-ws-tab="billing">Review</button></div></article>` : ''}
      ${workspace.requests.filter(r => r.status === 'pending').length ? `<article class="ws-card"><div class="ws-card-head"><span class="ws-glyph" style="background:linear-gradient(140deg,#be123c,#e11d48)">↗</span>
        <div><small>Requests</small><h4>${workspace.requests.filter(r => r.status === 'pending').length} request${workspace.requests.filter(r => r.status === 'pending').length === 1 ? '' : 's'} awaiting a decision</h4></div>
        <button class="btn primary sm" data-ws-tab="requests">Review</button></div></article>` : ''}
      ${unlinked.length ? `<article class="ws-card"><div class="ws-card-head"><span class="ws-glyph" style="background:linear-gradient(140deg,#0369a1,#0284c7)">☎</span>
        <div><small>Provisioning</small><h4>${unlinked.length} number${unlinked.length === 1 ? '' : 's'} without a device</h4></div>
        <button class="btn ghost sm" data-ws-tab="numbers">View numbers</button></div></article>` : ''}
      ${!routes.length ? `<article class="ws-card"><div class="ws-card-head"><span class="ws-glyph">⌘</span>
        <div><small>Routing</small><h4>No call flow configured yet</h4></div>
        <button class="btn ghost sm" data-ws-tab="routing">Set up routing</button></div></article>` : ''}
      ${(!overdue.length && !workspace.requests.filter(r => r.status === 'pending').length && !unlinked.length && routes.length)
        ? `<article class="ws-card"><div class="ws-card-head"><span class="ws-glyph" style="background:linear-gradient(140deg,#15803d,#16a34a)">✓</span>
          <div><small>Status</small><h4>Everything provisioned and up to date</h4></div></div></article>` : ''}
    </div>
  </section>

  <section class="ws-section">
    <div class="ws-section-head"><div><h3>Resource summary</h3><p>What this customer owns right now.</p></div></div>
    <div class="ws-cards">
      <article class="ws-card"><div class="ws-card-head"><span class="ws-glyph">☎</span><div><small>Numbers</small><h4>${workspace.numbers.length} assigned</h4>
        <p>${workspace.numbers.filter(n => n.active).length} active · ${workspace.numbers.filter(n => n.default_outbound).length} default caller ID</p></div>
        <button class="btn ghost sm" data-ws-tab="numbers">Manage</button></div></article>
      <article class="ws-card"><div class="ws-card-head"><span class="ws-glyph">◈</span><div><small>Devices</small><h4>${workspace.sip_accounts.length} SIP account${workspace.sip_accounts.length === 1 ? '' : 's'}</h4>
        <p>${workspace.sip_accounts.filter(s => s.registration_status === 'online').length} registered now</p></div>
        <button class="btn ghost sm" data-ws-tab="extensions">Manage</button></div></article>
      <article class="ws-card"><div class="ws-card-head"><span class="ws-glyph">◷</span><div><small>Call activity</small><h4>${workspace.call_total} call${workspace.call_total === 1 ? '' : 's'}</h4>
        <p>${answered} answered in the most recent ${wsCalls().length}</p></div>
        <button class="btn ghost sm" data-ws-tab="calls">View calls</button></div></article>
      <article class="ws-card"><div class="ws-card-head"><span class="ws-glyph">▣</span><div><small>Billing</small><h4>${openInvoices.length} open invoice${openInvoices.length === 1 ? '' : 's'}</h4>
        <p>${money(workspace.numbers.reduce((sum, n) => sum + (n.monthly_price_cents ?? 500), 0))} monthly recurring</p></div>
        <button class="btn ghost sm" data-ws-tab="billing">Review</button></div></article>
    </div>
  </section>`;
}

/* --- Numbers --- */
function wsNumbers() {
  const c = workspace.customer;
  const cards = workspace.numbers.map(x => {
    const sip = workspace.sip_accounts.find(a => a.phone_number === x.number);
    const route = (state.call_routes || []).find(r => r.phone_number === x.number && r.owner_user_id === workspace?.customer?.id);
    return `<article class="ws-card">
      <div class="ws-card-head">
        <span class="ws-glyph">☎</span>
        <div><small>Phone number</small><h4>${esc(x.number)}</h4>
          <div class="tags" style="margin-top:6px">
            ${x.active ? tag('Active', 'on') : tag('Disabled', 'off')}
            ${x.default_outbound ? tag('Default caller ID', 'violet') : ''}
            ${x.discontinue_at ? tag(`Ends ${fmtDay(x.discontinue_at)}`, 'warn') : ''}
          </div>
        </div>
      </div>
      <div class="kv kv-2">
        ${kv('Description', x.description || 'Customer number')}
        ${kv('Inbound extension', x.inbound_extension || 'Not assigned')}
        ${kv('Device', sip?.label || 'No device linked')}
        ${kv('Call flow', route ? 'Configured' : 'Not configured')}
        ${kv('Monthly rate', money(x.monthly_price_cents ?? 500))}
        ${kv('Billing cycle', `Day ${x.billing_cycle_day || 1}`)}
      </div>
      <div class="ws-card-actions">
        <button class="btn ghost sm" data-edit-number="${x.id}">Manage number</button>
        ${route ? '' : `<button class="btn ghost sm" data-ws-tab="routing">Configure routing</button>`}
      </div>
    </article>`;
  }).join('');
  return `<section class="ws-section">
    <div class="ws-section-head"><div><h3>Assigned phone numbers</h3><p>Numbers are provisioned here. The customer controls routing and outbound caller ID.</p></div>
      <button class="btn primary" data-new-for-customer="number:${c.id}">＋ Assign number</button></div>
    <div class="ws-cards">${cards || wsEmpty('No numbers assigned', 'Assign the first phone number to begin provisioning.', '☎')}</div>
  </section>`;
}

/* --- Devices & SIP --- */
/* One number at the top, the devices that answer it below. The primary device is
   the extension the platform generated with the customer's first number. */
let wsDeviceNumber = '';

/* The primary device: the lowest extension of the rows given - the chosen
   number's list when there is one - by its digits, returned as its key so two
   lines' 101s are not confused. With no rows it is the account's main line. */
function primaryKeyIn(rows = null) {
  if (!rows) {
    const declared = String(workspace.primary_extension || '');
    if (declared) return declared;
    rows = workspace.extensions || [];
  }
  return rows.map(x => String(x.key || x.extension))
    .sort((left, right) => Number(extensionDigitsOf(left)) - Number(extensionDigitsOf(right)))[0] || '';
}

function wsChosenNumber() {
  const numbers = (workspace.numbers || []).filter(x => x.active);
  const wanted = String(wsDeviceNumber || '');
  if (numbers.some(x => String(x.number) === wanted)) return wanted;
  const primary = primaryKeyIn();
  return String((numbers.find(x => String(x.inbound_extension) === primary) || numbers[0] || {}).number || '');
}

function wsExtensionsOnNumber(number) {
  const wired = new Set();
  const row = (workspace.numbers || []).find(x => String(x.number) === String(number));
  if (row?.inbound_extension) wired.add(String(row.inbound_extension));
  (workspace.sip_accounts || []).forEach(account => {
    if (String(account.phone_number) === String(number) && account.extension) wired.add(String(account.extension));
  });
  return wired;
}

/* The drawer's one number bar. Devices, routing, calls and recordings all read
   the number chosen here, so the tabs never disagree with each other. */
function wsScopeBar() {
  const numbers = (workspace.numbers || []).filter(x => x.active);
  if (!numbers.length) {
    return '<div class="scope-bar ws-scope"><span class="scope-note">No number yet: assign one and the platform generates its extension.</span></div>';
  }
  const number = wsChosenNumber();
  return `<div class="scope-bar ws-scope">
    <label class="scope-field"><span>Phone number</span>
      <select class="ws-number-select" data-ws-device-number aria-label="Phone number">
        ${numbers.map(x => `<option value="${esc(x.number)}" title="${esc(numberTitle(x))}" ${String(x.number) === String(number) ? 'selected' : ''}>${esc(numberLabel(x))}</option>`).join('')}
      </select></label>
  </div>`;
}

function wsDevices() {
  const c = workspace.customer;
  const number = wsChosenNumber();
  const wired = wsExtensionsOnNumber(number);
  const devices = workspace.sip_accounts.filter(x => !number || String(x.phone_number) === number).map(x => `
    <article class="ws-card">
      <div class="ws-card-head">
        <span class="ws-glyph">◈</span>
        <div><small>Device</small><h4>${esc(x.label)}</h4>
          <p>${esc(x.sip_username)} @ ${esc(x.server)}:${esc(x.port)}</p></div>
        ${registration(x)}
      </div>
      <div class="kv kv-2">
        ${kv('Assigned number', x.phone_number || 'Not linked')}
        ${kv('Extension', x.extension || 'Not linked')}
        ${kv('Transport', String(x.transport).toUpperCase())}
        ${kv('Credential', x.has_password ? 'Stored securely' : 'Password required')}
      </div>
      <div class="ws-card-actions">
        <button class="btn primary sm" data-show-credentials="${x.id}">Credentials</button>
        <button class="btn ghost sm" data-edit-sip="${x.id}">Edit service</button>
      </div>
    </article>`).join('');
  const listed = (workspace.extensions || []).filter(x => !number || String(x.number) === number);
  const primary = primaryKeyIn(listed);
  const extensions = [...listed]
    .sort((left, right) => (Number(wired.has(String(right.extension))) - Number(wired.has(String(left.extension))))
      || Number(extensionDigitsOf(left.extension)) - Number(extensionDigitsOf(right.extension)))
    .map(x => {
      const onNumber = wired.has(String(x.extension));
      return `
      <article class="ws-card ext-card ${onNumber ? 'on-number' : 'other-number'}">
        <div class="ws-card-head">
          <span class="ws-glyph">⌁</span>
          <div><small>Extension ${esc(x.extension)}</small><h4>${esc(x.display_name || 'Unnamed')}</h4>
            <div class="tags" style="margin-top:6px">
              ${x.active ? tag('Active', 'on') : tag('Disabled', 'off')}
              ${String(x.extension) === primary ? tag('Primary', 'violet') : ''}
              ${onNumber ? tag('On this number', 'info') : tag('Other extension')}
              ${x.voicemail_enabled ? tag('Voicemail on', 'info') : tag('Voicemail off')}
            </div></div>
        </div>
        <div class="ws-card-actions">
          <button class="btn primary sm" data-extension-credentials="${esc(x.key || x.extension)}">Credentials</button>
          <button class="btn ghost sm" data-edit-extension="${esc(x.key || x.extension)}">Edit</button>
        </div>
      </article>`;
    }).join('');
  return `<section class="ws-section">
    <div class="ws-section-head"><div><h3>Extensions</h3><p>Internal destinations owned by this customer, and the number each one answers.</p></div>
      <button class="btn ghost" data-new-for-customer="extension:${c.id}">＋ Add extension</button></div>
    <div class="ws-cards">${extensions || wsEmpty('No extensions', 'Add an extension to give this customer an internal destination.', '⌁')}</div>

    <div class="ws-section-head" style="margin-top:26px"><div><h3>Additional SIP accounts</h3><p>Credentials for the phones and softphones this customer connects. The customer can view these too.</p></div>
      <button class="btn primary" data-new-for-customer="sipaccount:${c.id}">＋ Assign SIP service</button></div>
    <div class="ws-cards">${devices || wsEmpty('No SIP service assigned', 'Assign device credentials after provisioning a number.', '◈')}</div>
  </section>`;
}

/* --- Routing --- */
/* The number a flow answers on: a number flow's own, an extension flow's line. */
function flowLine(flow) {
  if (flow.type === 'number') return String(flow.target);
  if (flow.type === 'extension') {
    return String((state.extensions || []).find(x => String(x.extension) === String(flow.target))?.number || '');
  }
  return '';
}

function wsRouting() {
  const owner = workspace?.customer?.id;
  const number = wsChosenNumber();
  // Group flows belong to the customer; number and extension flows to one line.
  const flows = allFlowsFor(owner).filter(flow => flow.type === 'group' || flowLine(flow) === number);
  const labels = {
    number: flow => flow.target,
    extension: flow => `Extension ${extensionLabel(flow.target)}`,
    group: flow => `${(state.groups || []).find(g => String(g.id) === String(flow.target))?.name || 'Group'} (group)`,
  };
  const cards = flows.map(flow => {
    const nodes = flow.nodes || [];
    const label = labels[flow.type](flow);
    return `<article class="ws-card">
      <div class="ws-card-head"><span class="ws-glyph">${flow.type === 'group' ? '◎' : flow.type === 'extension' ? '⌁' : '⌘'}</span>
        <div><small>${flow.type === 'number' ? 'Number call flow' : flow.type === 'extension' ? 'Extension call flow' : 'Group call flow'}</small><h4>${esc(label)}</h4><p>${esc(flow.name)}</p>
          <div class="tags" style="margin-top:6px">${flow.active ? tag('Active', 'on') : tag('Paused', 'off')}${tag(`${nodes.length} step${nodes.length === 1 ? '' : 's'}`)}</div>
        </div>
      </div>
      <div class="ws-flow">${nodes.length ? nodes.map((node, i) => `
        <div class="ws-flow-node">
          <span class="tile ${FLOW_TILES[node.type] || 'tile-ext'}" style="width:32px;height:32px;border-radius:10px;display:grid;place-items:center;color:#fff">${FLOW_ICONS[node.type] || '◇'}</span>
          <div style="flex:1;min-width:0"><b style="font-size:12.5px;text-transform:capitalize">${esc(String(node.type).replaceAll('_', ' '))}</b>
            <small style="display:block;color:var(--text-3);font-size:11px">${esc(node.label || 'Not configured')}</small></div>
          <span class="step">${String(i + 1).padStart(2, '0')}</span>
        </div>`).join('') : '<small style="color:var(--text-3)">No steps configured for this number yet.</small>'}</div>
      <div class="ws-card-actions"><button class="btn ghost sm" data-route-target="${esc(flow.key)}">${state.is_admin ? 'Edit this flow' : 'Open in flow builder'}</button></div>
    </article>`;
  }).join('');
  const unconfigured = workspace.numbers.filter(n => n.number === number && !flows.some(flow => flow.key === flowKey('number', n.number)));
  const flowsFor = type => flows.filter(flow => flow.type === type).length;
  const defaultTarget = number ? flowKey('number', number) : flows[0]?.key || '';
  return `<section class="ws-section">
    <div class="ws-section-head"><div><h3>Call routing</h3><p>${state.is_admin ? "Edit the customer's flows; callers reach them exactly as shown." : "Flows for this customer's numbers, extensions and groups."}</p></div>
      <button class="btn primary" data-route-target="${esc(defaultTarget)}">${state.is_admin ? 'Edit call flows' : 'Open flow builder'}</button></div>
    <div class="ws-status" style="margin-bottom:14px">
      <span class="ws-chip"><b>${flowsFor('number')}</b><small>number flows</small></span>
      <span class="ws-chip"><b>${flowsFor('extension')}</b><small>extension flows</small></span>
      <span class="ws-chip"><b>${flowsFor('group')}</b><small>group flows</small></span>
    </div>
    <div class="ws-cards">${cards || wsEmpty('No call flow configured', 'Open the flow builder to design how inbound calls are routed.', '⌘')}</div>
    ${unconfigured.length ? `<div class="notice" style="margin-top:16px"><span class="glyph">⌘</span><div><b>Numbers without a call flow</b>${unconfigured.map(n => esc(n.number)).join(', ')}</div></div>` : ''}
  </section>`;
}

/* --- Calls / Recordings --- */
function wsCallsTab() {
  const number = wsChosenNumber();
  const rows = wsCalls().filter(call => !number || String(call.caller_id_number) === number);
  return `<section class="ws-section">
    <div class="ws-section-head"><div><h3>Recent calls</h3><p>${rows.length} of the most recent ${wsCalls().length} calls${number ? ` on ${esc(number)}` : ''}, out of ${workspace.call_total} for this customer.</p></div>
      <button class="btn ghost sm" data-ws-goto="calls">Open full call history</button></div>
    <div class="panel" style="overflow:hidden"><div class="table-wrap">${callTable(rows)}</div></div>
  </section>`;
}

function wsRecordingsTab() {
  const number = wsChosenNumber();
  const rows = wsRecordings().filter(call => !number || String(call.caller_id_number) === number);
  return `<section class="ws-section">
    <div class="ws-section-head"><div><h3>Recordings</h3><p>Secure playback for this customer's recorded calls. Only finalised audio can be played.</p></div>
      <button class="btn ghost sm" data-ws-goto="recordings">Open recording library</button></div>
    <div class="ws-cards">${rows.map(x => `
      <article class="ws-card">
        <div class="ws-card-head"><span class="ws-glyph">◉</span>
          <div><small>Extension ${esc(x.extension)}</small><h4>${esc(x.phone)}</h4>
            <p>${esc(fmtDate(x.started_at))} · ${fmtDuration(x.duration_seconds)}</p></div>
          ${statusPill(x.recording_status)}
        </div>
        ${['finalized','available'].includes(x.recording_status) ? `<div style="margin-top:13px;display:flex;align-items:center;gap:11px;flex-wrap:wrap">
          ${waveform()}<audio controls preload="none" src="/admin/api/recordings/${encodeURIComponent(x.call_id)}/file"></audio>
          <a class="btn ghost sm" download href="/admin/api/recordings/${encodeURIComponent(x.call_id)}/file?download=1">Download</a></div>`
        : '<p style="margin-top:11px;color:var(--text-3);font-size:11.5px">Audio becomes available after finalisation.</p>'}
        ${x.ended_at && !['recording','finalizing','deleted'].includes(x.recording_status) ? `<div class="ws-card-actions"><button class="btn danger sm" data-delete-recording="${esc(x.call_id)}">Delete</button></div>` : ''}
      </article>`).join('') || wsEmpty('No recordings', 'Recording is off by default; enable it globally and per extension.', '◉')}</div>
  </section>`;
}

/* --- Requests --- */
function wsRequestsTab() {
  const rows = workspace.requests;
  return `<section class="ws-section">
    <div class="ws-section-head"><div><h3>Customer requests</h3><p>Approve, fulfil or reject provisioning and access requests raised by this customer.</p></div></div>
    <div class="ws-cards">${rows.map(x => `
      <article class="ws-card">
        <div class="ws-card-head"><span class="ws-glyph" style="background:linear-gradient(140deg,#be123c,#e11d48)">↗</span>
          <div><small>${esc(String(x.request_type).replaceAll('_', ' '))}</small><h4>${esc(x.details)}</h4>
            <p>Raised ${esc(fmtDate(x.created_at))}${x.admin_note ? ` · ${esc(x.admin_note)}` : ''}</p></div>
          ${statusPill(x.status)}
        </div>
        ${x.status === 'pending' ? `<div class="ws-card-actions">
          <button class="btn primary sm" data-resolve-request="${x.id}:approved">Approve</button>
          <button class="btn ghost sm" data-assign-request="${x.id}:${x.user_id}">Assign a number</button>
          <button class="btn danger sm" data-resolve-request="${x.id}:rejected">Reject</button>
        </div>` : ''}
      </article>`).join('') || wsEmpty('No requests', 'This customer has not raised any requests.', '↗')}</div>
  </section>`;
}

/* --- Billing --- */
function wsBilling() {
  const invoices = workspace.invoices;
  const open = invoices.filter(i => i.status === 'open');
  const recurring = workspace.numbers.reduce((sum, n) => sum + (n.monthly_price_cents ?? 500), 0);
  return `<section class="ws-section">
    <div class="ws-section-head"><div><h3>Billing &amp; payments</h3><p>Payments are collected externally. Record the outcome here to keep status accurate.</p></div></div>
    <div class="ws-cards">
      <article class="ws-card"><div class="ws-card-head"><span class="ws-glyph">▣</span>
        <div><small>Recurring monthly</small><h4>${money(recurring)}</h4>
          <p>${workspace.numbers.length} number${workspace.numbers.length === 1 ? '' : 's'} at ${money(workspace.numbers[0]?.monthly_price_cents ?? 500)}/month</p></div></div></article>
      <article class="ws-card"><div class="ws-card-head"><span class="ws-glyph" style="background:linear-gradient(140deg,${open.length ? '#b45309,#d97706' : '#15803d,#16a34a'})">${open.length ? '!' : '✓'}</span>
        <div><small>Payment status</small><h4>${open.length ? `${open.length} invoice${open.length === 1 ? '' : 's'} open` : 'All invoices settled'}</h4>
          <p>${money(open.reduce((sum, i) => sum + i.amount_cents, 0))} outstanding</p></div></div></article>
    </div>
    <div class="panel" style="margin-top:16px;overflow:hidden">
      <div class="panel-head"><div><h2>Invoices</h2><p>Full billing history for this customer</p></div></div>
      <div class="table-wrap">${invoices.length ? `
        <table class="data"><thead><tr><th>Invoice</th><th>Number</th><th>Period</th><th>Amount</th><th>Status</th><th>Due</th><th>Action</th></tr></thead>
        <tbody>${invoices.map(x => `<tr>
          <td class="cell-strong">#${esc(x.id)}</td><td>${esc(x.number)}</td>
          <td>${esc(x.period_start)} → ${esc(x.period_end)}</td><td>${money(x.amount_cents)}</td>
          <td>${statusPill(x.status, `invoice-${x.id}`)}</td><td>${esc(fmtDay(x.due_at))}</td>
          <td>${x.status === 'open' ? `<button class="btn ghost sm" data-paid-invoice="${x.id}">Mark paid</button>` : '—'}</td>
        </tr>`).join('')}</tbody></table>` : empty('No invoices', 'Invoices are generated for each assigned number.', '▣')}</div>
    </div>
  </section>`;
}

/* --- Integrations (API keys + webhooks) --- */
function wsIntegrations() {
  const keys = wsOwned('api_keys');
  const hooks = wsOwned('webhooks');
  return `<section class="ws-section">
    <div class="notice secure"><span class="glyph">◇</span><div><b>Customer-owned integrations</b>These keys and endpoints belong to this customer. Signing secrets and key material are never displayed here after creation.</div></div>

    <div class="ws-section-head"><div><h3>API keys</h3><p>Scoped credentials this customer's software uses to call the EIP API.</p></div></div>
    <div class="ws-cards">${keys.map(x => `
      <article class="ws-card"><div class="ws-card-head"><span class="ws-glyph">⌘</span>
        <div><small>API key</small><h4>${esc(x.name)}</h4><p><code>${esc(x.prefix)}…</code> · created ${esc(fmtDay(x.created_at))}</p></div>
        <span class="tag on">Active</span>
      </div>
      <div class="kv">${kv('Scopes', x.scopes === '*' ? 'Full access' : x.scopes)}${kv('Last used', x.last_used_at ? fmtDate(x.last_used_at) : 'Never')}</div>
      <div class="ws-card-actions"><button class="btn danger sm" data-revoke-key="${x.id}">Revoke key</button></div></article>`).join('')
      || wsEmpty('No API keys', 'This customer has not created any integration keys.', '⌘')}</div>

    <div class="ws-section-head" style="margin-top:26px"><div><h3>Webhook endpoints</h3><p>Call lifecycle events pushed to this customer's systems.</p></div></div>
    <div class="ws-cards">${hooks.map(x => `
      <article class="ws-card"><div class="ws-card-head"><span class="ws-glyph">◇</span>
        <div><small>Webhook</small><h4>${esc(x.name)}</h4><p style="word-break:break-all">${esc(x.url)}</p></div>
        ${x.active ? tag('Active', 'on') : tag('Paused', 'off')}
      </div>
      <div class="kv">${kv('Subscribed events', x.events === '*' ? 'All call events' : x.events)}
        ${kv('Signing secret', x.has_token ? 'Configured (hidden)' : 'Not set')}</div>
      <div class="ws-card-actions">
        <button class="btn ghost sm" data-test-webhook="${x.id}">Send test</button>
        <button class="btn ghost sm" data-edit-webhook="${x.id}">Edit</button>
      </div></article>`).join('') || wsEmpty('No webhook endpoints', 'This customer has not subscribed to any events.', '◇')}</div>
  </section>`;
}

function wsActivityTab() {
  return `<section class="ws-section">
    <div class="ws-section-head"><div><h3>Customer activity</h3><p>Provisioning, access and integration changes for this customer.</p></div></div>
    <div class="panel" style="background:transparent;border:0;box-shadow:none"><div class="timeline" style="padding:0">
      ${workspace.activity.map(x => `<div class="tl-item"><b>${esc(x.description)}</b>
        <p>${esc(String(x.action).replaceAll('.', ' '))} · ${esc(x.resource_type)}</p>
        <small>${esc(fmtDate(x.created_at))}</small></div>`).join('') || empty('No activity yet', 'Customer and administrator changes will be recorded here.', '◌')}
    </div></div>
  </section>`;
}

function closeWorkspace() {
  closeOverlay('workspace');
  $('scrim').classList.remove('open');
  workspace = null;
}

/* ============================================================ 26. Events */
/* The workspace's Devices & SIP tab picks a number the same way the customer's
   own page does, and re-renders the tab in place. */
document.addEventListener('change', event => {
  const picker = event.target.closest('[data-ws-device-number]');
  if (!picker) return;
  wsDeviceNumber = picker.value;
  renderWsTab(wsTab, { keepScroll: true });
});
document.addEventListener('click', event => {
  const reveal = event.target.closest('[data-reveal-extension]');
  if (reveal) {
    // Fill the form in place so the operator can see and change the secret.
    api(`/admin/api/extensions/${encodeURIComponent(reveal.dataset.revealExtension)}/credentials`).then(({ credentials }) => {
      const fields = $('modal-fields');
      fields.querySelector('[name=sip_username]').value = credentials.sip_username;
      fields.querySelector('[name=sip_password]').value = credentials.sip_password;
      fields.querySelector('[name=sip_password]').type = 'text';
      notify(`Credentials revealed · register at ${credentials.server || 'your EIP host'}:${credentials.port}`);
    }).catch(error => notify(error.message, true));
  }
});
document.addEventListener('click', async event => {
  // Grouped lists (extensions by customer, recordings/voicemails by extension)
  // collapse from their header, so long lists stay scannable.
  const head = event.target.closest('.acc-head');
  if (head) { head.closest('.acc-item')?.classList.toggle('open'); return; }

  const button = event.target.closest('button');
  if (!button || button.disabled) return;
  const d = button.dataset;
  const keepWorkspace = () => workspace?.customer?.id;

  if (d.retry) return RETRY[d.retry]?.();
  if (d.openCustomer) return openCustomer(Number(d.openCustomer));
  if (d.wsTab) { endQuiet(); return renderWsTab(d.wsTab); }
  if (d.wsGoto) { closeWorkspace(); showPage(d.wsGoto); return; }
  if (d.wsRoute) {
    const number = d.wsRoute;
    closeWorkspace();
    showPage('routing');
    if (number) {
      focusRouteTarget(flowKey('number', number));
    }
    return;
  }
  if (d.showCredentials) return showCredentials(Number(d.showCredentials));
  if (d.editSip) return openModal('sipaccount', state.sip_accounts.find(x => x.id === Number(d.editSip)));

  if (d.toggleSecret !== undefined) {
    const input = button.parentElement.querySelector('[data-secret]');
    if (input) { input.type = input.type === 'password' ? 'text' : 'password'; button.textContent = input.type === 'password' ? 'Show' : 'Hide'; }
    return;
  }
  if (d.copyValue !== undefined) {
    navigator.clipboard?.writeText(d.copyValue);
    notify(`${d.copyLabel || 'Value'} copied`);
    return;
  }
  if (d.copySecret) { navigator.clipboard?.writeText($('created-api-key').value); notify('API key copied'); return; }
  if (d.credCopyAll) {
    const text = credentialSheet ? credentialLines(credentialSheet.credentials) : '';
    navigator.clipboard?.writeText(text);
    notify('Phone setup copied');
    return;
  }
  if (d.credRotate) {
    if (!credentialSheet) return;
    credentialSheet.rotating = !credentialSheet.rotating;
    paintCredentialSheet();
    if (credentialSheet.rotating) setTimeout(() => $('cred-new-password')?.focus(), 60);
    return;
  }
  if (d.credSave) return rotateExtensionPassword(d.credSave, ($('cred-new-password')?.value || '').trim());
  if (d.credGenerate) return rotateExtensionPassword(d.credGenerate, '');

  if (d.removeNode !== undefined) { markRoutingDirty(); flowNodes.splice(Number(d.removeNode), 1); renderFlowNodes(); return; }
  if (d.readNotification) {
    try { await api(`/admin/api/notifications/${d.readNotification}/read`, { method: 'POST' }); await loadState(); }
    catch (error) { notify(error.message, true); }
    return;
  }
  if (d.resolveRequest) {
    const [id, status] = d.resolveRequest.split(':');
    try {
      await api(`/admin/api/requests/${id}/resolve`, { method: 'POST', body: JSON.stringify({ status, admin_note: `Request ${status} by administrator` }) });
      notify(`Request ${status}`);
      const id2 = keepWorkspace(), tab = wsTab;
      await loadState();
      if (id2) await openCustomer(id2, tab, true);
    } catch (error) { notify(error.message, true); }
    return;
  }
  if (d.assignRequest) {
    const [requestId, userId] = d.assignRequest.split(':');
    pendingFulfilRequest = requestId;
    closeWorkspace();
    showPage('numbers');
    openModal('number');
    setTimeout(() => {
      const owner = $('modal-fields').querySelector('[name=owner_user_id]');
      if (owner) { owner.value = userId; owner.dispatchEvent(new Event('change')); }
    }, 0);
    return;
  }
  if (d.newForCustomer) {
    const [type, id] = d.newForCustomer.split(':');
    openModal(type);
    setTimeout(() => {
      const owner = $('modal-fields').querySelector('[name=owner_user_id]');
      if (owner) { owner.value = id; owner.dispatchEvent(new Event('change')); }
      const line = $('modal-fields').querySelector('#extension-number');
      if (line) { line.innerHTML = extensionNumberOptions(null, { owner_user_id: id }); }
      if (type === 'extension') prefillNextExtension();
    }, 0);
    return;
  }
  if (d.page) return showPage(d.page);
  if (d.go) { showPage(d.go); if (d.new) openModal(d.new); return; }
  if (d.open) {
    const type = d.open;
    openModal(type);
    if (type === 'extension') prefillNextExtension();
    return;
  }

  if (d.addExtension) return addExtensionToNumber(d.addExtension);
  if (d.editExtension) return openModal('extension', state.extensions.find(x => (x.key || x.extension) === d.editExtension));
  if (d.softphone) return openSoftphone(d.softphone);
  if (d.extensionCredentials) return showExtensionCredentials(d.extensionCredentials);
  if (d.numberFlow) { showPage('routing'); return focusRouteTarget(flowKey('number', d.numberFlow)); }
  if (d.extensionFlow) {
    showPage('routing');
    return focusRouteTarget(flowKey('extension', d.extensionFlow));
  }
  if (d.routeTarget) {
    showPage('routing');
    return focusRouteTarget(d.routeTarget);
  }
  if (d.editGroup) return openModal('group', (state.groups || []).find(x => String(x.id) === String(d.editGroup)));
  if (d.groupFlow) {
    showPage('routing');
    return focusRouteTarget(flowKey('group', d.groupFlow));
  }
  if (d.deleteGroup) {
    if (!confirm('Delete this group? Its call flow is removed too; the extensions stay.')) return;
    try {
      await api(`/admin/api/groups/${d.deleteGroup}`, { method: 'DELETE' });
      notify('Group deleted');
      await loadState();
      renderFlow(); renderGroups();
    } catch (error) { notify(error.message, true); }
    return;
  }
  if (d.editNumber) return openModal('number', state.phone_numbers.find(x => x.id === Number(d.editNumber)));
  if (d.editProvider) return openModal('provider', state.providers.find(x => x.id === Number(d.editProvider)));
  if (d.editWebhook) return openModal('webhook', state.webhooks.find(x => x.id === Number(d.editWebhook)));
  if (d.editApikey) return openModal('apikey', state.api_keys.find(x => x.id === Number(d.editApikey)));
  if (d.editUser) return openModal('user', state.users.find(x => x.id === Number(d.editUser)));
  if (d.wsEditCustomer) return openModal('user', workspace?.customer);

  if (d.deleteExtension) return remove('extension', d.deleteExtension, d.deleteExtension);
  if (d.deleteNumber) { const item = state.phone_numbers.find(x => x.id === Number(d.deleteNumber)); return remove('number', item.id, item.number); }
  if (d.deleteProvider) { const item = state.providers.find(x => x.id === Number(d.deleteProvider)); return remove('provider', item.id, item.name); }
  if (d.deleteWebhook) { const item = state.webhooks.find(x => x.id === Number(d.deleteWebhook)); return remove('webhook', item.id, item.name); }
  if (d.deleteUser) { const item = state.users.find(x => x.id === Number(d.deleteUser)); return remove('user', item.id, item.username); }
  if (d.deleteSip) {
    if (!confirm('Delete this SIP account and revoke its credentials?')) return;
    try {
      await api(`/admin/api/sip-accounts/${d.deleteSip}`, { method: 'DELETE' });
      notify('SIP account deleted');
      const id = keepWorkspace(), tab = wsTab;
      await loadState();
      if (id) await openCustomer(id, tab, true);
    } catch (error) { notify(error.message, true); }
    return;
  }
  if (d.discontinueNumber) {
    if (!confirm('Discontinue this number at its next monthly renewal? Calls will stop on that date.')) return;
    try {
      const result = await api(`/admin/api/numbers/${encodeURIComponent(d.discontinueNumber)}/discontinue`, { method: 'POST' });
      notify(`Number scheduled to end ${result.discontinue_at}`);
      await loadState();
    } catch (error) { notify(error.message, true); }
    return;
  }
  if (d.paidInvoice) {
    try {
      await api(`/admin/api/invoices/${d.paidInvoice}/status`, { method: 'POST', body: JSON.stringify({ status: 'paid' }) });
      notify('Invoice marked paid');
      const id = keepWorkspace(), tab = wsTab;
      await loadState();
      if (id) await openCustomer(id, tab, true);
    } catch (error) { notify(error.message, true); }
    return;
  }
  if (d.revokeKey) {
    if (!confirm('Permanently delete this API key? Integrations using it will stop working immediately.')) return;
    try {
      await api(`/admin/api/api-keys/${d.revokeKey}`, { method: 'DELETE' });
      notify('API key revoked');
      const id = keepWorkspace(), tab = wsTab;
      await loadState();
      if (id) await openCustomer(id, tab, true);
    } catch (error) { notify(error.message, true); }
    return;
  }
  if (d.defaultNumber) {
    const item = state.phone_numbers.find(x => x.id === Number(d.defaultNumber));
    // The API resolves the caller ID from the number's inbound extension, so a
    // number without one cannot be promoted and must not offer the action.
    if (!item?.inbound_extension) return notify('Assign an extension to this number first', true);
    try {
      await api('/admin/api/numbers/default', { method: 'POST', body: JSON.stringify({ number: item.number, extension: item.inbound_extension }) });
      notify('Default outbound number updated');
      await loadState();
    } catch (error) { notify(error.message, true); }
    return;
  }
  if (d.readVoicemail) return voicemailAction('read', d.readVoicemail);
  if (d.deleteRecording) {
    if (!confirm('Permanently delete this recording or failed recording entry? Saved audio will be removed. Call history will be kept.')) return;
    const button = event.target.closest('[data-delete-recording]');
    if (button) button.disabled = true;
    try {
      await api(`/admin/api/recordings/${encodeURIComponent(d.deleteRecording)}`, {method:'DELETE'});
      if (workspace) {
        const call = (workspace.calls || []).find(row => row.call_id === d.deleteRecording);
        if (call) call.recording_status = 'deleted';
        if (wsTab === 'recordings') renderWsTab(wsTab, {keepScroll:true});
      }
      await loadRecordings();
      notify('Recording deleted; call history kept');
    } catch (error) { notify(error.message, true); }
    finally { if (button) button.disabled = false; }
    return;
  }
  if (d.deleteVoicemail) return voicemailAction('delete', d.deleteVoicemail);
  if (d.testWebhook) {
    try {
      const result = await api(`/admin/api/webhooks/${d.testWebhook}/test`, { method: 'POST' });
      notify(`Webhook delivered — HTTP ${result.status_code}`);
    } catch (error) { notify(error.message, true); }
    return;
  }
});

/* ------------------------------------------------------- 27. Field wiring */
document.addEventListener('change', event => {
  if (event.target.matches('.scope-customer-select')) return applyScopeOwner(event.target.value);
  if (event.target.matches('.customer-number-select')) return applyCustomerNumber(event.target.value);
  return undefined;
});

const wire = (id, event, handler) => $(id)?.addEventListener(event, handler);
['customer-search', 'extension-search', 'number-search'].forEach(id => wire(id, 'input', () => ({ 'customer-search': renderCustomers, 'extension-search': renderExtensions, 'number-search': renderNumbers }[id]())));
wire('sip-search', 'input', () => { renderExtensionCredentials(); renderSipAccounts(); });
wire('call-search', 'input', () => debounce(() => { callOffset = 0; loadCalls(); }));
wire('recording-search', 'input', () => debounce(() => { recordingOffset = 0; loadRecordings(); }));
wire('voicemail-search', 'input', () => debounce(loadVoicemails));
['call-extension', 'call-status'].forEach(id => wire(id, 'change', () => { callOffset = 0; loadCalls(); }));
['recording-extension', 'recording-from', 'recording-to'].forEach(id => wire(id, 'change', () => { recordingOffset = 0; loadRecordings(); }));
['voicemail-extension', 'voicemail-folder'].forEach(id => wire(id, 'change', loadVoicemails));
wire('refresh-calls', 'click', loadCalls);
wire('refresh-recordings', 'click', loadRecordings);
wire('refresh-voicemails', 'click', loadVoicemails);

wire('modal-form', 'submit', saveModal);
wire('modal-close', 'click', closeModal);
wire('modal-cancel', 'click', closeModal);
wire('modal', 'click', event => { if (event.target === $('modal')) closeModal(); });
wire('ws-close', 'click', closeWorkspace);
wire('menu', 'click', () => { $('sidebar').classList.add('open'); $('scrim').classList.add('open'); });
wire('scrim', 'click', () => {
  $('sidebar').classList.remove('open');
  if ($('workspace').classList.contains('open')) closeWorkspace();
  else $('scrim').classList.remove('open');
});
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  if ($('greeting-modal').classList.contains('open')) closeGreetingModal();
  else if ($('modal').classList.contains('open')) closeModal();
  else if ($('flow-config-modal').classList.contains('open')) closeOverlay('flow-config-modal');
  else if ($('workspace').classList.contains('open')) closeWorkspace();
  else $('sidebar').classList.remove('open');
});
wire('topbar', 'click', () => {});

wire('read-all-notifications', 'click', async () => {
  try { await api('/admin/api/notifications/read-all', { method: 'POST' }); notify('Notifications marked as read'); await loadState(); }
  catch (error) { notify(error.message, true); }
});
wire('theme-toggle', 'click', toggleSkin);
wire('request-number', 'click', () => openModal('request'));
wire('journey-dismiss', 'click', () => setJourneyHidden(true));
wire('journey-restore-btn', 'click', () => setJourneyHidden(false));
wire('logout', 'click', async () => {
  try { await api('/admin/logout', { method: 'POST' }); } finally { location = '/login'; }
});

/* Call-flow canvas: click to configure, drag to reorder, palette drag to add. */
wire('flow-config-form', 'submit', saveFlowConfig);
wire('flow-config-close', 'click', () => closeOverlay('flow-config-modal'));
wire('flow-config-cancel', 'click', () => closeOverlay('flow-config-modal'));
wire('flow-config-modal', 'click', event => { if (event.target === $('flow-config-modal')) closeOverlay('flow-config-modal'); });
wire('flow-nodes', 'click', event => {
  if (!canDesignFlows() || event.target.closest('[data-remove-node]')) return;
  const node = event.target.closest('[data-flow-index]');
  if (node) openFlowConfig(Number(node.dataset.flowIndex));
});
wire('flow-nodes', 'dragstart', event => {
  const node = event.target.closest('[data-flow-index]');
  if (node && canDesignFlows()) event.dataTransfer.setData('application/x-flow-index', node.dataset.flowIndex);
});
wire('flow-nodes', 'dragover', event => event.preventDefault());
wire('flow-nodes', 'drop', event => {
  const target = event.target.closest('[data-flow-index]');
  const rawIndex = event.dataTransfer.getData('application/x-flow-index');
  const source = rawIndex === '' ? NaN : Number(rawIndex);
  if (target && Number.isInteger(source) && canDesignFlows()) {
    event.preventDefault();
    event.stopPropagation();
    markRoutingDirty();
    const [node] = flowNodes.splice(source, 1);
    flowNodes.splice(Number(target.dataset.flowIndex), 0, node);
    renderFlowNodes();
  }
});
const dragSurface = $('flow-canvas');
const dragging = (el, on) => el?.classList.toggle('dragging', on);
/* A flow belongs to one customer, so designing one always happens inside a
   customer: the signed-in customer is that customer, an administrator picks one
   in the owner selector first. */
const canDesignFlows = () => !state.is_admin || routingOwner() !== null;
const flowDesignHint = () => 'Choose a customer above to design their call flows';

/* The save button is the one control on this page with consequences, so it says
   what it is doing. A disabled button whose reason lives in a tooltip reads as
   broken; instead it stays live, and the toolbar prints the reason. */
let saveFlowBusy = false;
function lockRoutingSave(busy) {
  const workspace = $('routing-workspace');
  if (workspace) { workspace.inert = busy; workspace.toggleAttribute('inert', busy); }
  document.querySelectorAll('[data-routing-mode]').forEach(button => { button.disabled = busy; });
  $('save-route').disabled = busy || $('page-routing').dataset.hasTarget !== 'true';
}
const SAVE_FLOW_LABELS = { ready: 'Save flow', blocked: 'Save flow', saving: 'Saving…', saved: 'Saved ✓' };
function setSaveFlowState(state, detail) {
  const save = $('save-route');
  if (!save) return;
  save.textContent = SAVE_FLOW_LABELS[state] || SAVE_FLOW_LABELS.ready;
  save.dataset.state = state;
  lockRoutingSave(saveFlowBusy || state === 'saving');
  save.title = detail || (state === 'blocked' ? flowDesignHint() : '');
  const hint = $('flow-save-hint');
  if (hint) {
    hint.textContent = detail || (state === 'blocked' ? flowDesignHint() : '');
    hint.hidden = !hint.textContent;
  }
}
document.querySelectorAll('[data-node-type]').forEach(button => {
  button.addEventListener('dragstart', event => {
    if (!canDesignFlows()) return;
    event.dataTransfer.setData('text/plain', button.dataset.nodeType);
    dragging(button, true);
  });
  button.addEventListener('dragend', () => dragging(button, false));
  button.onclick = () => {
    if (!canDesignFlows()) return notify(flowDesignHint(), true);
    if (!nodeTypeAllowed(button.dataset.nodeType)) return notify('This step belongs to the main number\'s journey, not to a desk', true);
    addRoutingStep(button.dataset.nodeType);
  };
});
wire('flow-nodes', 'dragstart', event => dragging(event.target.closest('[data-flow-index]'), true));
wire('flow-nodes', 'dragend', event => dragging(event.target.closest('[data-flow-index]'), false));
if (dragSurface) {
  let depth = 0;
  dragSurface.addEventListener('dragenter', () => { depth += 1; dragSurface.classList.add('drag-over'); });
  dragSurface.addEventListener('dragleave', () => { depth -= 1; if (depth <= 0) { depth = 0; dragSurface.classList.remove('drag-over'); } });
  dragSurface.addEventListener('dragover', event => event.preventDefault());
  dragSurface.addEventListener('drop', event => {
    event.preventDefault();
    depth = 0;
    dragSurface.classList.remove('drag-over');
    const type = canDesignFlows() ? event.dataTransfer.getData('text/plain') : '';
    if (type && !nodeTypeAllowed(type)) return notify('This step belongs to the main number\'s journey, not to a desk', true);
    if (type) addRoutingStep(type);
  });
}
document.querySelectorAll('[data-routing-mode]').forEach(button => {
  button.addEventListener('click', () => {
    const mode = button.dataset.routingMode;
    if (mode === routingMode || !allowRoutingNavigation()) return;
    routingMode = mode;
    const available = routingResources(mode);
    const remembered = routingLastTarget.get(`${routingOwner()}:${mode}`);
    const next = available.find(item => item.key === remembered) || available[0];
    if (next) focusRouteTarget(next.key);
    else applyFlowTarget('');
  });
  button.addEventListener('keydown', event => {
    if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
    event.preventDefault();
    const buttons = [...document.querySelectorAll('[data-routing-mode]')];
    const next = event.key === 'Home' ? buttons[0] : event.key === 'End' ? buttons[1] : buttons.find(other => other !== button);
    next.click(); next.focus();
  });
});
wire('routing-workflow-search', 'input', event => {
  routingSearch[routingMode] = event.target.value;
  renderRoutingChoices();
});
wire('routing-workflow-options', 'click', event => {
  const option = event.target.closest('[data-workflow-key]');
  if (option) {
    focusRouteTarget(option.dataset.workflowKey);
    event.currentTarget.querySelector('[aria-selected="true"]')?.focus({preventScroll:true});
  }
});
wire('routing-workflow-options', 'keydown', event => {
  if (!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Home','End'].includes(event.key)) return;
  const options = [...event.currentTarget.querySelectorAll('[data-workflow-key]')];
  if (!options.length) return;
  event.preventDefault();
  const index = options.indexOf(document.activeElement);
  const step = ['ArrowLeft','ArrowUp'].includes(event.key) ? -1 : 1;
  const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1 : (index + step + options.length) % options.length;
  options.forEach((option, i) => { option.tabIndex = i === next ? 0 : -1; });
  options[next].focus();
});
wire('flow-nodes', 'change', event => {
  if (event.target.closest('.desk-editor')) { markRoutingDirty(); syncDeskActionVisibility(); }
});
wire('flow-nodes', 'input', event => {
  if (event.target.closest('.desk-editor')) markRoutingDirty();
});
wire('flow-nodes', 'keydown', event => {
  if ((event.key === 'Enter' || event.key === ' ') && event.target.matches('[data-flow-index]')) {
    event.preventDefault(); openFlowConfig(Number(event.target.dataset.flowIndex));
  }
});
wire('route-target', 'change', () => { focusRouteTarget($('route-target').value); renderRouteTargets(currentFlowKey()); });
wire('route-extension', 'change', () => { focusRouteTarget($('route-extension').value); renderCustomerRoutePickers(currentFlowKey()); });
wire('save-route', 'click', async () => {
  if (saveFlowBusy) return;                       // one save at a time
  if (!canDesignFlows()) { setSaveFlowState('blocked'); return notify(flowDesignHint(), true); }
  const { type, target } = flowTargetParts(currentFlowKey());
  if (type === 'extension' && !syncDeskHandling()) return;
  if (!type || !target) {
    return notify(state.is_admin ? 'Add a number, extension or group first' : 'Pick the main line or a desk to edit', true);
  }
  if (!flowNodes.length || flowNodes.some(n => !n.configured)) return notify('Add and configure every routing step before saving', true);
  if (type === 'extension' && flowNodes.some(n => !nodeTypeAllowed(n.type, 'extension'))) {
    return notify('A desk can only ring and take messages — move the journey steps to the main number', true);
  }
  const label = type === 'number' ? `the main line ${target}` : `${type} ${target}`;
  saveFlowBusy = true;
  setSaveFlowState('saving');
  try {
    const payload = type === 'number'
      ? { target_type: 'number', phone_number: target, target, owner_user_id: flowOwnerId(), name: savedFlowFor('number', target)?.name || 'Main call flow' }
      : { target_type: type, target, owner_user_id: flowOwnerId(), name: savedFlowFor(type, target)?.name || (type === 'group' ? 'Group call flow' : 'Extension call flow') };
    const result = await api('/admin/api/call-routes', { method: 'POST', body: JSON.stringify({ ...payload, ...(type === 'extension' ? {ring_sources: deskRingSources} : {}), route: { nodes: flowNodes }, active: true }) });
    notify((result.auto_ivr || []).length
      ? `Call flow saved for ${label}; a phone menu was added automatically`
      : `Call flow saved for ${label}`);
    if (result.warning) notify(`Flow saved, but not applied to Asterisk: ${result.warning}`, true);
    routingDirty = false;
    setSaveFlowState('saved', result.warning ? 'Saved — PBX apply failed' : `Saved for ${label}`);
    const id = workspace?.customer?.id, tab = wsTab;
    await loadState();
    if (id) await openCustomer(id, tab, true);
    // Leave the confirmation up long enough to read, then go back to normal.
    setTimeout(() => { if (!saveFlowBusy && !routingDirty && $('save-route').dataset.state === 'saved') setSaveFlowState(canDesignFlows() ? 'ready' : 'blocked'); }, 1900);
  } catch (error) {
    notify(error.message, true);
    setSaveFlowState(canDesignFlows() ? 'ready' : 'blocked');
  } finally {
    saveFlowBusy = false;
    lockRoutingSave(false);
    renderRoutingChoices();
  }
});

/* ------------------------------------------------------------- 28. Forms */
/* The customer's own call defaults. An administrator never writes these: the
   endpoint refuses them, and the form is customer-only markup. */
/* The customer's Numbers page no longer carries a call-defaults editor: how a
   line answers is designed in Call Routing, and the stored defaults stay in the
   payload for the API. The endpoint below is kept because the promise it makes -
   a customer may save their own defaults, an administrator may not - is still
   the contract; there is simply no second form fighting the flow builder.
   Re-enable by restoring the form in the Numbers markup and this wire.
wire('call-defaults-form', 'submit', async event => {
  event.preventDefault();
  try {
    await api('/admin/api/call-defaults', { method: 'POST', body: JSON.stringify({
      outbound: val('default-extension'), fallback: val('inbound-fallback'),
    }) });
    notify('Call defaults saved');
    await loadState();
  } catch (error) { notify(error.message, true); }
});
*/
/* The platform recording switch. Flipping it is the whole interaction: it saves,
   then reloads state so both consoles show the same rule. */
wire('platform-recording', 'change', async event => {
  const toggle = event.target;
  const wanted = toggle.checked;
  toggle.disabled = true;
  try {
    const result = await api('/admin/api/settings', { method: 'POST', body: JSON.stringify({ recording_enabled: wanted }) });
    notify(wanted ? 'Recording allowed platform-wide' : 'Recording stopped platform-wide');
    if (result?.warning) notify(`Saved, but the running Asterisk configuration did not change: ${result.warning}`, true);
    await loadState();
  } catch (error) {
    toggle.checked = !wanted;
    notify(error.message, true);
  } finally {
    toggle.disabled = false;
  }
});

/* The platform's own address, not the carrier trunk: an administrator sets it
   once and every SIP sheet, API base and documentation example follows. */
wire('service-address-form', 'submit', async event => {
  event.preventDefault();
  try {
    const result = await api('/admin/api/settings', { method: 'POST', body: JSON.stringify({
      service_host: val('service-host').trim(), service_sip_port: val('service-sip-port').trim() || '5060',
      service_web_host: val('service-web-host').trim(),
      sip_auth_digest: val('service-sip-digest') || 'md5',
      ice_servers: val('service-ice-servers').trim(),
    }) });
    // Saved, but not applied: the renderer refuses to advertise a media
    // address SDP cannot use, so say exactly why the phones saw no change.
    if (result?.warning) notify(`Saved, but the running Asterisk configuration did not change: ${result.warning}`, true);
    else notify('Server addresses saved');
    await loadState();
  } catch (error) { notify(error.message, true); }
});
wire('service-address-reset', 'click', async () => {
  try {
    const result = await api('/admin/api/settings', { method: 'POST', body: JSON.stringify({ service_host: '', service_web_host: '', service_sip_port: '5060', sip_auth_digest: 'md5' }) });
    if (result?.warning) notify(`Saved, but the running Asterisk configuration did not change: ${result.warning}`, true);
    else notify('Server addresses cleared — the console address is used');
    await loadState();
  } catch (error) { notify(error.message, true); }
});
wire('email-form', 'input', () => { emailSettingsDirty = true; });
wire('email-form', 'change', () => { emailSettingsDirty = true; });
wire('profile-email', 'input', () => { profileEmailDirty = true; });

function emailFeedback(message, error = false) {
  $('email-feedback').textContent = message;
  notify(message, error);
}
async function saveEmailSettings() {
  const result = await api('/admin/api/email-config', { method: 'POST', body: JSON.stringify({
    enabled: $('email-enabled').checked, api_key: val('email-key'),
    from_email: val('email-from'), from_name: val('email-name'),
    transcription_enabled: $('transcription-enabled').checked,
  }) });
  $('email-key').value = '';
  emailSettingsDirty = false;
  state.email_config = result.email_config || state.email_config;
  renderEmailSettings();
}
async function emailAction(test) {
  if (emailSettingsBusy) return;
  if (!$('email-form').reportValidity()) return;
  if (test && !val('email-test')) return emailFeedback('Enter a valid test recipient email.', true);
  emailSettingsBusy = true;
  // Freeze the draft while saving. Never clear/overwrite edits made in flight.
  const controls = [...$('email-form').querySelectorAll('input, select, button')];
  controls.forEach(control => { control.disabled = true; });
  $('email-feedback').textContent = test ? 'Saving settings and requesting test email…' : 'Saving email settings…';
  try {
    await saveEmailSettings();
    if (test) {
      const result = await api('/admin/api/email-config/test', { method: 'POST', body: JSON.stringify({ email: val('email-test'), result_only: true }) });
      if (result.ok !== true) throw Error(result.error || 'Email test failed. Check your email provider settings.');
      emailFeedback('Test accepted by Elastic Email. Check your inbox/spam and Elastic Email activity for delivery.');
    } else {
      emailFeedback('Email configuration saved. A blank key keeps the saved Elastic Email key.');
    }
  } catch (error) {
    emailFeedback(error.message, true);
  } finally {
    emailSettingsBusy = false;
    controls.forEach(control => { control.disabled = false; });
    // Updating key status must not depend on a changed polling signature.
    renderEmailSettings();
  }
  await loadState();
}
wire('email-form', 'submit', event => { event.preventDefault(); emailAction(false); });

/* ------------------------------------------------------------ 17b. SMS */
let smsConfigDirty = false;
let smsConfigBusy = false;

function renderSmsConfig() {
  const config = state.sms_config || {};
  if (!smsConfigDirty && !smsConfigBusy) {
    $('sms-enabled').checked = !!config.enabled;
    $('sms-space').value = config.space || '';
    $('sms-project').value = config.project_id || '';
  }
  $('sms-token-status').textContent = config.has_api_token ? 'API token configured — leave blank to keep it' : 'No API token configured';
  $('sms-signing-status').textContent = config.has_signing_key ? 'Signing key configured — leave blank to keep it' : 'No signing key configured';
  $('sms-token').placeholder = config.has_api_token ? 'Leave blank to keep existing' : 'Enter SignalWire API token';
  $('sms-signing-key').placeholder = config.has_signing_key ? 'Leave blank to keep existing' : 'Enter SignalWire signing key';
}

function smsFromOptions() {
  const owner = state.is_admin && $('sms-owner').value ? Number($('sms-owner').value) : null;
  return (state.phone_numbers || []).filter(x => x.active && (owner === null || Number(x.owner_user_id) === owner));
}

function renderSmsSend() {
  const options = smsFromOptions();
  const current = $('sms-from').value;
  $('sms-from').innerHTML = options.length
    ? options.map(x => `<option value="${esc(x.number)}"${x.number === current ? ' selected' : ''}>${esc(x.number)}${x.name ? ` — ${esc(x.name)}` : ''}</option>`).join('')
    : '<option value="">No active numbers</option>';
  if (state.is_admin) {
    const customers = activeCustomers();
    const currentOwner = $('sms-owner').value;
    $('sms-owner').innerHTML = customers.map(u => `<option value="${esc(u.id)}"${String(u.id) === String(currentOwner) ? ' selected' : ''}>${esc(u.name || u.username || u.email || `Customer ${u.id}`)}</option>`).join('');
  }
}

function renderSmsHistory(rows) {
  paint('sms-history', rows.length ? `
    <table class="data"><thead><tr><th>Direction</th><th>From</th><th>To</th><th>Message</th><th>Status</th><th>Time</th></tr></thead>
    <tbody>${rows.map(x => `<tr>
      <td>${tag(x.direction, x.direction === 'inbound' ? 'info' : '')}</td>
      <td>${esc(x.from_number)}</td><td>${esc(x.to_number)}</td>
      <td>${esc(x.body)}</td><td>${esc(x.status)}${x.error_code ? `<span class="cell-sub">Error ${esc(x.error_code)}</span>` : ''}</td>
      <td>${esc(fmtDate(x.created_at))}</td>
    </tr>`).join('')}</tbody></table>` : empty('No messages yet', 'Sent and received texts will appear here.', '☏'));
}

async function loadSms() {
  try {
    if (state.is_admin) {
      const result = await api('/admin/api/sms-config');
      state.sms_config = result.sms_config || {};
      renderSmsConfig();
    }
    renderSmsSend();
    const params = new URLSearchParams({ limit: '50' });
    if (state.is_admin && $('sms-owner').value) params.set('owner_user_id', $('sms-owner').value);
    const result = await api(`/admin/api/sms/messages?${params}`);
    renderSmsHistory(result.messages || []);
  } catch (error) { notify(error.message, true); }
}

wire('sms-config-form', 'input', () => { smsConfigDirty = true; });
wire('sms-config-form', 'change', () => { smsConfigDirty = true; });
wire('sms-config-form', 'submit', async event => {
  event.preventDefault();
  if (smsConfigBusy || !$('sms-config-form').reportValidity()) return;
  smsConfigBusy = true;
  try {
    const result = await api('/admin/api/sms-config', { method: 'POST', body: JSON.stringify({
      enabled: $('sms-enabled').checked, space: val('sms-space'), project_id: val('sms-project'),
      api_token: val('sms-token'), signing_key: val('sms-signing-key'),
    }) });
    $('sms-token').value = '';
    $('sms-signing-key').value = '';
    smsConfigDirty = false;
    state.sms_config = result.sms_config || state.sms_config;
    renderSmsConfig();
    $('sms-config-feedback').textContent = 'SMS configuration saved. A blank secret keeps the saved value.';
    notify('SMS configuration saved');
  } catch (error) {
    $('sms-config-feedback').textContent = error.message;
    notify(error.message, true);
  } finally { smsConfigBusy = false; }
});

wire('sms-owner', 'change', () => { renderSmsSend(); loadSms(); });
wire('sms-send-form', 'submit', async event => {
  event.preventDefault();
  if (!$('sms-from').value || !$('sms-to').value.trim() || !$('sms-body').value.trim()) {
    $('sms-send-feedback').textContent = 'Choose a From number, enter a recipient and a message.';
    return;
  }
  $('sms-send-feedback').textContent = 'Sending…';
  try {
    const result = await api('/admin/api/sms/send', { method: 'POST', body: JSON.stringify({
      from: $('sms-from').value, to: $('sms-to').value.trim(), body: $('sms-body').value.trim(),
      ...(state.is_admin ? { owner_user_id: Number($('sms-owner').value) } : {}),
    }) });
    $('sms-send-feedback').textContent = `Message accepted by SignalWire (${result.sid || 'no SID'}). Delivery status will update when the callback arrives.`;
    $('sms-body').value = '';
    await loadSms();
  } catch (error) {
    $('sms-send-feedback').textContent = error.message;
    notify(error.message, true);
  }
});
wire('test-email', 'click', () => emailAction(true));
wire('profile-recording-form', 'submit', async event => {
  event.preventDefault();
  try {
    await api('/admin/api/profile/recording', { method: 'POST', body: JSON.stringify({ enabled: $('profile-recording').checked }) });
    notify('Recording preference updated');
    await loadState();
  } catch (error) { notify(error.message, true); }
});
wire('profile-email-form', 'submit', async event => {
  event.preventDefault();
  try {
    await api('/admin/api/profile/email', { method: 'POST', body: JSON.stringify({ email: val('profile-email') }) });
    profileEmailDirty = false;
    notify('Account email updated');
    await loadState();
  } catch (error) { notify(error.message, true); }
});
wire('password-form', 'submit', async event => {
  event.preventDefault();
  if ($('new-password').value !== $('confirm-password').value) return notify('Passwords do not match', true);
  try {
    await api('/admin/api/password', { method: 'POST', body: JSON.stringify({ password: $('new-password').value }) });
    event.target.reset();
    notify('Password changed');
  } catch (error) { notify(error.message, true); }
});

/* -------------------------------------------------------------- 29. Boot */
window.addEventListener('scroll', () => $('topbar')?.classList.toggle('scrolled', window.scrollY > 6), { passive: true });
window.addEventListener('resize', () => { if (workspace) moveTabInk(); }, { passive: true });
// Webfonts change tab widths after first paint; realign the indicator once loaded.
document.fonts?.ready.then(() => { if (workspace) moveTabInk(); });

loadState().then(() => {
  const requested = location.hash.slice(1) === 'sipaccounts' ? 'extensions' : location.hash.slice(1);
  showPage(pageMeta[requested] ? requested : (state.is_admin ? 'users' : 'dashboard'));
});

setInterval(checkHealth, 30000);
setInterval(() => {
  if (document.hidden || $('modal').classList.contains('open')) return;
  loadState();
}, 15000);
setInterval(() => { if (!document.hidden) refreshDeviceStatus(); }, 8000);
// Live platform activity for an administrator: calls in flight, load and the
// recording work in progress. Small and in-place, so it never competes with the
// console for attention or repaints.
setInterval(() => { if (!document.hidden) loadSystem(); }, 5000);

wire('greeting-extension', 'change', () => { $('greeting-upload').value = ''; loadGreeting(); });
wire('greeting-save', 'click', () => changeGreeting(false));
wire('greeting-reset', 'click', () => changeGreeting(true));


function closeGreetingModal() {
  if (greetingBusy) return;
  $('greeting-preview').pause();
  closeOverlay('greeting-modal');
  $('open-greeting-modal').focus();
}
wire('open-greeting-modal', 'click', () => {
  renderGreetingNumbers(chosenCustomerNumber());
  const select = $('greeting-extension');
  const mailbox = val('voicemail-extension');
  if ([...select.options].some(option => option.value === mailbox)) select.value = mailbox;
  if (!select.value && select.options.length === 2) select.selectedIndex = 1;
  $('greeting-upload').value = '';
  openOverlay('greeting-modal');
  loadGreeting();
  $('greeting-number').focus();
});
wire('greeting-number', 'change', () => { $('greeting-extension').value = ''; $('greeting-upload').value = ''; renderGreetingExtensions(); loadGreeting(); });
wire('greeting-modal-close', 'click', closeGreetingModal);
wire('greeting-modal-done', 'click', closeGreetingModal);
wire('greeting-modal', 'click', event => { if (event.target === $('greeting-modal')) closeGreetingModal(); });
wire('greeting-modal', 'keydown', event => {
  if (event.key !== 'Tab') return;
  const items = [...$('greeting-modal').querySelectorAll('button, select, input, audio[controls], [tabindex="0"]')]
    .filter(node => !node.disabled && !node.hidden && node.getClientRects().length);
  const first = items[0], last = items[items.length - 1];
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
});


// Paginate rendered account lists without replacing their interactive nodes.
// Server-backed Calls/Recordings use the same controls above and API offsets.
function installListPagination(id) {
  const host = $(id);
  if (!host) return;
  const pager = document.createElement('div');
  pager.id = `${id}-pager`; pager.className = 'pager';
  pager.setAttribute('aria-label', `${id.replaceAll('-', ' ')} pagination`);
  host.after(pager);
  let offset = 0, signature = '';
  function refresh() {
    const tableRows = [...host.querySelectorAll('tbody > tr')];
    const groupedRows = [...host.querySelectorAll('.acc-body > .row')];
    const rows = tableRows.length ? tableRows : groupedRows.length ? groupedRows
      : [...host.children].filter(node => !node.matches('.empty, .error-state, .loading-state'));
    const nextSignature = rows.map(row => row.textContent).join('\n');
    if (signature !== nextSignature) { offset = 0; signature = nextSignature; }
    const size = listPageSize(pager.id);
    offset = Math.min(offset, Math.max(0, Math.ceil(rows.length / size) - 1) * size);
    rows.forEach((row, index) => { row.hidden = index < offset || index >= offset + size; });
    host.querySelectorAll('.acc-item').forEach(group => {
      group.hidden = ![...group.querySelectorAll('.acc-body > .row')].some(row => !row.hidden);
    });
    renderPager(pager.id, rows.length, offset, value => { offset = value; refresh(); });
  }
  new MutationObserver(refresh).observe(host, {childList: true, subtree: true});
  refresh();
}
['number-list', 'extension-list', 'sip-account-list', 'group-list', 'routing-workflow-options',
 'voicemail-list', 'subscription-list', 'invoice-list', 'notification-list', 'user-list',
 'platform-admin-list', 'api-key-list', 'webhook-list', 'webhook-delivery-list',
 'email-delivery-list', 'request-list', 'activity-list', 'provider-list'].forEach(installListPagination);
