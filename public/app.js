/* DAM WhatsApp Agent — front-end integration module.
 * Wires the static page designs to the Django + Python APIs.
 */

const SESSION_KEY = 'wa-auth-v2';
const STATE_CACHE_PREFIX = 'wa-state-v2:';
const KNOWLEDGE_CACHE_PREFIX = 'wa-knowledge-v2:';
const SENDLOG_CACHE_PREFIX = 'wa-sendlog-v2:';

function clearStoredCaches() {
  try {
    const keys = [];
    for (let i = 0; i < localStorage.length; i += 1) {
      const key = localStorage.key(i);
      if (key && (key.startsWith(STATE_CACHE_PREFIX) || key.startsWith(KNOWLEDGE_CACHE_PREFIX) || key.startsWith(SENDLOG_CACHE_PREFIX))) keys.push(key);
    }
    keys.forEach(key => localStorage.removeItem(key));
  } catch (e) {}
}

/* ----------------------------- session helpers ---------------------------- */
function loadSession() {
  try {
    const raw = JSON.parse(localStorage.getItem(SESSION_KEY) || 'null');
    if (raw && raw.uid && raw.token) return raw;
    return null;
  } catch (e) {
    return null;
  }
}
let _session = loadSession();

function saveSession(value) {
  if (!value || typeof value !== 'object' || !value.uid || !value.token) return;
  const prevUid = _session && _session.uid;
  if (prevUid && prevUid !== value.uid) {
    _state = null;
    clearStoredCaches();
  }
  _session = value;
  try { localStorage.setItem(SESSION_KEY, JSON.stringify(value)); } catch (e) {}
}
function clearSession() {
  _session = null;
  _state = null;
  try { localStorage.removeItem(SESSION_KEY); } catch (e) {}
  clearStoredCaches();
}
function authHeaders(extra) {
  const headers = new Headers(extra || {});
  if (_session && _session.uid && _session.token) {
    headers.set('X-User-Id', _session.uid);
    headers.set('X-Session-Token', _session.token);
    try { headers.set('X-User-Session', encodeURIComponent(JSON.stringify(_session))); } catch (e) {}
  }
  return headers;
}

/* -------------------------------- utilities ------------------------------- */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
function esc(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}
function on(id, type, fn) {
  const node = typeof id === 'string' ? document.getElementById(id) : id;
  if (node) node.addEventListener(type, fn);
  return node;
}
function setText(sel, text) {
  $$(sel).forEach(node => { node.textContent = text == null ? '' : String(text); });
}
function showReply(id, message, ok) {
  const node = typeof id === 'string' ? document.getElementById(id) : id;
  if (!node) return;
  node.hidden = !message;
  node.textContent = message || '';
  node.classList.toggle('error', ok === false);
  node.classList.toggle('ok', ok === true);
}
function fmtTime(ts) {
  if (!ts) return '';
  const date = typeof ts === 'number' ? new Date(ts * (ts < 1e12 ? 1000 : 1)) : new Date(ts);
  if (Number.isNaN(date.getTime())) return String(ts);
  const diff = (Date.now() - date.getTime()) / 1000;
  if (diff < 60) return 'Just now';
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  return date.toLocaleString();
}
let toastTimer = null;
function toast(message, kind) {
  let node = document.getElementById('toast');
  if (!node) {
    node = document.createElement('div');
    node.id = 'toast';
    node.setAttribute('role', 'status');
    document.body.appendChild(node);
  }
  node.textContent = message || '';
  node.className = `on ${kind || 'ok'}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.className = kind || 'ok'; }, 3200);
}
function parseList(value) {
  return String(value || '').split(',').map(part => part.trim()).filter(Boolean);
}
function initials(name) {
  const parts = String(name || 'D').trim().split(/\s+/).filter(Boolean);
  if (!parts.length) return 'D';
  return (parts.length > 1 ? parts[0][0] + parts[1][0] : parts[0].slice(0, 2)).toUpperCase();
}
function setBusy(button, busy, label) {
  if (!button) return;
  if (busy) {
    if (!button.dataset.label) button.dataset.label = button.textContent;
    button.disabled = true;
    button.innerHTML = '<span class="spinner" aria-hidden="true"></span>';
  } else {
    button.disabled = false;
    if (label) button.textContent = label;
    else if (button.dataset.label) button.textContent = button.dataset.label;
  }
}

/* --------------------------------- API layer ------------------------------ */
async function parseResponse(response) {
  let data = null;
  const text = await response.text();
  if (text) {
    try { data = JSON.parse(text); } catch (e) { data = { ok: false, error: text.slice(0, 300) }; }
  }
  if (!data || typeof data !== 'object') data = {};
  if (!response.ok) {
    const error = data.error || data.message || `Request failed (${response.status})`;
    const err = new Error(error);
    err.status = response.status;
    err.data = data;
    throw err;
  }
  return data;
}
async function api(path, options = {}) {
  const opts = { method: options.method || 'GET', headers: authHeaders(options.headers || {}) };
  if (options.body instanceof FormData) {
    opts.body = options.body;
  } else if (options.body !== undefined) {
    opts.headers.set('Content-Type', 'application/json');
    opts.body = JSON.stringify(options.body);
  }
  const response = await fetch(path, opts);
  try {
    return await parseResponse(response);
  } catch (err) {
    if (response.status === 401 && path.startsWith('/api/tenant')) {
      clearSession();
      if (location.pathname.startsWith('/console')) location.replace('/login');
    }
    throw err;
  }
}
const tenant = (path, options) => api(`/api/tenant${path}`, options);

let _state = null;
let _stateSeq = 0;
let _stateBackground = null;
let _lastStateDigest = '';
let _autoRefreshArmed = false;
let _pageInteracted = false;

function cacheKey(prefix) {
  const uid = _session && _session.uid;
  return uid ? `${prefix}${uid}` : '';
}
function publicKnowledgeDocs(chunks) {
  return (Array.isArray(chunks) ? chunks : []).map(c => ({
    id: c.id,
    title: c.title || '',
    source: c.source || '',
    chunkNo: c.chunkNo || 0,
    textPreview: String(c.textPreview != null ? c.textPreview : (c.text || '')).slice(0, 200),
  }));
}
function cacheState(state) {
  const key = cacheKey(STATE_CACHE_PREFIX);
  if (!key || !state) return;
  // Keep the cached state small: knowledge text is cached separately as public previews.
  let copy = state;
  try {
    localStorage.setItem(key, JSON.stringify({ at: Date.now(), state }));
    return;
  } catch (e) {}
  try {
    copy = Object.assign({}, state, { knowledge: [] });
    localStorage.setItem(key, JSON.stringify({ at: Date.now(), state: copy }));
  } catch (e) {}
  try {
    const knowledgeKey = cacheKey(KNOWLEDGE_CACHE_PREFIX);
    if (knowledgeKey) {
      const docs = publicKnowledgeDocs(state.knowledge || []);
      localStorage.setItem(knowledgeKey, JSON.stringify({ at: Date.now(), docs, count: Number(state.knowledgeCount != null ? state.knowledgeCount : docs.length) }));
    }
  } catch (e) {}
}
function readCachedState() {
  const key = cacheKey(STATE_CACHE_PREFIX);
  if (!key) return null;
  try {
    const raw = JSON.parse(localStorage.getItem(key) || 'null');
    return raw && raw.state && typeof raw.state === 'object' ? raw.state : null;
  } catch (e) {
    return null;
  }
}
function readCachedKnowledge() {
  const key = cacheKey(KNOWLEDGE_CACHE_PREFIX);
  if (!key) return null;
  try {
    const raw = JSON.parse(localStorage.getItem(key) || 'null');
    if (!raw || !Array.isArray(raw.docs)) return null;
    return { docs: raw.docs, count: Number(raw.count != null ? raw.count : raw.docs.length) };
  } catch (e) {
    return null;
  }
}
function writeCachedKnowledge(docs, count) {
  const key = cacheKey(KNOWLEDGE_CACHE_PREFIX);
  if (!key) return;
  try { localStorage.setItem(key, JSON.stringify({ at: Date.now(), docs: docs || [], count: Number(count != null ? count : (docs || []).length) })); } catch (e) {}
}
function readCachedSendLog() {
  const key = cacheKey(SENDLOG_CACHE_PREFIX);
  if (!key) return null;
  try {
    const raw = JSON.parse(localStorage.getItem(key) || 'null');
    return raw && Array.isArray(raw.events) ? raw.events : null;
  } catch (e) {
    return null;
  }
}
function writeCachedSendLog(events) {
  const key = cacheKey(SENDLOG_CACHE_PREFIX);
  if (!key) return;
  try { localStorage.setItem(key, JSON.stringify({ at: Date.now(), events: events || [] })); } catch (e) {}
}

function scheduleIdleRefreshIfNeeded() {
  if (!_autoRefreshArmed) return;
  _autoRefreshArmed = false;
  if (_pageInteracted) return;
  if (document.querySelector('dialog[open]')) return;
  const active = document.activeElement;
  if (active && /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName)) return;
  try {
    const last = Number(sessionStorage.getItem('wa-auto-refresh-at') || 0);
    if (Date.now() - last < 15000) return;
    sessionStorage.setItem('wa-auto-refresh-at', String(Date.now()));
  } catch (e) {}
  location.reload();
}
function applyFreshState(fresh, seq) {
  if (seq !== _stateSeq) return;
  const nextDigest = JSON.stringify(fresh);
  const changed = !!_lastStateDigest && _lastStateDigest !== nextDigest;
  _state = fresh;
  _lastStateDigest = nextDigest;
  cacheState(fresh);
  if (fresh && Array.isArray(fresh.knowledge)) {
    const docs = publicKnowledgeDocs(fresh.knowledge);
    writeCachedKnowledge(docs, Number(fresh.knowledgeCount != null ? fresh.knowledgeCount : docs.length));
  }
  renderShell(fresh);
  if (changed) scheduleIdleRefreshIfNeeded();
  else _autoRefreshArmed = false;
}
async function fetchState(background) {
  const seq = ++_stateSeq;
  try {
    const fresh = await tenant('/state');
    applyFreshState(fresh, seq);
    return fresh;
  } catch (err) {
    if (background && err && err.status !== 401) return null;
    throw err;
  }
}
async function loadState(force = false) {
  if (_state && !force) return _state;
  if (!force) {
    const cached = readCachedState();
    if (cached) {
      _state = cached;
      _lastStateDigest = JSON.stringify(cached);
      _autoRefreshArmed = true;
      renderShell(_state);
      if (!_stateBackground) {
        _stateBackground = fetchState(true).finally(() => { _stateBackground = null; });
      }
      return _state;
    }
  } else {
    _autoRefreshArmed = false;
  }
  return fetchState(false);
}
function patchState(mutator) {
  if (!_state) return;
  mutator(_state);
  cacheState(_state);
  renderShell(_state);
}

function renderShell(state) {
  if (!state) return;
  const account = state.account || {};
  setText('[data-workspace]', state.workspace || 'Workspace');
  setText('[data-workspace-label]', (state.workspace || 'Workspace').toUpperCase());
  setText('[data-plan]', `${(state.plan || 'free').slice(0, 1).toUpperCase()}${(state.plan || 'free').slice(1)} plan`);
  setText('[data-account-name]', account.name || 'Your profile');
  $$('[data-avatar]').forEach(node => { node.textContent = initials(account.name || state.workspace); });
  const waConnected = !!(state.whatsapp && state.whatsapp.connected);
  const hasModel = !!(state.model && state.model.hasKey);
  const ready = waConnected && hasModel;
  const status = $('[data-assistant-status]');
  if (status) {
    status.textContent = ready ? 'Assistant ready' : (waConnected ? 'Add model key' : 'Connect WhatsApp');
    status.classList.toggle('green', ready);
    status.title = ready ? 'WhatsApp and model are configured' : 'Finish workspace setup';
  }
}

/* ----------------------------- common UI wiring --------------------------- */
const dialogTriggers = new WeakMap();

function applyFilter(groupId, query) {
  const group = typeof groupId === 'string' ? document.getElementById(groupId) : groupId;
  if (!group) return;
  const q = String(query == null ? '' : query).trim().toLowerCase();
  let matches = 0;
  $$('[data-item]', group).forEach(row => {
    const hit = !q || row.textContent.toLowerCase().includes(q);
    row.hidden = !hit;
    if (hit) matches += 1;
  });
  const empty = $('[data-no-results]', group);
  if (empty) empty.hidden = matches > 0 || (!$('[data-item]', group) && !q);
}

function wireCommon() {
  // Avoid auto refreshing a view while the user is interacting with it.
  document.addEventListener('pointerdown', event => {
    if (event.target && event.target.closest && event.target.closest('main input,main textarea,main select,main button,main a,main summary,dialog button,dialog a')) {
      _pageInteracted = true;
    }
  }, true);
  document.addEventListener('input', () => { _pageInteracted = true; }, true);
  document.addEventListener('keydown', event => {
    if (event.target && event.target.closest && event.target.closest('input,textarea,select,[contenteditable="true"]')) {
      _pageInteracted = true;
    }
  }, true);

  // Sidebar toggle.
  $$('[data-sidebar]').forEach(button => {
    button.addEventListener('click', () => {
      const compact = document.body.classList.toggle('sidebar-compact');
      button.setAttribute('aria-expanded', String(!compact));
    });
  });

  // Dialog openers.
  document.addEventListener('click', event => {
    const opener = event.target.closest('[data-open]');
    if (!opener) return;
    const dialog = document.getElementById(opener.dataset.open);
    if (!dialog || dialog.open) return;
    dialogTriggers.set(dialog, opener);
    dialog.showModal();
    opener.setAttribute('aria-expanded', 'true');
  });

  // Copy buttons.
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-copy]');
    if (!button) return;
    const field = document.getElementById(button.dataset.copy);
    if (!field) return;
    const text = 'value' in field && field.tagName !== 'CODE' ? (field.value || field.textContent) : field.textContent;
    const done = () => {
      if (!button.dataset.copyLabel) button.dataset.copyLabel = button.textContent;
      button.textContent = 'Copied';
      setTimeout(() => { button.textContent = button.dataset.copyLabel; }, 1600);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, () => {
        selectNode(field);
        toast('Select the text and copy it manually');
      });
    } else {
      selectNode(field);
      toast('Select the text and copy it manually');
    }
  });

  function selectNode(node) {
    try {
      if (node.tagName === 'CODE') {
        const range = document.createRange();
        range.selectNodeContents(node);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      } else if (typeof node.select === 'function') {
        node.select();
      }
    } catch (e) {}
  }

  // Dialog close-on-backdrop and focus restore.
  $$('dialog').forEach(dialog => {
    dialog.addEventListener('click', event => {
      const rect = dialog.getBoundingClientRect();
      if (event.target === dialog && (event.clientY < rect.top || event.clientY > rect.bottom || event.clientX < rect.left || event.clientX > rect.right)) {
        dialog.close();
      }
    });
    dialog.addEventListener('close', () => {
      const trigger = dialogTriggers.get(dialog);
      if (trigger) trigger.setAttribute('aria-expanded', 'false');
    });
  });

  // Accessible tabs.
  $$('[role=tablist]').forEach(list => {
    const tabs = Array.from(list.querySelectorAll('[role=tab]'));
    function select(tab, focus) {
      tabs.forEach(item => {
        const active = item === tab;
        item.setAttribute('aria-selected', String(active));
        item.tabIndex = active ? 0 : -1;
        const panel = document.getElementById(item.getAttribute('aria-controls'));
        if (panel) panel.hidden = !active;
      });
      if (focus) tab.focus();
    }
    list.addEventListener('click', event => {
      const tab = event.target.closest('[role=tab]');
      if (tab && tabs.includes(tab)) select(tab);
    });
    list.addEventListener('keydown', event => {
      const keys = { ArrowRight: 1, ArrowLeft: -1, Home: 'first', End: 'last' };
      const move = keys[event.key];
      if (move === undefined) return;
      event.preventDefault();
      const index = tabs.indexOf(event.target);
      const next = move === 'first' ? 0 : move === 'last' ? tabs.length - 1 : (index + move + tabs.length) % tabs.length;
      select(tabs[next], true);
    });
  });

  // Client-side filters.
  $$('[data-filter]').forEach(input => {
    const groupId = input.dataset.filter;
    input.addEventListener('input', () => applyFilter(groupId, input.value));
  });

  // Logout buttons.
  $$('[data-logout]').forEach(button => {
    button.addEventListener('click', event => {
      event.preventDefault();
      clearSession();
      location.replace('/login');
    });
  });
}

/* ================================ console pages =========================== */
const PAGES = {};

/* --------------------------------- overview ------------------------------- */
PAGES.overview = async function () {
  const state = await loadState();
  const wa = state.whatsapp || {};
  const privateChat = state.privateChat || {};
  const numbers = privateChat.numbers || [];
  const groups = state.groups || [];
  const tools = state.tools || [];
  const profile = state.profile || {};
  const knowledgeCount = Number(state.knowledgeCount != null ? state.knowledgeCount : (state.knowledge || []).length);
  const history = state.chatHistory || [];

  const wsBadge = $('#workspaceBadge');
  if (wsBadge) wsBadge.textContent = `${(state.plan || 'free').slice(0, 1).toUpperCase()}${(state.plan || 'free').slice(1)} workspace`;

  const waBadge = $('#metricWaBadge');
  if (waBadge) {
    waBadge.textContent = wa.connected ? 'Connected' : 'Inactive';
    waBadge.classList.toggle('green', !!wa.connected);
  }
  setText('#metricWaTitle', wa.connected ? 'Connected' : 'Not connected');
  setText('#metricWaSub', wa.wagateUrl ? `Gateway: ${wa.wagateUrl.replace(/^https?:\/\//, '')}` : 'Link your business number');

  const enabledGroups = groups.filter(g => g.enabled).length;
  setText('#metricGroups', `${enabledGroups} of ${groups.length}`);
  setText('#metricGroupsSub', groups.length ? 'Groups managed by DAM' : 'No groups added yet');

  const privateBadge = $('#metricPrivateBadge');
  if (privateBadge) {
    privateBadge.textContent = privateChat.enabled ? 'On' : 'Off';
    privateBadge.classList.toggle('green', !!privateChat.enabled);
  }
  setText('#metricPrivateTitle', privateChat.enabled ? 'Enabled' : 'Disabled');
  setText('#metricPrivateSub', privateChat.enabled
    ? (numbers.length ? `${numbers.length} allowed number${numbers.length === 1 ? '' : 's'}` : 'Open access')
    : 'Direct replies are turned off');

  const steps = [
    { key: 'business', done: !!(profile.companyName || profile.description), href: '/console/business' },
    { key: 'whatsapp', done: !!wa.connected, href: '/console/whatsapp' },
    { key: 'knowledge', done: knowledgeCount > 0, href: '/console/knowledge' },
    { key: 'test', done: history.some(item => item && item.role === 'assistant'), href: '/console/test' },
  ];
  const complete = steps.filter(s => s.done).length;
  const progress = $('#setupProgress');
  if (progress) { progress.value = complete; progress.max = steps.length; progress.textContent = `${complete} of ${steps.length}`; }
  setText('#setupProgressText', `${complete} of ${steps.length} complete`);
  setText('#checklistBadge', `${complete} / ${steps.length} complete`);
  steps.forEach(step => {
    const marker = $(`.step-number[data-step="${step.key}"]`);
    if (!marker) return;
    marker.classList.toggle('done', step.done);
    marker.innerHTML = step.done
      ? '<svg class="icon" aria-hidden="true"><use href="#icon-check"></use></svg>'
      : (marker.dataset.number || '');
    marker.setAttribute('aria-label', step.done ? 'Complete' : 'Incomplete');
  });
  const nextStep = steps.find(s => !s.done) || steps[0];
  const nextLink = $('#setupNext');
  if (nextLink) {
    nextLink.href = nextStep ? nextStep.href : '/console/test';
    nextLink.innerHTML = complete === steps.length
      ? 'All set — test assistant <svg class="icon" aria-hidden="true"><use href="#icon-arrow"></use></svg>'
      : 'Continue setup <svg class="icon" aria-hidden="true"><use href="#icon-arrow"></use></svg>';
  }

  const timeline = $('#recentActivity');
  if (timeline) {
    const activity = (state.activity || []).slice(0, 5);
    if (!activity.length) {
      timeline.innerHTML = '<li><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg></span><div class="grow"><strong>No activity yet</strong><p class="muted">Test your assistant to see activity here.</p></div></li>';
    } else {
      timeline.innerHTML = activity.map(item => {
        const toolNames = (item.tools || []).filter(Boolean);
        const detail = toolNames.length ? `Tools: ${esc(toolNames.join(', '))}` : 'Assistant reply';
        return `<li><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg></span><div class="grow"><strong>${esc(item.who || 'Someone')} · ${esc(item.group || 'Chat')}</strong><p class="muted">${esc(item.question || '')}</p><p class="muted">${detail} · ${esc(fmtTime(item.at))}</p></div><time>${esc(fmtTime(item.at))}</time></li>`;
      }).join('');
    }
  }
};

/* --------------------------------- whatsapp ------------------------------- */
PAGES.whatsapp = async function () {
  let state = await loadState();
  function apply() {
    const wa = state.whatsapp || {};
    const badge = $('#waStatusBadge');
    if (badge) {
      badge.textContent = wa.connected ? 'Connected' : 'Not connected';
      badge.classList.toggle('green', !!wa.connected);
    }
    const url = $('#waUrl');
    const device = $('#waDevice');
    const token = $('#waToken');
    const secret = $('#waSecret');
    if (url) url.value = wa.wagateUrl || '';
    if (device) device.value = wa.deviceId || '';
    if (token) {
      token.value = '';
      token.placeholder = wa.hasToken ? 'Token saved — enter a new one to replace it' : 'WaGate bearer token';
      token.required = !wa.hasToken;
    }
    if (secret) {
      secret.value = '';
      secret.placeholder = wa.hasWebhookSecret ? 'Signing secret saved — enter a new one to replace' : 'whsec_…';
    }
    const webhook = $('#webhook');
    if (webhook) webhook.value = wa.webhookUrl || '';
  }
  on('waForm', 'submit', async event => {
    event.preventDefault();
    const button = $('#waConnect');
    setBusy(button, true);
    showReply('waMsg', '', true);
    try {
      const result = await tenant('/whatsapp', {
        method: 'POST',
        body: {
          wagateUrl: $('#waUrl').value.trim(),
          deviceId: $('#waDevice').value.trim(),
          wagateToken: $('#waToken').value.trim(),
          webhookSecret: $('#waSecret').value.trim(),
        },
      });
      toast('WhatsApp connected');
      showReply('waMsg', `Connected${result.deviceId ? ` · device ${result.deviceId}` : ''}`, true);
      _state = null;
      state = await loadState(true);
      apply();
    } catch (err) {
      showReply('waMsg', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });
  on('waReset', 'click', async event => {
    if (!confirm('Reset all workspace settings back to defaults? This clears WhatsApp credentials, tools and knowledge.')) return;
    const button = event.currentTarget;
    setBusy(button, true);
    try {
      await tenant('/tenant/reset', { method: 'POST', body: {} });
      _state = null;
      state = await loadState(true);
      apply();
      showReply('waMsg', 'Workspace reset. Re-enter your WhatsApp credentials.', true);
      toast('Workspace reset');
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });
  apply();
};

/* ---------------------------------- groups -------------------------------- */
PAGES.groups = async function () {
  let state = await loadState();
  const list = $('#group-list');

  function render() {
    if (!list) return;
    const groups = state.groups || [];
    if (!groups.length) {
      list.innerHTML = '<div class="empty"><span class="tile purple"><svg class="icon" aria-hidden="true"><use href="#icon-group"></use></svg></span><strong>No groups yet</strong><p class="muted">Refresh from WhatsApp or add a group JID manually.</p></div><p class="empty muted" data-no-results hidden>No matching results. Try a different search.</p>';
      return;
    }
    list.innerHTML = `<ul>${groups.map(group => `
      <li class="list-row" data-item data-group-id="${esc(group.id)}">
        <span class="tile purple"><svg class="icon" aria-hidden="true"><use href="#icon-group"></use></svg></span>
        <div class="grow"><strong>${esc(group.name || group.id)}</strong><p class="muted">${esc(group.id)} · ${(group.sources || []).length} source${(group.sources || []).length === 1 ? '' : 's'}</p></div>
        <label class="switch"><input type="checkbox" role="switch" aria-label="Enable ${esc(group.name || group.id)}" ${group.enabled ? 'checked' : ''}><span aria-hidden="true"></span></label>
      </li>`).join('')}</ul><p class="empty muted" data-no-results hidden>No matching results. Try a different search.</p>`;
    $$('input[type=checkbox]', list).forEach(input => {
      input.addEventListener('change', async () => {
        const row = input.closest('[data-group-id]');
        const id = row.dataset.groupId;
        input.disabled = true;
        try {
          const result = await tenant('/groups', { method: 'POST', body: { id, enabled: input.checked } });
          const item = (state.groups || []).find(g => g.id === id);
          if (item) item.enabled = result.group ? !!result.group.enabled : input.checked;
          cacheState(_state || state);
          toast(input.checked ? 'Group enabled' : 'Group disabled');
        } catch (err) {
          input.checked = !input.checked;
          toast(err.message, 'error');
        } finally {
          input.disabled = false;
        }
      });
    });
    applyFilter('group-list', $('#groupSearch') ? $('#groupSearch').value : '');
  }

  on('refreshGroups', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    try {
      const result = await tenant('/groups/refresh', { method: 'POST', body: {} });
      state.groups = result.groups || [];
      cacheState(_state || state);
      render();
      toast(`Loaded ${state.groups.length} group${state.groups.length === 1 ? '' : 's'}`);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });
  on('addGroupForm', 'submit', async event => {
    event.preventDefault();
    const input = $('#newGroupId');
    const id = input ? input.value.trim() : '';
    if (!id) return;
    try {
      await tenant('/groups', { method: 'POST', body: { id, enabled: false } });
      input.value = '';
      _state = null;
      state = await loadState(true);
      render();
      toast('Group added — enable it when ready');
    } catch (err) {
      toast(err.message, 'error');
    }
  });
  render();
};

/* --------------------------------- private -------------------------------- */
PAGES.private = async function () {
  let state = await loadState();
  const enabledInput = $('#privateEnabled');
  const openInput = $('#privateOpen');
  const limitInput = $('#privateLimitGroups');
  const numbersList = $('#numbersList');
  const warning = $('#openAccessWarning');
  const hint = $('#privateHint');

  function apply() {
    const cfg = state.privateChat || { enabled: false, numbers: [], limitGroups: false };
    const numbers = cfg.numbers || [];
    if (enabledInput) enabledInput.checked = !!cfg.enabled;
    if (limitInput) limitInput.checked = !!cfg.limitGroups;
    const open = numbers.length === 0;
    if (openInput) openInput.checked = open;
    if (warning) warning.hidden = !(open && cfg.enabled);
    if (hint) {
      hint.textContent = open
        ? 'Open access is active while the allowed-number list is empty.'
        : `${numbers.length} allowed number${numbers.length === 1 ? '' : 's'}. Only these numbers can chat privately.`;
    }
    if (!numbersList) return;
    if (!numbers.length) {
      numbersList.innerHTML = '<div class="empty"><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-user"></use></svg></span><strong>No allowed numbers</strong><p class="muted">Restricted private chat won’t reply until you add a number.</p></div>';
      return;
    }
    numbersList.innerHTML = numbers.map(item => `
      <div class="list-row">
        <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-user"></use></svg></span>
        <div class="grow"><strong>${esc(item.name || item.number)}</strong><p class="muted">${esc(item.number)}${(item.sources || []).length ? ` · ${(item.sources || []).length} source${(item.sources || []).length === 1 ? '' : 's'}` : ''}</p></div>
        <button class="mini-btn danger" type="button" data-remove-number="${esc(item.number)}">Remove</button>
      </div>`).join('');
    $$('[data-remove-number]', numbersList).forEach(button => {
      button.addEventListener('click', async () => {
        button.disabled = true;
        try {
          await tenant('/allowed', { method: 'POST', body: { action: 'remove', number: button.dataset.removeNumber } });
          _state = null;
          state = await loadState(true);
          apply();
          toast('Number removed');
        } catch (err) {
          button.disabled = false;
          toast(err.message, 'error');
        }
      });
    });
  }

  async function saveSettings(patch) {
    try {
      const result = await tenant('/allowed/settings', { method: 'POST', body: patch });
      if (result.privateChat && state) state.privateChat = result.privateChat;
      _state = null;
      state = await loadState(true);
      apply();
      return true;
    } catch (err) {
      toast(err.message, 'error');
      apply();
      return false;
    }
  }

  on(enabledInput, 'change', () => saveSettings({ enabled: enabledInput.checked, limitGroups: limitInput ? limitInput.checked : false }));
  on(limitInput, 'change', () => saveSettings({ enabled: enabledInput ? enabledInput.checked : false, limitGroups: limitInput.checked }));

  on(openInput, 'change', async () => {
    const numbers = (state.privateChat && state.privateChat.numbers) || [];
    if (openInput.checked) {
      if (!numbers.length) return;
      if (!confirm('Turn on open access? This removes every number from the allowed list and lets anyone message the assistant privately.')) {
        openInput.checked = false;
        return;
      }
      try {
        for (const item of numbers) {
          await tenant('/allowed', { method: 'POST', body: { action: 'remove', number: item.number } });
        }
        _state = null;
        state = await loadState(true);
        apply();
        toast('Open access enabled');
      } catch (err) {
        toast(err.message, 'error');
        _state = null;
        state = await loadState(true);
        apply();
      }
    } else {
      openInput.checked = true;
      toast('Add at least one allowed number to restrict private chat');
      const input = $('#numberInput');
      if (input) input.focus();
    }
  });

  on('addNumberForm', 'submit', async event => {
    event.preventDefault();
    const numberInput = $('#numberInput');
    const nameInput = $('#numberName');
    const number = numberInput ? numberInput.value.trim() : '';
    const name = nameInput ? nameInput.value.trim() : '';
    if (!number) return;
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    try {
      await tenant('/allowed', { method: 'POST', body: { action: 'add', number, name } });
      numberInput.value = '';
      if (nameInput) nameInput.value = '';
      _state = null;
      state = await loadState(true);
      apply();
      showReply('privateMsg', 'Number added.', true);
      toast('Number added');
    } catch (err) {
      showReply('privateMsg', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });

  apply();
};

/* ---------------------------------- model --------------------------------- */
PAGES.model = async function () {
  let state = await loadState();
  function apply() {
    const cfg = state.model || {};
    const badge = $('#modelStatusBadge');
    if (badge) {
      badge.textContent = cfg.hasKey ? 'Key saved' : 'API key needed';
      badge.classList.toggle('green', !!cfg.hasKey);
    }
    const name = $('#modelName'); if (name) name.value = cfg.model || '';
    const prompt = $('#modelPrompt'); if (prompt) prompt.value = cfg.prompt || '';
    const confirmSelect = $('#modelConfirm'); if (confirmSelect) confirmSelect.value = cfg.confirm === 'off' ? 'off' : 'ask';
    const perGroup = $('#modelPerGroup'); if (perGroup) perGroup.value = cfg.perGroup || 60;
    const perPerson = $('#modelPerPerson'); if (perPerson) perPerson.value = cfg.perPerson || 20;
    const key = $('#modelKey');
    if (key) {
      key.value = '';
      key.placeholder = cfg.hasKey ? 'Key saved — enter a new key to replace' : 'Enter model API key';
    }
  }
  on('modelForm', 'submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    showReply('modelMsg', '', true);
    const payload = {
      model: $('#modelName').value.trim(),
      prompt: $('#modelPrompt').value,
      confirm: $('#modelConfirm') ? $('#modelConfirm').value : 'ask',
      perPerson: Number($('#modelPerPerson') ? $('#modelPerPerson').value : 20) || 20,
      perGroup: Number($('#modelPerGroup') ? $('#modelPerGroup').value : 60) || 60,
    };
    const key = $('#modelKey').value.trim();
    if (key) payload.apiKey = key;
    try {
      const result = await tenant('/model', { method: 'POST', body: payload });
      if (result.model) state.model = result.model;
      _state = null;
      state = await loadState(true);
      apply();
      showReply('modelMsg', 'Model settings saved.', true);
      toast('Model settings saved');
    } catch (err) {
      showReply('modelMsg', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });
  apply();
};

/* --------------------------------- business ------------------------------- */
PAGES.business = async function () {
  let state = await loadState();
  function apply() {
    const profile = state.profile || {};
    const company = $('#bizCompany'); if (company) company.value = profile.companyName || state.workspace || '';
    const industry = $('#bizIndustry'); if (industry) industry.value = profile.industry || '';
    const website = $('#bizWebsite'); if (website) website.value = profile.website || '';
    const desc = $('#bizDescription'); if (desc) desc.value = profile.description || '';
  }
  on('businessForm', 'submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    showReply('businessMsg', '', true);
    const payload = {
      companyName: $('#bizCompany').value.trim(),
      industry: $('#bizIndustry').value.trim(),
      website: $('#bizWebsite').value.trim(),
      description: $('#bizDescription').value.trim(),
    };
    try {
      const result = await tenant('/profile', { method: 'POST', body: payload });
      state.profile = result.profile || state.profile;
      patchState(s => { if (payload.companyName) s.workspace = payload.companyName; });
      showReply('businessMsg', 'Business profile saved.', true);
      toast('Business profile saved');
    } catch (err) {
      showReply('businessMsg', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });
  apply();
};

/* -------------------------------- knowledge ------------------------------- */
PAGES.knowledge = async function () {
  let state = await loadState();
  const cachedKnowledge = readCachedKnowledge();
  let docs = cachedKnowledge ? cachedKnowledge.docs : publicKnowledgeDocs(state.knowledge || []);
  let count = cachedKnowledge ? cachedKnowledge.count : Number(state.knowledgeCount != null ? state.knowledgeCount : docs.length);
  let loaded = Boolean(cachedKnowledge) || Array.isArray(state.knowledge) && state.knowledge.length > 0;
  let pendingDeleteId = null;

  async function refresh() {
    const result = await tenant('/knowledge');
    docs = result.knowledge || [];
    count = Number(result.count != null ? result.count : docs.length);
    loaded = true;
    writeCachedKnowledge(docs, count);
    renderDocs();
  }
  function renderDocs() {
    const container = $('#docs');
    const countNode = $('#knowledgeCount');
    if (countNode) countNode.textContent = `${count} chunk${count === 1 ? '' : 's'}`;
    if (!container) return;
    if (!loaded && !docs.length) {
      container.innerHTML = '<p class="muted">Loading documents…</p>';
      return;
    }
    if (!docs.length) {
      container.innerHTML = '<div class="empty"><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-file"></use></svg></span><strong>No documents yet</strong><p class="muted">Upload files or add text to get started.</p></div><p class="empty muted" data-no-results hidden>No matching results. Try a different search.</p>';
      return;
    }
    container.innerHTML = `<ul>${docs.map(doc => `
      <li class="list-row" data-item>
        <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-file"></use></svg></span>
        <div class="grow">
          <strong>${esc(doc.title || 'Untitled')}</strong>
          <p class="muted">${esc(doc.source || 'pasted')}${doc.chunkNo ? ` · chunk ${esc(doc.chunkNo)}` : ''}</p>
          <p class="muted">${esc(doc.textPreview || '')}</p>
        </div>
        <button class="mini-btn danger" type="button" data-delete-kb="${esc(doc.id)}" data-doc-title="${esc(doc.title || 'this document')}">Delete</button>
      </li>`).join('')}</ul><p class="empty muted" data-no-results hidden>No matching results. Try a different search.</p>`;
    $$('[data-delete-kb]', container).forEach(button => {
      button.addEventListener('click', () => {
        pendingDeleteId = button.dataset.deleteKb;
        setText('#removeDocText', `Remove “${button.dataset.docTitle}” from the knowledge base?`);
        const dialog = $('#remove-doc');
        if (dialog) dialog.showModal();
      });
    });
    applyFilter('docs', $('#knowledgeSearch') ? $('#knowledgeSearch').value : '');
  }

  const removeDialog = $('#remove-doc');
  on(removeDialog, 'close', async () => {
    const wasConfirm = removeDialog.returnValue === 'confirm';
    removeDialog.returnValue = '';
    if (!wasConfirm || !pendingDeleteId) { pendingDeleteId = null; return; }
    const id = pendingDeleteId;
    pendingDeleteId = null;
    try {
      await tenant('/knowledge/delete', { method: 'POST', body: { id } });
      toast('Chunk deleted');
      await refresh();
      _state = null;
      state = await loadState(true);
    } catch (err) {
      toast(err.message, 'error');
    }
  });

  on('uploadForm', 'submit', async event => {
    event.preventDefault();
    const filesInput = $('#uploadFiles');
    const files = filesInput && filesInput.files;
    if (!files || !files.length) return;
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    showReply('uploadNote', 'Uploading and indexing…', true);
    try {
      let added = 0;
      for (const file of Array.from(files)) {
        const form = new FormData();
        form.append('file', file, file.name);
        const result = await tenant('/knowledge', { method: 'POST', body: form });
        added += Number(result.added || 0);
      }
      showReply('uploadNote', `Uploaded. Added ${added} chunk${added === 1 ? '' : 's'}.`, true);
      toast(`Added ${added} chunk${added === 1 ? '' : 's'}`);
      $('#uploadForm').reset();
      const dialog = $('#upload');
      if (dialog) dialog.close();
      await refresh();
      _state = null;
      state = await loadState(true);
    } catch (err) {
      showReply('uploadNote', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });

  on('manualDocForm', 'submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    showReply('manualNote', '', true);
    try {
      const result = await tenant('/knowledge', {
        method: 'POST',
        body: {
          title: $('#manualTitle').value.trim(),
          source: $('#manualSource').value.trim() || 'pasted',
          text: $('#manualText').value.trim(),
        },
      });
      showReply('manualNote', `Added ${result.added || 0} chunk${result.added === 1 ? '' : 's'}.`, true);
      toast(`Added ${result.added || 0} chunk${result.added === 1 ? '' : 's'}`);
      $('#manualDocForm').reset();
      const dialog = $('#guide');
      if (dialog) dialog.close();
      await refresh();
      _state = null;
      state = await loadState(true);
    } catch (err) {
      showReply('manualNote', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });

  renderDocs();
  refresh().catch(err => {
    if (!loaded) {
      const container = $('#docs');
      if (container) container.innerHTML = `<p class="muted">${esc(err.message)}</p>`;
    } else {
      toast(err.message, 'error');
    }
  });
};

/* ---------------------------------- test ---------------------------------- */
PAGES.test = async function () {
  const state = await loadState();
  let history = Array.isArray(state.chatHistory) ? state.chatHistory.filter(item => item && typeof item === 'object') : [];
  const messagesBox = $('#chatMessages');
  const typing = $('#testSkeleton');
  const form = $('#chatForm');
  const input = $('#chatInput');
  const sendButton = $('#chatSend');
  let sending = false;

  function chatTime(ts) {
    if (!ts) return '';
    const date = typeof ts === 'number' ? new Date(ts * (ts < 1e12 ? 1000 : 1)) : new Date(ts);
    if (Number.isNaN(date.getTime())) return '';
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }
  function textHtml(value) {
    return esc(value == null ? '' : value).replace(/\n/g, '<br>');
  }
  function detailsHtml(item) {
    const chunks = (item.retrieved && item.retrieved.chunks) || [];
    const steps = item.steps || [];
    const sourceRows = chunks.length
      ? chunks.map(c => `<div class="wa-detail-row"><svg class="icon" aria-hidden="true"><use href="#icon-book"></use></svg><div><strong>${esc(c.title || 'Source')}</strong><small>${c.score != null ? `Relevance ${Math.round(Number(c.score) * 100)}%` : 'Knowledge source'}</small></div></div>`).join('')
      : '<p class="muted">No knowledge sources were used for this answer.</p>';
    const toolRows = steps.length
      ? steps.map(step => `<div class="wa-detail-row"><svg class="icon" aria-hidden="true"><use href="#icon-plug"></use></svg><div><strong>${esc(step.tool || step.name || 'Tool')}</strong><small>${step.ok === false ? 'Failed' : 'Completed'}${step.ms ? ` · ${step.ms} ms` : ''}</small></div></div>`).join('')
      : '<p class="muted">No tools were called for this answer.</p>';
    return `<details class="wa-details"><summary><svg class="icon" aria-hidden="true"><use href="#icon-book"></use></svg> Sources &amp; tools</summary><div class="wa-details-body"><h4>Sources</h4>${sourceRows}<h4>Tools used</h4>${toolRows}</div></details>`;
  }
  function bubbleHtml(item) {
    const isUser = item.role === 'user';
    const text = textHtml(item.text || '');
    const time = chatTime(item.at);
    if (isUser) {
      return `<div class="wa-msg out" data-item><div class="wa-bubble"><p>${text}</p><time>${esc(time)}<svg class="icon" aria-hidden="true"><use href="#icon-check"></use></svg></time></div></div>`;
    }
    const errorClass = item.error ? ' error' : '';
    return `<div class="wa-msg in" data-item><span class="wa-msg-avatar"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg></span><div class="wa-bubble${errorClass}"><p>${text}</p><time>${esc(time)}</time>${item.error ? '' : detailsHtml(item)}</div></div>`;
  }
  function scrollToBottom() {
    if (messagesBox) messagesBox.scrollTop = messagesBox.scrollHeight;
  }
  function renderChat() {
    if (!messagesBox) return;
    messagesBox.hidden = false;
    if (!history.length) {
      messagesBox.innerHTML = '<div class="wa-empty"><span class="wa-empty-icon"><svg class="icon" aria-hidden="true"><use href="#icon-chat"></use></svg></span><strong>Start a sandbox conversation</strong><p class="muted">Ask a question to test your assistant with your model, knowledge and tools.</p></div>';
      return;
    }
    const rows = history.map(bubbleHtml).join('');
    messagesBox.innerHTML = `<div class="wa-day">Today</div>${rows}`;
    requestAnimationFrame(scrollToBottom);
  }
  function setSending(value) {
    sending = value;
    if (sendButton) sendButton.disabled = value;
    if (form) form.classList.toggle('is-sending', value);
    if (typing) typing.hidden = !value;
    if (input) input.disabled = value;
    if (value) {
      scrollToBottom();
    }
  }
  function resizeInput() {
    if (!input) return;
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight || 44, 132)}px`;
  }
  function persistHistory() {
    state.chatHistory = history.slice(-200);
    if (_state && _state !== state) _state.chatHistory = state.chatHistory;
    cacheState(_state || state);
  }

  renderChat();

  on('newChat', 'click', async event => {
    const button = event.currentTarget;
    const original = button.innerHTML;
    button.disabled = true;
    button.innerHTML = '<span class="spinner" aria-hidden="true"></span>';
    try {
      await tenant('/chat/clear', { method: 'POST', body: {} });
      history = [];
      state.chatHistory = [];
      persistHistory();
      renderChat();
      toast('Conversation cleared');
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      button.disabled = false;
      button.innerHTML = original;
    }
  });

  on(form, 'submit', async event => {
    event.preventDefault();
    if (sending) return;
    const text = input ? input.value.trim() : '';
    if (!text) return;
    const userEntry = { role: 'user', text, at: Date.now() / 1000 };
    history.push(userEntry);
    if (input) { input.value = ''; resizeInput(); }
    renderChat();
    setSending(true);
    try {
      const result = await tenant('/ask', { method: 'POST', body: { text } });
      const assistantEntry = {
        role: 'assistant',
        text: result.answer || 'No answer returned.',
        steps: result.steps || [],
        retrieved: result.retrieved || {},
        at: Date.now() / 1000,
      };
      history.push(assistantEntry);
      const now = Date.now() / 1000;
      state.activity = [{
        who: (state.account && state.account.name) || 'Owner',
        group: 'Chat',
        question: text.slice(0, 500),
        tools: (result.steps || []).map(step => step.tool || step.name).filter(Boolean),
        at: now,
      }, ...(state.activity || [])].slice(0, 100);
      state.stats = Object.assign({}, state.stats || {}, {
        questions: Number((state.stats && state.stats.questions) || 0) + 1,
        toolCalls: Number((state.stats && state.stats.toolCalls) || 0) + (result.steps || []).length,
      });
      persistHistory();
      renderChat();
    } catch (err) {
      history.push({ role: 'assistant', text: err.message || 'Request failed', error: true, at: Date.now() / 1000 });
      renderChat();
      toast(err.message, 'error');
    } finally {
      setSending(false);
      renderChat();
      if (input) input.focus();
    }
  });

  if (input) {
    input.addEventListener('input', resizeInput);
    input.addEventListener('keydown', event => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        if (form && typeof form.requestSubmit === 'function') form.requestSubmit();
        else if (form) form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      }
    });
    resizeInput();
  }
};

/* ---------------------------------- tools --------------------------------- */
PAGES.tools = async function () {
  let state = await loadState();
  const rows = $('#toolRows');

  function protocolLabel(tool) {
    const transport = String(tool.transport || (tool.type === 'rest' ? 'rest' : 'http')).toLowerCase();
    if (tool.type === 'rest' || transport === 'rest') return 'REST';
    return `MCP · ${transport.toUpperCase()}`;
  }

  function render() {
    if (!rows) return;
    const tools = state.tools || [];
    if (!tools.length) {
      rows.innerHTML = '<li class="empty muted" data-item-empty>No tool connections yet. Add an MCP server or REST API to get started.</li>';
    } else {
      rows.innerHTML = tools.map(tool => `
        <li class="tool-row" data-item data-tool-id="${esc(tool.id)}">
          <strong>${esc(tool.name || tool.id)}${tool.url ? `<span class="muted"> ${esc(tool.url)}</span>` : ''}</strong>
          <span>${esc(protocolLabel(tool))}</span>
          <span class="badge ${tool.readOnly ? 'blue' : 'orange'}">${tool.readOnly ? 'Read' : 'Write'}</span>
          <label class="switch"><input type="checkbox" role="switch" aria-label="Enable ${esc(tool.name || tool.id)}" data-tool-toggle ${tool.enabled ? 'checked' : ''}><span aria-hidden="true"></span></label>
          <div class="tool-actions-row">
            <span class="muted grow">${esc(tool.status || 'untested')}${tool.toolCount ? ` · ${tool.toolCount} tool${tool.toolCount === 1 ? '' : 's'}` : ''}${tool.notes ? ` · ${esc(tool.notes)}` : ''}</span>
            <button class="mini-btn" type="button" data-tool-test>Test</button>
            <button class="mini-btn" type="button" data-tool-notes>Notes</button>
            <button class="mini-btn danger" type="button" data-tool-delete>Delete</button>
          </div>
        </li>`).join('');
    }
    $$('[data-tool-id]', rows).forEach(row => {
      const id = row.dataset.toolId;
      const tool = (state.tools || []).find(t => t.id === id);
      if (!tool) return;
      const toggle = $('[data-tool-toggle]', row);
      if (toggle) {
        toggle.addEventListener('change', async () => {
          toggle.disabled = true;
          try {
            await tenant('/tools/toggle', { method: 'POST', body: { id, enabled: toggle.checked } });
            tool.enabled = toggle.checked;
            cacheState(_state || state);
            toast(toggle.checked ? 'Tool enabled' : 'Tool disabled');
          } catch (err) {
            toggle.checked = !toggle.checked;
            toast(err.message, 'error');
          } finally { toggle.disabled = false; }
        });
      }
      const testBtn = $('[data-tool-test]', row);
      if (testBtn) {
        testBtn.addEventListener('click', async () => {
          setBusy(testBtn, true);
          try {
            const result = await tenant('/tools/test', { method: 'POST', body: { id } });
            tool.status = 'ok';
            tool.toolCount = result.toolCount || 0;
            cacheState(_state || state);
            toast(`Connected · ${result.toolCount || 0} tool${result.toolCount === 1 ? '' : 's'}`);
            render();
          } catch (err) {
            tool.status = 'error';
            cacheState(_state || state);
            toast(err.message, 'error');
            render();
          }
        });
      }
      const notesBtn = $('[data-tool-notes]', row);
      if (notesBtn) {
        notesBtn.addEventListener('click', async () => {
          const value = prompt('Notes for this tool connection', tool.notes || '');
          if (value === null) return;
          try {
            await tenant('/tools/notes', { method: 'POST', body: { id, notes: value } });
            tool.notes = value;
            cacheState(_state || state);
            render();
            toast('Notes saved');
          } catch (err) { toast(err.message, 'error'); }
        });
      }
      const delBtn = $('[data-tool-delete]', row);
      if (delBtn) {
        delBtn.addEventListener('click', async () => {
          if (!confirm(`Delete "${tool.name}"?`)) return;
          delBtn.disabled = true;
          try {
            await tenant('/tools/delete', { method: 'POST', body: { id } });
            state.tools = (state.tools || []).filter(t => t.id !== id);
            cacheState(_state || state);
            render();
            toast('Tool deleted');
          } catch (err) {
            delBtn.disabled = false;
            toast(err.message, 'error');
          }
        });
      }
    });
    applyFilter('tool-list', $('#toolSearch') ? $('#toolSearch').value : '');
  }

  const transport = $('#toolTransport');
  function syncToolFields() {
    if (!transport) return;
    const value = transport.value;
    const urlBox = $('#toolUrlBox'); if (urlBox) urlBox.hidden = value === 'stdio';
    const cmdBox = $('#toolCmdBox'); if (cmdBox) cmdBox.hidden = value !== 'stdio';
    const endpointsBox = $('#toolEndpointsBox'); if (endpointsBox) endpointsBox.hidden = value !== 'rest';
    const urlInput = $('#toolUrl');
    if (urlInput) urlInput.placeholder = value === 'rest' ? 'https://api.example.com' : 'https://mcp.example.com/mcp';
    const auth = $('#toolAuth');
    const tokenBox = $('#toolToken');
    if (tokenBox) {
      const authVal = auth ? auth.value : 'none';
      tokenBox.closest('label').hidden = authVal === 'none';
    }
  }
  if (transport) transport.addEventListener('change', syncToolFields);
  const authSelect = $('#toolAuth');
  if (authSelect) authSelect.addEventListener('change', syncToolFields);
  syncToolFields();

  on('addToolForm', 'submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    showReply('tool-note', '', true);
    const selected = transport ? transport.value : 'http';
    const payload = {
      name: $('#toolName').value.trim(),
      transport: selected,
      type: selected === 'rest' ? 'rest' : 'mcp',
      url: $('#toolUrl') ? $('#toolUrl').value.trim() : '',
      command: $('#toolCmd') ? $('#toolCmd').value.trim() : '',
      auth: $('#toolAuth') ? $('#toolAuth').value : 'none',
      authValue: $('#toolToken') ? $('#toolToken').value.trim() : '',
      readOnly: $('#toolPermission') ? $('#toolPermission').value === 'read' : true,
    };
    if (selected === 'rest') {
      const raw = $('#toolEndpoints') ? $('#toolEndpoints').value.trim() : '';
      try {
        payload.endpoints = raw ? JSON.parse(raw) : [];
      } catch (err) {
        setBusy(button, false);
        showReply('tool-note', 'Endpoints must be valid JSON.', false);
        return;
      }
    }
    try {
      const result = await tenant('/tools', { method: 'POST', body: payload });
      if (result.requiresAuth && result.authUrl) {
        toast('Continue OAuth sign-in in your browser');
        location.href = result.authUrl;
        return;
      }
      $('#addToolForm').reset();
      syncToolFields();
      const dialog = $('#add-tool');
      if (dialog) dialog.close();
      _state = null;
      state = await loadState(true);
      render();
      toast('Tool connection added');
    } catch (err) {
      showReply('tool-note', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });

  render();
};

/* ---------------------------------- gmail --------------------------------- */
PAGES.gmail = async function () {
  let state = await loadState();
  const params = new URLSearchParams(location.search);
  const status = params.get('status');
  if (status === 'connected') {
    toast(`Gmail connected${params.get('account') ? `: ${params.get('account')}` : ''}`);
  } else if (status === 'error') {
    const message = params.get('message') || 'Gmail connection failed';
    toast(message, 'error');
    showReply('gmailMsg', message, false);
  }
  if (status) {
    params.delete('status');
    params.delete('account');
    params.delete('message');
    const qs = params.toString();
    history.replaceState(null, '', location.pathname + (qs ? `?${qs}` : ''));
  }

  function apply() {
    const gmail = state.gmail || {};
    const accounts = gmail.accounts || [];
    const connected = accounts.length > 0;
    const badge = $('#gmailStatusBadge');
    if (badge) {
      badge.textContent = connected ? `Connected (${accounts.length})` : 'Not connected';
      badge.classList.toggle('green', connected);
    }
    const enabledInput = $('#gmailEnabled');
    if (enabledInput) enabledInput.checked = !!gmail.enabled;
    const accountsBox = $('#gmailAccounts');
    if (accountsBox) {
      if (!accounts.length) {
        accountsBox.innerHTML = '<p class="muted">No Gmail accounts connected yet.</p>';
      } else {
        accountsBox.innerHTML = accounts.map(account => `
          <div class="list-row">
            <span class="tile green"><svg class="icon" aria-hidden="true"><use href="#icon-mail"></use></svg></span>
            <div class="grow"><strong>${esc(account.email || account.accountKey)}</strong><p class="muted">${account.isDefault ? 'Default account' : 'Connected'}${account.connectedAt ? ` · added ${esc(fmtTime(account.connectedAt))}` : ''}</p></div>
            ${account.isDefault ? '<span class="badge green">Default</span>' : `<button class="mini-btn" type="button" data-gmail-default="${esc(account.accountKey)}">Make default</button>`}
            <button class="mini-btn danger" type="button" data-gmail-disconnect="${esc(account.accountKey)}">Disconnect</button>
          </div>`).join('');
        $$('[data-gmail-default]', accountsBox).forEach(button => {
          button.addEventListener('click', async () => {
            button.disabled = true;
            try {
              await tenant('/google/gmail/default', { method: 'POST', body: { account: button.dataset.gmailDefault } });
              _state = null;
              state = await loadState(true);
              apply();
              toast('Default account updated');
            } catch (err) { button.disabled = false; toast(err.message, 'error'); }
          });
        });
        $$('[data-gmail-disconnect]', accountsBox).forEach(button => {
          button.addEventListener('click', async () => {
            if (!confirm('Disconnect this Gmail account?')) return;
            button.disabled = true;
            try {
              await tenant('/google/gmail/disconnect', { method: 'POST', body: { account: button.dataset.gmailDisconnect } });
              _state = null;
              state = await loadState(true);
              apply();
              toast('Gmail account disconnected');
            } catch (err) { button.disabled = false; toast(err.message, 'error'); }
          });
        });
      }
    }
    const agentsBox = $('#gmailAgents');
    const agents = gmail.agents || [];
    if (agentsBox) {
      agentsBox.innerHTML = agents.length
        ? `<span class="muted">Agents:</span> ${agents.map(agent => `<span class="badge blue">${esc(agent)}</span>`).join('')}`
        : '<span class="muted">No agents enabled.</span>';
    }
  }

  on('gmailEnabled', 'change', async event => {
    const input = event.currentTarget;
    input.disabled = true;
    try {
      const result = await tenant('/google/gmail/settings', { method: 'POST', body: { enabled: input.checked } });
      if (result.gmail) state.gmail = result.gmail;
      else state.gmail.enabled = input.checked;
      apply();
      showReply('gmailMsg', input.checked ? 'Gmail tools enabled.' : '', true);
      toast(input.checked ? 'Gmail tools enabled' : 'Gmail tools disabled');
    } catch (err) {
      input.checked = !input.checked;
      showReply('gmailMsg', err.message, false);
      toast(err.message, 'error');
    } finally { input.disabled = false; }
  });

  on('gmailConnect', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    showReply('gmailMsg', '', true);
    try {
      const result = await tenant('/google/gmail/start', { method: 'POST', body: {} });
      if (result.authUrl) location.href = result.authUrl;
      else throw new Error('No Google authorization URL returned');
    } catch (err) {
      showReply('gmailMsg', err.message, false);
      toast(err.message, 'error');
      setBusy(button, false, 'Connect Gmail');
    }
  });

  on('gmailCredsForm', 'submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    showReply('gmailCredsMsg', '', true);
    try {
      await tenant('/google/oauth', {
        method: 'POST',
        body: {
          client_id: $('#gmailClientId').value.trim(),
          client_secret: $('#gmailClientSecret').value.trim(),
        },
      });
      $('#gmailClientSecret').value = '';
      _state = null;
      state = await loadState(true);
      apply();
      showReply('gmailCredsMsg', 'Google OAuth credentials saved.', true);
      toast('Credentials saved');
    } catch (err) {
      showReply('gmailCredsMsg', err.message, false);
      toast(err.message, 'error');
    } finally { setBusy(button, false); }
  });

  apply();
};

/* --------------------------------- consent -------------------------------- */
PAGES.consent = async function () {
  await loadState().catch(() => null);
  on('consentAllow', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    showReply('consentMsg', '', true);
    try {
      const result = await tenant('/google/gmail/start', { method: 'POST', body: {} });
      if (result.authUrl) location.href = result.authUrl;
      else throw new Error('No Google authorization URL returned');
    } catch (err) {
      showReply('consentMsg', err.message, false);
      toast(err.message, 'error');
      setBusy(button, false, 'Allow Gmail access');
    }
  });
};

/* ---------------------------------- access -------------------------------- */
PAGES.access = async function () {
  const state = await loadState();
  const account = state.account || {};
  setText('#ownerName', account.name || 'Workspace owner');
  setText('#ownerEmail', account.email || '');
  setText('#workspacePlan', `Workspace: ${state.workspace || '—'} · Plan: ${state.plan || 'free'}`);

  const groups = state.groups || [];
  const groupBox = $('#groupSources');
  if (groupBox) {
    groupBox.innerHTML = groups.length ? groups.map(group => `
      <div class="list-row">
        <div class="grow"><strong>${esc(group.name || group.id)}</strong><p class="muted">${esc(group.id)}</p></div>
        <input type="text" data-group-sources="${esc(group.id)}" value="${esc((group.sources || []).join(', '))}" placeholder="*, tool_name" style="max-width:220px">
        <button class="mini-btn" type="button" data-save-group="${esc(group.id)}">Save</button>
      </div>`).join('') : '<p class="muted">No groups yet. Add groups on the Groups page.</p>';
    $$('[data-save-group]', groupBox).forEach(button => {
      button.addEventListener('click', async () => {
        const id = button.dataset.saveGroup;
        const input = $(`[data-group-sources="${CSS.escape(id)}"]`, groupBox);
        button.disabled = true;
        try {
          const result = await tenant('/access', { method: 'POST', body: { groupId: id, sources: parseList(input.value) } });
          const item = (state.groups || []).find(g => g.id === id);
          if (item) item.sources = result.group ? result.group.sources : parseList(input.value);
          toast('Group sources saved');
        } catch (err) { toast(err.message, 'error'); }
        finally { button.disabled = false; }
      });
    });
  }

  const numbers = (state.privateChat && state.privateChat.numbers) || [];
  const numberBox = $('#numberSources');
  if (numberBox) {
    numberBox.innerHTML = numbers.length ? numbers.map(item => `
      <div class="list-row">
        <div class="grow"><strong>${esc(item.name || item.number)}</strong><p class="muted">${esc(item.number)}</p></div>
        <input type="text" data-number-sources="${esc(item.number)}" value="${esc((item.sources || []).join(', '))}" placeholder="*, tool_name" style="max-width:220px">
        <button class="mini-btn" type="button" data-save-number="${esc(item.number)}">Save</button>
      </div>`).join('') : '<p class="muted">No allowed numbers yet. Add them on the Private chat page.</p>';
    $$('[data-save-number]', numberBox).forEach(button => {
      button.addEventListener('click', async () => {
        const number = button.dataset.saveNumber;
        const input = $(`[data-number-sources="${CSS.escape(number)}"]`, numberBox);
        button.disabled = true;
        try {
          const result = await tenant('/access', { method: 'POST', body: { number, sources: parseList(input.value) } });
          const found = ((result.privateChat && result.privateChat.numbers) || []).find(n => n.number === number);
          const item = (state.privateChat.numbers || []).find(n => n.number === number);
          if (item && found) item.sources = found.sources;
          toast('Number sources saved');
        } catch (err) { toast(err.message, 'error'); }
        finally { button.disabled = false; }
      });
    });
  }

  renderClients($('#accessClients'), state, async () => {
    _state = null;
    const next = await loadState(true);
    renderClients($('#accessClients'), next, () => {});
    toast('Client access revoked');
  });
};

function renderClients(container, state, onRevoked) {
  if (!container) return;
  const clients = (state.mcpLink && state.mcpLink.clients) || [];
  if (!clients.length) {
    container.innerHTML = '<p class="muted">No external AI clients have authorized yet.</p>';
    return;
  }
  container.innerHTML = clients.map(client => `
    <div class="list-row">
      <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-link"></use></svg></span>
      <div class="grow"><strong>${esc(client.name || 'MCP app')}</strong><p class="muted">${client.lastUsed ? `Last used ${esc(fmtTime(client.lastUsed))}` : 'Authorized'} · ${esc(client.id || '')}</p></div>
      <button class="mini-btn danger" type="button" data-revoke-client="${esc(client.id || '')}">Revoke</button>
    </div>`).join('');
  $$('[data-revoke-client]', container).forEach(button => {
    button.addEventListener('click', async () => {
      if (!confirm('Revoke access for this client?')) return;
      button.disabled = true;
      try {
        await tenant('/link/revoke', { method: 'POST', body: { id: button.dataset.revokeClient } });
        if (onRevoked) onRevoked();
      } catch (err) { button.disabled = false; toast(err.message, 'error'); }
    });
  });
}

/* ---------------------------------- client -------------------------------- */
PAGES.client = async function () {
  let state = await loadState();
  const link = state.mcpLink || {};
  const urlInput = $('#mcpLinkUrl');
  if (urlInput) urlInput.value = link.url || '';
  setText('#mcpLinkStatus', link.url ? 'Link active' : 'No active link');
  const statusBadge = $('#mcpLinkStatus');
  if (statusBadge) statusBadge.classList.toggle('green', !!link.url);

  function updateSummary() {
    const clients = (state.mcpLink && state.mcpLink.clients) || [];
    setText('#mcpClientSummary', clients.length
      ? `${clients.length} active client${clients.length === 1 ? '' : 's'} authorized.`
      : 'No active clients yet. Share the link to authorize an AI client.');
  }
  updateSummary();

  function renderClientList() {
    renderClients($('#mcpClients'), state, async () => {
      _state = null;
      state = await loadState(true);
      updateSummary();
      renderClientList();
    });
  }
  renderClientList();

  const wa = link.wa || {};
  const waEnabled = $('#mcpWaEnabled');
  const waDirect = $('#mcpWaDirect');
  if (waEnabled) waEnabled.checked = !!wa.enabled;
  if (waDirect) waDirect.checked = !!wa.direct;

  function renderWaGroups() {
    const box = $('#mcpWaGroups');
    if (!box) return;
    const groups = state.groups || [];
    const selected = new Set((state.mcpLink && state.mcpLink.wa && state.mcpLink.wa.groups) || []);
    box.innerHTML = groups.length
      ? '<p class="muted" style="margin-top:8px">Groups available to this link</p>' + groups.map(group => `
        <label class="check-row"><input type="checkbox" data-wa-group="${esc(group.id)}" ${selected.has(group.id) ? 'checked' : ''}> ${esc(group.name || group.id)}</label>`).join('')
      : '<p class="muted" style="margin-top:8px">No groups configured yet.</p>';
    $$('[data-wa-group]', box).forEach(input => {
      input.addEventListener('change', saveWaLink);
    });
  }
  async function saveWaLink() {
    const groups = $$('#mcpWaGroups [data-wa-group]:checked').map(input => input.dataset.waGroup);
    try {
      const result = await tenant('/link/whatsapp', {
        method: 'POST',
        body: {
          enabled: waEnabled ? waEnabled.checked : false,
          direct: waDirect ? waDirect.checked : false,
          groups,
        },
      });
      if (result.wa && state.mcpLink) state.mcpLink.wa = result.wa;
      showReply('mcpWaMsg', '', true);
      toast('WhatsApp link settings saved');
    } catch (err) {
      showReply('mcpWaMsg', err.message, false);
      toast(err.message, 'error');
    }
  }
  on(waEnabled, 'change', saveWaLink);
  on(waDirect, 'change', saveWaLink);
  renderWaGroups();

  const sourcesBox = $('#mcpToolSources');
  if (sourcesBox) {
    const tools = state.tools || [];
    sourcesBox.innerHTML = tools.length ? tools.map(tool => `
      <div class="list-row">
        <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-plug"></use></svg></span>
        <div class="grow"><strong>${esc(tool.name || tool.id)}</strong><p class="muted">${tool.toolCount || 0} tool${tool.toolCount === 1 ? '' : 's'} · ${esc(tool.status || 'untested')}${tool.enabled ? '' : ' · disabled'}</p></div>
        <label class="switch"><input type="checkbox" role="switch" aria-label="Include ${esc(tool.name)} in link" data-tool-in-link="${esc(tool.id)}" ${tool.inLink ? 'checked' : ''}><span aria-hidden="true"></span></label>
      </div>`).join('') : '<p class="muted">No tools connected yet.</p>';
    $$('[data-tool-in-link]', sourcesBox).forEach(input => {
      input.addEventListener('change', async () => {
        input.disabled = true;
        try {
          await tenant('/link/tool', { method: 'POST', body: { id: input.dataset.toolInLink, inLink: input.checked } });
          const tool = (state.tools || []).find(t => t.id === input.dataset.toolInLink);
          if (tool) tool.inLink = input.checked;
          toast(input.checked ? 'Tool included in link' : 'Tool removed from link');
        } catch (err) {
          input.checked = !input.checked;
          toast(err.message, 'error');
        } finally { input.disabled = false; }
      });
    });
  }

  on('testMcpLink', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    showReply('mcpLinkResult', '', true);
    try {
      const result = await tenant('/link/test', { method: 'POST', body: {} });
      const names = result.tools || [];
      showReply('mcpLinkResult', `Link works · ${result.toolCount || names.length} tools exposed${names.length ? `: ${names.join(', ')}` : ''}`, true);
    } catch (err) {
      showReply('mcpLinkResult', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false, 'Test link');
    }
  });
};

/* --------------------------------- activity ------------------------------- */
PAGES.activity = async function () {
  let state = await loadState();
  const container = $('#activity-list');
  function render() {
    if (!container) return;
    const items = state.activity || [];
    if (!items.length) {
      container.innerHTML = '<div class="empty"><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-activity"></use></svg></span><strong>No activity yet</strong><p class="muted">Assistant questions and workspace events will appear here.</p></div><p class="empty muted" data-no-results hidden>No matching results. Try a different search.</p>';
      return;
    }
    container.innerHTML = `<ol class="timeline">${items.map(item => {
      const tools = (item.tools || []).filter(Boolean);
      return `<li data-item>
        <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-activity"></use></svg></span>
        <div class="grow">
          <strong>${esc(item.who || 'Someone')} · ${esc(item.group || 'Chat')}</strong>
          <p class="muted">${esc(item.question || '')}</p>
          <p class="muted">${tools.length ? `Tools: ${esc(tools.join(', '))}` : 'No tools used'} · ${esc(fmtTime(item.at))}</p>
        </div>
        <time>${esc(fmtTime(item.at))}</time>
      </li>`;
    }).join('')}</ol><p class="empty muted" data-no-results hidden>No matching results. Try a different search.</p>`;
    applyFilter('activity-list', $('#activitySearch') ? $('#activitySearch').value : '');
  }
  on('refreshActivity', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    try {
      _state = null;
      state = await loadState(true);
      render();
      toast('Activity refreshed');
    } catch (err) { toast(err.message, 'error'); }
    finally { setBusy(button, false, 'Refresh'); }
  });
  render();
};

/* ----------------------------------- send --------------------------------- */
PAGES.send = async function () {
  const container = $('#sendLog');
  function renderEvents(events) {
    if (!container) return;
    if (!events.length) {
      container.innerHTML = '<div class="empty"><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-send"></use></svg></span><strong>No outbound messages</strong><p class="muted">WhatsApp events will appear here once messages are received or sent.</p></div><p class="empty muted" data-no-results hidden>No matching results. Try a different search.</p>';
      return;
    }
    container.innerHTML = `<ul>${events.map(event => {
      const status = event.status || 'unknown';
      const okStatus = ['replied', 'delivered', 'sent', 'ok'].includes(status);
      const badStatus = ['error', 'send_failed', 'invalid_signature', 'invalid_json', 'invalid_payload'].includes(status);
      const badgeClass = okStatus ? 'green' : badStatus ? 'red' : 'blue';
      const message = event.text || event.replyPreview || event.reason || event.error || '';
      return `<li class="list-row" data-item>
        <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-send"></use></svg></span>
        <div class="grow">
          <strong>${esc(event.sender || event.group || 'System')} <span class="badge ${badgeClass}">${esc(status)}</span></strong>
          <p class="muted">${esc(message)}</p>
          <p class="muted">${esc(fmtTime(event.at || event.time))}${event.error ? ` · ${esc(event.error)}` : ''}${event.reason && event.reason !== message ? ` · ${esc(event.reason)}` : ''}</p>
        </div>
      </li>`;
    }).join('')}</ul><p class="empty muted" data-no-results hidden>No matching results. Try a different search.</p>`;
    applyFilter('sendLog', $('#sendSearch') ? $('#sendSearch').value : '');
  }
  async function refresh(showLoading) {
    if (!container) return;
    if (showLoading) container.innerHTML = '<p class="muted">Loading delivery log…</p>';
    try {
      const data = await api('/api/wagate?limit=100');
      const events = data.events || [];
      writeCachedSendLog(events);
      renderEvents(events);
    } catch (err) {
      if (showLoading || !readCachedSendLog()) container.innerHTML = `<p class="muted">${esc(err.message)}</p>`;
      else toast(err.message, 'error');
    }
  }
  on('refreshSend', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    await refresh(true);
    setBusy(button, false, 'Refresh');
    toast('Send log refreshed');
  });
  const cachedEvents = readCachedSendLog();
  if (cachedEvents) renderEvents(cachedEvents);
  else if (container) container.innerHTML = '<p class="muted">Loading delivery log…</p>';
  refresh(!cachedEvents);
};

/* ---------------------------------- profile ------------------------------- */
PAGES.profile = async function () {
  const state = await loadState();
  const account = state.account || {};
  const nameInput = $('#profileName'); if (nameInput) nameInput.value = account.name || '';
  const emailInput = $('#profileEmail'); if (emailInput) emailInput.value = account.email || '';
  const phoneInput = $('#profilePhone'); if (phoneInput) phoneInput.value = account.phone || '';
  setText('#profilePlan', state.plan || 'free');
  setText('#profileWorkspace', state.workspace || '');
  setText('#profileUid', account.uid || (_session && _session.uid) || '');
  setText('#profileMcpUrl', (state.mcpLink && state.mcpLink.url) || 'Not available');

  const wa = state.whatsapp || {};
  setText('#profileWaStatus', wa.connected ? 'Connected' : 'Not connected');
  setText('#profileWaUrl', wa.connected ? (wa.wagateUrl || 'WhatsApp connected') : 'Connect a business number');
  const model = state.model || {};
  setText('#profileModelStatus', model.hasKey ? 'Model configured' : 'API key needed');
  setText('#profileModelName', model.model || 'No model selected');

  on('profileForm', 'submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    showReply('profileMsg', '', true);
    const payload = {
      name: $('#profileName').value.trim(),
      email: $('#profileEmail').value.trim(),
      phone: $('#profilePhone') ? $('#profilePhone').value.trim() : '',
    };
    try {
      await tenant('/account', { method: 'POST', body: payload });
      patchState(s => {
        s.account = Object.assign({}, s.account || {}, payload);
      });
      if (_session) {
        const updated = Object.assign({}, _session, {
          name: payload.name,
          email: payload.email,
          phone: payload.phone,
        });
        saveSession(updated);
      }
      showReply('profileMsg', 'Profile saved.', true);
      toast('Profile saved');
    } catch (err) {
      showReply('profileMsg', err.message, false);
      toast(err.message, 'error');
    } finally { setBusy(button, false); }
  });
};

/* ============================== public pages ============================== */

/* ---------------------------------- login --------------------------------- */
function wireLogin() {
  if (_session && !new URLSearchParams(location.search).has('switch')) {
    location.replace('/console');
    return;
  }
  const form = $('#loginForm');
  if (!form) return;
  on(form, 'submit', async event => {
    event.preventDefault();
    const button = form.querySelector('[type=submit]');
    const errorBox = $('#loginError');
    if (errorBox) errorBox.textContent = '';
    setBusy(button, true);
    try {
      const data = await api('/api/auth/login', {
        method: 'POST',
        body: {
          action: 'login',
          email: $('#loginEmail').value.trim(),
          password: $('#loginPassword').value,
        },
      });
      if (!data.session || !data.session.uid || !data.session.token) {
        throw new Error('Login failed — server returned no session. Please try again.');
      }
      saveSession(data.session);
      const next = new URLSearchParams(location.search).get('next');
      location.replace(next && next.startsWith('/') && !next.startsWith('//') ? next : '/console');
    } catch (err) {
      if (errorBox) { errorBox.hidden = false; errorBox.textContent = err.message; }
      toast(err.message, 'error');
      setBusy(button, false, 'Log in');
    }
  });
}

/* --------------------------------- signup --------------------------------- */
function wireSignup() {
  const form = $('#signupForm');
  if (!form) return;
  on(form, 'submit', async event => {
    event.preventDefault();
    const errorBox = $('#signupError');
    if (errorBox) { errorBox.hidden = true; errorBox.textContent = ''; }
    const button = form.querySelector('[type=submit]');
    setBusy(button, true);
    try {
      const password = $('#signupPassword').value;
      if (password !== $('#signupConfirm').value) throw new Error('Passwords do not match');
      if (password.length < 6) throw new Error('Use at least 6 characters for your password');
      const params = new URLSearchParams(location.search);
      const planInput = form.querySelector('[name=plan]');
      if (planInput) planInput.value = params.get('plan') === 'paid' ? 'paid' : 'open';
      const data = await api('/api/auth/register', {
        method: 'POST',
        body: {
          action: 'register',
          company: $('#signupCompany').value.trim(),
          name: $('#signupName').value.trim(),
          phone: $('#signupPhone').value.trim(),
          email: $('#signupEmail').value.trim(),
          password,
          confirmPassword: $('#signupConfirm').value,
          plan: planInput ? planInput.value : 'open',
        },
      });
      if (!data.session || !data.session.uid || !data.session.token) {
        throw new Error('Registration failed — server returned no session.');
      }
      saveSession(data.session);
      location.replace('/console');
    } catch (err) {
      if (errorBox) { errorBox.hidden = false; errorBox.textContent = err.message; }
      toast(err.message, 'error');
      setBusy(button, false, 'Create workspace');
    }
  });
}

/* ----------------------------------- boot --------------------------------- */
function currentPage() {
  if (document.body.dataset.page) return document.body.dataset.page;
  if (document.body.classList.contains('console')) {
    const path = location.pathname.replace(/\/+$/, '');
    if (path === '/console' || path === '/app' || path === '/builder' || path === '/dashboard' || path === '/workflow-builder') return 'overview';
    const slug = path.split('/').pop().replace(/\.html$/, '');
    return slug || 'overview';
  }
  if (location.pathname.startsWith('/login')) return 'login';
  if (location.pathname.startsWith('/signup') || location.pathname.startsWith('/register')) return 'signup';
  return '';
}

async function init() {
  wireCommon();
  const page = currentPage();
  if (document.body.classList.contains('console')) {
    if (!_session) {
      const next = encodeURIComponent(location.pathname + location.search);
      location.replace(`/login?next=${next}`);
      return;
    }
    try {
      if (PAGES[page]) await PAGES[page]();
      else await loadState();
    } catch (err) {
      if (err.status === 401) {
        clearSession();
        location.replace('/login');
        return;
      }
      toast(err.message, 'error');
      console.error(err);
    }
  } else if (page === 'login') {
    wireLogin();
  } else if (page === 'signup') {
    wireSignup();
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init);
} else {
  init();
}

// Legacy compatibility hook used by older snippets.
window.WA_APP = {
  session: () => _session,
  clear: clearSession,
  save: saveSession,
  toast,
};
