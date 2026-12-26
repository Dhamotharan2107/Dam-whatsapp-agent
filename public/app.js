/* DAM WhatsApp Agent — front-end integration module.
 * Wires every public/protected page to the existing Django + Python APIs.
 */

const SESSION_KEY = 'wa-auth-v2';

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
  _session = value;
  try { localStorage.setItem(SESSION_KEY, JSON.stringify(value)); } catch (e) {}
}
function clearSession() {
  _session = null;
  try { localStorage.removeItem(SESSION_KEY); } catch (e) {}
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
  node.classList.toggle('ok', ok === true);
  node.classList.toggle('err', ok === false);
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
    button.dataset.label = button.textContent;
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
  return parseResponse(response);
}
const tenant = (path, options) => api(`/api/tenant${path}`, options);

let _state = null;
async function loadState(force = false) {
  if (_state && !force) return _state;
  _state = await tenant('/state');
  renderShell(_state);
  return _state;
}
function patchState(mutator) {
  if (!_state) return;
  mutator(_state);
  renderShell(_state);
}

function renderShell(state) {
  if (!state) return;
  const account = state.account || {};
  setText('[data-workspace]', state.workspace || 'Workspace');
  setText('[data-plan]', `${(state.plan || 'free').slice(0, 1).toUpperCase()}${(state.plan || 'free').slice(1)} plan`);
  setText('[data-account-name]', account.name || 'Your profile');
  $$('[data-avatar]').forEach(node => { node.textContent = initials(account.name || state.workspace); });
  const ready = !!(state.whatsapp && state.whatsapp.connected) && !!(state.model && state.model.hasKey);
  const status = $('[data-assistant-status]');
  if (status) {
    status.textContent = ready ? 'Assistant ready' : (state.whatsapp && state.whatsapp.connected ? 'Add model key' : 'Connect WhatsApp');
    status.title = ready ? 'WhatsApp and model are configured' : 'Finish workspace setup';
  }
}

/* ----------------------------- common UI wiring --------------------------- */
const dialogTriggers = new WeakMap();

function wireCommon() {
  // Active navigation state.
  const path = location.pathname.replace(/\/+$/, '') || '/console';
  $$('[data-nav]').forEach(link => {
    if (link.dataset.nav === path) {
      link.setAttribute('aria-current', 'page');
      link.classList.add('active');
    }
  });
  if (location.pathname.startsWith('/console/profile')) {
    $$('[data-nav="/console/profile"]').forEach(el => el.setAttribute('aria-current', 'page'));
  }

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
      const old = button.dataset.copyLabel || button.textContent;
      button.dataset.copyLabel = old;
      button.textContent = 'Copied';
      setTimeout(() => { button.textContent = old; }, 1600);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, () => {
        selectNode(field);
        toast('Select the text and copy it manually', 'error');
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

  // Logout buttons.
  $$('[data-logout]').forEach(button => {
    button.addEventListener('click', event => {
      event.preventDefault();
      clearSession();
      location.replace('/');
    });
  });
}

/* --------------------------- client-side filtering ------------------------ */
function filterContainer(container, query) {
  const q = String(query || '').trim().toLowerCase();
  let matches = 0;
  $$('[data-filter-item]', container).forEach(item => {
    const hit = !q || item.textContent.toLowerCase().includes(q);
    item.hidden = !hit;
    if (hit) matches += 1;
  });
  const empty = $('[data-filter-empty]', container);
  if (empty) empty.hidden = matches > 0;
}

/* ================================ console pages =========================== */
const PAGES = {};

/* --------------------------------- overview ------------------------------- */
PAGES.overview = async function () {
  const state = await loadState(true);
  const wa = state.whatsapp || {};
  const privateChat = state.privateChat || {};
  const numbers = privateChat.numbers || [];
  const groups = state.groups || [];
  const tools = state.tools || [];
  const profile = state.profile || {};
  const knowledgeCount = Number(state.knowledgeCount || (state.knowledge || []).length || 0);
  const history = state.chatHistory || [];

  $('#workspaceBadge').textContent = `${(state.plan || 'free').slice(0, 1).toUpperCase()}${(state.plan || 'free').slice(1)} workspace`;

  const waBadge = $('#metricWaBadge');
  waBadge.textContent = wa.connected ? 'Connected' : 'Offline';
  $('#metricWaTitle').textContent = wa.connected ? 'Connected' : 'Not connected';
  $('#metricWaSub').textContent = wa.wagateUrl ? `Gateway: ${wa.wagateUrl.replace(/^https?:\/\//, '')}` : 'Connect your WaGate device';

  const enabledGroups = groups.filter(g => g.enabled).length;
  $('#metricGroups').textContent = `${enabledGroups} of ${groups.length}`;

  const privateBadge = $('#metricPrivateBadge');
  privateBadge.textContent = privateChat.enabled ? 'On' : 'Off';
  $('#metricPrivateTitle').textContent = privateChat.enabled ? 'Enabled' : 'Disabled';
  $('#metricPrivateSub').textContent = privateChat.enabled
    ? (numbers.length ? `${numbers.length} allowed number${numbers.length === 1 ? '' : 's'}` : 'Open access')
    : 'Direct replies are turned off';

  $('#statQuestions').textContent = String((state.stats && state.stats.questions) || 0);
  $('#statTools').textContent = String((state.stats && state.stats.toolCalls) || 0);
  $('#statKnowledge').textContent = String(knowledgeCount);
  $('#statConnections').textContent = String(tools.filter(t => t.enabled).length);

  const steps = [
    { key: 'business', done: !!(profile.companyName || profile.description), href: '/console/business' },
    { key: 'whatsapp', done: !!wa.connected, href: '/console/whatsapp' },
    { key: 'knowledge', done: knowledgeCount > 0, href: '/console/knowledge' },
    { key: 'test', done: history.some(item => item && item.role === 'assistant'), href: '/console/test' },
  ];
  const complete = steps.filter(s => s.done).length;
  $('#setupProgress').value = complete;
  $('#setupProgress').max = steps.length;
  $('#setupProgress').textContent = `${complete} of ${steps.length}`;
  $('#setupProgressText').textContent = `${complete} of ${steps.length} complete`;
  $('#checklistBadge').textContent = `${complete} / ${steps.length} complete`;
  steps.forEach(step => {
    const marker = $(`.step-number[data-step="${step.key}"]`);
    if (!marker) return;
    marker.classList.toggle('done', step.done);
    marker.textContent = step.done ? '✓' : marker.dataset.number || ({ business: '1', whatsapp: '2', knowledge: '3', test: '4' }[step.key]);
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
  const activity = (state.activity || []).slice(0, 5);
  if (!activity.length) {
    timeline.innerHTML = '<li><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg></span><div class="grow"><strong>No activity yet</strong><p class="muted">Test your assistant to see activity here.</p></div></li>';
  } else {
    timeline.innerHTML = activity.map(item => {
      const toolNames = (item.tools || []).filter(Boolean);
      const detail = toolNames.length ? `Tools: ${esc(toolNames.join(', '))}` : 'Assistant reply';
      return `<li><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-sparkle"></use></svg></span><div class="grow"><strong>${esc(item.who || 'Someone')} · ${esc(item.group || 'Chat')}</strong><p class="muted">${esc(item.question || '')}</p><p class="muted">${detail} · ${esc(fmtTime(item.at))}</p></div></li>`;
    }).join('');
  }
};

/* --------------------------------- whatsapp ------------------------------- */
PAGES.whatsapp = async function () {
  const state = await loadState(true);
  const wa = state.whatsapp || {};
  const badge = $('#waStatusBadge');
  badge.textContent = wa.connected ? 'Connected' : 'Not connected';
  badge.classList.toggle('green', !!wa.connected);
  const form = $('#waForm');
  if (form) {
    $('#waUrl').value = wa.wagateUrl || '';
    $('#waDevice').value = wa.deviceId || '';
    $('#waToken').placeholder = wa.hasToken ? 'Token saved — enter a new one to replace it' : 'WaGate bearer token';
    $('#waSecret').placeholder = wa.hasWebhookSecret ? 'Signing secret saved — enter a new one to replace' : 'whsec_… (optional)';
  }
  $('#waWebhook').textContent = wa.webhookUrl || 'Not available';
  on('waForm', 'submit', async event => {
    event.preventDefault();
    const button = $('#waSave');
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
      $('#waToken').value = '';
      $('#waSecret').value = '';
      toast('WaGate connected');
      showReply('waMsg', `Connected${result.deviceId ? ` · device ${result.deviceId}` : ''}`, true);
      await loadState(true);
      PAGES.whatsapp();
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
      toast('Workspace reset');
      await loadState(true);
      PAGES.whatsapp();
      showReply('waMsg', 'Workspace reset. Re-enter your WaGate credentials.', true);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });
};

/* ---------------------------------- groups -------------------------------- */
PAGES.groups = async function () {
  let state = await loadState(true);
  const list = $('#group-list');
  function render() {
    const groups = state.groups || [];
    if (!groups.length) {
      list.innerHTML = '<p class="muted" data-filter-empty>No groups yet. Refresh from WaGate or add a group JID manually.</p>';
      return;
    }
    list.innerHTML = groups.map(group => `
      <div class="list-row" data-filter-item data-group-id="${esc(group.id)}">
        <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-group"></use></svg></span>
        <div class="grow"><strong>${esc(group.name || group.id)}</strong><p class="muted">${esc(group.id)} · ${(group.sources || []).length} source${(group.sources || []).length === 1 ? '' : 's'}</p></div>
        <label class="switch"><input type="checkbox" role="switch" aria-label="Enable ${esc(group.name || group.id)}" ${group.enabled ? 'checked' : ''}><span aria-hidden="true"></span></label>
      </div>`).join('');
    $$('input[type=checkbox]', list).forEach(input => {
      input.addEventListener('change', async () => {
        const row = input.closest('[data-group-id]');
        const id = row.dataset.groupId;
        input.disabled = true;
        try {
          await tenant('/groups', { method: 'POST', body: { id, enabled: input.checked } });
          const item = (state.groups || []).find(g => g.id === id);
          if (item) item.enabled = input.checked;
          toast(input.checked ? 'Group enabled' : 'Group disabled');
        } catch (err) {
          input.checked = !input.checked;
          toast(err.message, 'error');
        } finally {
          input.disabled = false;
        }
      });
    });
    filterContainer(list, $('#groupSearch') && $('#groupSearch').value);
  }
  on('groupSearch', 'input', event => filterContainer(list, event.target.value));
  on('refreshGroups', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    try {
      const result = await tenant('/groups/refresh', { method: 'POST', body: {} });
      state.groups = result.groups || [];
      render();
      toast(`Loaded ${(state.groups || []).length} group${(state.groups || []).length === 1 ? '' : 's'}`);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });
  on('addGroupForm', 'submit', async event => {
    event.preventDefault();
    const input = $('#newGroupId');
    const id = input.value.trim();
    if (!id) return;
    try {
      await tenant('/groups', { method: 'POST', body: { id, enabled: false } });
      input.value = '';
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
  let state = await loadState(true);
  const enabledInput = $('#privateEnabled');
  const openInput = $('#privateOpen');
  const limitInput = $('#privateLimitGroups');
  const numbersList = $('#numbersList');
  const warning = $('#openAccessWarning');
  const hint = $('#privateHint');

  function apply() {
    const cfg = state.privateChat || { enabled: false, numbers: [], limitGroups: false };
    const numbers = cfg.numbers || [];
    enabledInput.checked = !!cfg.enabled;
    limitInput.checked = !!cfg.limitGroups;
    const open = numbers.length === 0;
    openInput.checked = open;
    warning.hidden = !open || !cfg.enabled;
    hint.textContent = open
      ? 'Open access is active while the allowed-number list is empty.'
      : `${numbers.length} allowed number${numbers.length === 1 ? '' : 's'}. Only these numbers can chat privately.`;
    if (!numbers.length) {
      numbersList.innerHTML = '<p class="muted">No allowed numbers yet.</p>';
    } else {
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
  }

  async function saveSettings(patch) {
    try {
      const result = await tenant('/allowed/settings', { method: 'POST', body: patch });
      if (result.privateChat) {
        patchState(s => { s.privateChat = result.privateChat; });
      }
      state = await loadState(true);
      apply();
      return true;
    } catch (err) {
      toast(err.message, 'error');
      apply();
      return false;
    }
  }

  on(enabledInput, 'change', () => saveSettings({ enabled: enabledInput.checked, limitGroups: limitInput.checked }));
  on(limitInput, 'change', () => saveSettings({ enabled: enabledInput.checked, limitGroups: limitInput.checked }));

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
        state = await loadState(true);
        apply();
        toast('Open access enabled');
      } catch (err) {
        toast(err.message, 'error');
        state = await loadState(true);
        apply();
      }
    } else {
      // Restricted mode requires at least one allowed number.
      openInput.checked = true;
      toast('Add at least one allowed number to restrict private chat');
      $('#numberInput').focus();
    }
  });

  on('addNumberForm', 'submit', async event => {
    event.preventDefault();
    const number = $('#numberInput').value.trim();
    const name = $('#numberName').value.trim();
    if (!number) return;
    try {
      await tenant('/allowed', { method: 'POST', body: { action: 'add', number, name } });
      $('#numberInput').value = '';
      $('#numberName').value = '';
      state = await loadState(true);
      apply();
      toast('Number added');
    } catch (err) {
      toast(err.message, 'error');
    }
  });

  apply();
};

/* ---------------------------------- model --------------------------------- */
const PROMPT_PRESETS = {
  support: 'You are a helpful customer support assistant for the business. Answer using the company knowledge base, be concise, and ask a teammate to follow up when you are unsure.',
  leader: 'You are the team lead assistant. Help teammates find answers quickly, summarise key details, and keep replies practical and action-oriented.',
  personal: 'You are a friendly personal assistant. Help with questions, drafting messages and staying organised. Keep answers short and clear.',
};

PAGES.model = async function () {
  const state = await loadState(true);
  const cfg = state.model || {};
  const badge = $('#modelStatusBadge');
  badge.textContent = cfg.hasKey ? 'Key saved' : 'API key needed';
  $('#modelName').value = cfg.model || '';
  $('#modelPrompt').value = cfg.prompt || '';
  $('#modelConfirm').value = cfg.confirm || 'ask';
  $('#modelPerPerson').value = cfg.perPerson || 20;
  $('#modelPerGroup').value = cfg.perGroup || 60;
  $('#modelKey').value = '';
  $('#modelKey').placeholder = cfg.hasKey ? 'Key saved — enter a new key to replace' : 'nvapi-…';

  $$('[data-prompt-preset]').forEach(button => {
    button.addEventListener('click', () => {
      const preset = PROMPT_PRESETS[button.dataset.promptPreset];
      if (preset) $('#modelPrompt').value = preset;
    });
  });

  on('modelForm', 'submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    showReply('modelMsg', '', true);
    const payload = {
      model: $('#modelName').value.trim(),
      prompt: $('#modelPrompt').value,
      confirm: $('#modelConfirm').value,
      perPerson: Number($('#modelPerPerson').value) || 20,
      perGroup: Number($('#modelPerGroup').value) || 60,
    };
    const key = $('#modelKey').value.trim();
    if (key) payload.apiKey = key;
    try {
      const result = await tenant('/model', { method: 'POST', body: payload });
      $('#modelKey').value = '';
      if (result.model) {
        patchState(s => { s.model = result.model; });
      }
      toast('Model settings saved');
      showReply('modelMsg', 'Model settings saved.', true);
      await PAGES.model();
      showReply('modelMsg', 'Model settings saved.', true);
    } catch (err) {
      showReply('modelMsg', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });
};

/* --------------------------------- business ------------------------------- */
PAGES.business = async function () {
  let state = await loadState(true);
  function fill() {
    const profile = state.profile || {};
    $('#bizCompany').value = profile.companyName || state.workspace || '';
    $('#bizIndustry').value = profile.industry || '';
    $('#bizWebsite').value = profile.website || '';
    const tone = profile.tone || 'short';
    const select = $('#bizTone');
    if (!Array.from(select.options).some(option => option.value === tone)) {
      const option = new Option(tone, tone);
      select.add(option);
    }
    select.value = tone;
    $('#bizDescription').value = profile.description || '';
    $('#bizWhatDoes').value = profile.whatDoes || '';
    $('#bizTimezone').value = profile.timezone || '';
    $('#bizCurrency').value = profile.currency || '';
    $('#bizLocale').value = profile.locale || '';
    renderGlossary();
  }
  function renderGlossary() {
    const glossary = (state.profile && state.profile.glossary) || [];
    const list = $('#glossaryList');
    if (!glossary.length) {
      list.innerHTML = '<p class="muted">No glossary terms yet.</p>';
      return;
    }
    list.innerHTML = glossary.map((item, index) => `
      <div class="list-row">
        <div class="grow"><strong>${esc(item.term)}</strong><p class="muted">${esc(item.meaning)}</p></div>
        <button class="mini-btn danger" type="button" data-glossary-index="${index}">Remove</button>
      </div>`).join('');
    $$('[data-glossary-index]', list).forEach(button => {
      button.addEventListener('click', async () => {
        const idx = Number(button.dataset.glossaryIndex);
        const next = ((state.profile && state.profile.glossary) || []).filter((_, i) => i !== idx);
        button.disabled = true;
        try {
          const result = await tenant('/profile', { method: 'POST', body: { glossary: next } });
          state.profile = result.profile || state.profile;
          renderGlossary();
          toast('Term removed');
        } catch (err) {
          button.disabled = false;
          toast(err.message, 'error');
        }
      });
    });
  }
  on('businessForm', 'submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    const payload = {
      companyName: $('#bizCompany').value.trim(),
      industry: $('#bizIndustry').value.trim(),
      website: $('#bizWebsite').value.trim(),
      tone: $('#bizTone').value,
      description: $('#bizDescription').value.trim(),
      whatDoes: $('#bizWhatDoes').value.trim(),
      timezone: $('#bizTimezone').value.trim(),
      currency: $('#bizCurrency').value.trim(),
      locale: $('#bizLocale').value.trim(),
    };
    try {
      const result = await tenant('/profile', { method: 'POST', body: payload });
      state.profile = result.profile || state.profile;
      patchState(s => { if (payload.companyName) s.workspace = payload.companyName; });
      toast('Business profile saved');
      showReply('businessMsg', 'Business profile saved.', true);
    } catch (err) {
      showReply('businessMsg', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });
  on('glossaryForm', 'submit', async event => {
    event.preventDefault();
    const term = $('#glossaryTerm').value.trim();
    const meaning = $('#glossaryMeaning').value.trim();
    if (!term || !meaning) return;
    const glossary = ((state.profile && state.profile.glossary) || []).concat([{ term, meaning }]);
    try {
      const result = await tenant('/profile', { method: 'POST', body: { glossary } });
      state.profile = result.profile || state.profile;
      $('#glossaryTerm').value = '';
      $('#glossaryMeaning').value = '';
      renderGlossary();
      toast('Term added');
    } catch (err) {
      toast(err.message, 'error');
    }
  });
  fill();
};

/* -------------------------------- knowledge ------------------------------- */
PAGES.knowledge = async function () {
  await loadState(true);
  let docs = [];
  let count = 0;

  async function refresh() {
    const result = await tenant('/knowledge');
    docs = result.knowledge || [];
    count = Number(result.count != null ? result.count : docs.length);
    renderDocs();
  }
  function renderDocs() {
    const container = $('#docs');
    $('#knowledgeCount').textContent = `${count} chunk${count === 1 ? '' : 's'}`;
    if (!docs.length) {
      container.innerHTML = '<p class="muted" data-filter-empty>No documents yet. Upload files or add text to get started.</p>';
      return;
    }
    container.innerHTML = docs.map(doc => `
      <div class="list-row" data-filter-item>
        <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-file"></use></svg></span>
        <div class="grow">
          <strong>${esc(doc.title || 'Untitled')}</strong>
          <p class="muted">${esc(doc.source || 'pasted')}${doc.chunkNo ? ` · chunk ${esc(doc.chunkNo)}` : ''}</p>
          <p class="muted">${esc(doc.textPreview || '')}</p>
        </div>
        <button class="mini-btn danger" type="button" data-delete-kb="${esc(doc.id)}">Delete</button>
      </div>`).join('');
    $$('[data-delete-kb]', container).forEach(button => {
      button.addEventListener('click', async () => {
        if (!confirm('Delete this knowledge chunk?')) return;
        button.disabled = true;
        try {
          await tenant('/knowledge/delete', { method: 'POST', body: { id: button.dataset.deleteKb } });
          toast('Chunk deleted');
          await refresh();
          _state = null;
          await loadState(true);
        } catch (err) {
          button.disabled = false;
          toast(err.message, 'error');
        }
      });
    });
    filterContainer(container, $('#knowledgeSearch').value);
  }
  on('knowledgeSearch', 'input', event => filterContainer($('#docs'), event.target.value));

  on('uploadForm', 'submit', async event => {
    event.preventDefault();
    const files = $('#uploadFiles').files;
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
      toast(`Added ${added} chunk${added === 1 ? '' : 's'}`);
      showReply('uploadNote', `Uploaded. Added ${added} chunk${added === 1 ? '' : 's'}.`, true);
      $('#uploadForm').reset();
      const dialog = $('#upload');
      if (dialog) dialog.close();
      await refresh();
      _state = null;
      await loadState(true);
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
      toast(`Added ${result.added || 0} chunk${result.added === 1 ? '' : 's'}`);
      showReply('manualNote', `Added ${result.added || 0} chunk${result.added === 1 ? '' : 's'}.`, true);
      $('#manualDocForm').reset();
      const dialog = $('#manual-doc');
      if (dialog) dialog.close();
      await refresh();
      _state = null;
      await loadState(true);
    } catch (err) {
      showReply('manualNote', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });

  async function ask(question) {
    const box = $('#knowledgeAnswer');
    if (!question) return;
    box.innerHTML = '<div class="answer-box"><span class="muted">Thinking…</span></div>';
    try {
      const result = await tenant('/ask', { method: 'POST', body: { text: question } });
      const chunks = (result.retrieved && result.retrieved.chunks) || [];
      box.innerHTML = `<div class="answer-box">
        <strong>Assistant answer</strong>
        <p>${esc(result.answer || 'No answer returned.')}</p>
        ${chunks.length ? `<div class="sources">${chunks.map(c => `<span>${esc(c.title || 'Source')}${c.score != null ? ` · ${Math.round(Number(c.score) * 100)}%` : ''}</span>`).join('')}</div>` : '<p class="muted">No knowledge sources matched this question.</p>'}
      </div>`;
    } catch (err) {
      box.innerHTML = `<div class="answer-box"><strong>Could not answer</strong><p>${esc(err.message)}</p></div>`;
    }
  }
  on('knowledgeAskForm', 'submit', event => {
    event.preventDefault();
    ask($('#knowledgeAskInput').value.trim());
  });
  $$('[data-ask]').forEach(button => {
    button.addEventListener('click', () => {
      $('#knowledgeAskInput').value = button.dataset.ask;
      ask(button.dataset.ask);
    });
  });

  try {
    await refresh();
  } catch (err) {
    $('#docs').innerHTML = `<p class="muted">${esc(err.message)}</p>`;
  }
};

/* ---------------------------------- test ---------------------------------- */
PAGES.test = async function () {
  const state = await loadState(true);
  const thread = $('#chatThread');
  function appendMessage(role, text, meta) {
    const node = document.createElement('div');
    node.className = `msg ${role}`;
    node.innerHTML = `<strong>${role === 'user' ? 'You' : 'DAM Assistant'}</strong><div>${esc(text).replace(/\n/g, '<br>')}</div>${meta ? `<span class="muted">${esc(meta)}</span>` : ''}`;
    thread.appendChild(node);
    thread.scrollTop = thread.scrollHeight;
    return node;
  }
  function renderHistory() {
    thread.innerHTML = '';
    const history = state.chatHistory || [];
    if (!history.length) {
      thread.innerHTML = '<p class="muted" id="chatEmpty">Ask a question to start the sandbox conversation.</p>';
      return;
    }
    history.forEach(item => appendMessage(item.role === 'user' ? 'user' : 'assistant', item.text || ''));
  }
  function renderDetails(result) {
    const sources = $('#sources');
    const toolsPanel = $('#tools-used');
    const chunks = (result.retrieved && result.retrieved.chunks) || [];
    const steps = result.steps || [];
    sources.innerHTML = chunks.length
      ? chunks.map(c => `<div class="list-row"><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-book"></use></svg></span><div class="grow"><strong>${esc(c.title || 'Source')}</strong><p class="muted">${c.score != null ? `Relevance ${Math.round(Number(c.score) * 100)}%` : ''}</p></div></div>`).join('')
      : '<p class="muted">No knowledge sources were used for this answer.</p>';
    toolsPanel.innerHTML = steps.length
      ? steps.map(step => `<div class="list-row"><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-plug"></use></svg></span><div class="grow"><strong>${esc(step.tool || step.name || 'Tool')}</strong><p class="muted">${step.ok === false ? 'Failed' : 'Completed'}${step.ms ? ` · ${step.ms} ms` : ''}</p></div></div>`).join('')
      : '<p class="muted">No tools were called for this answer.</p>';
  }
  renderHistory();

  on('newChat', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    try {
      await tenant('/chat/clear', { method: 'POST', body: {} });
      state.chatHistory = [];
      renderHistory();
      $('#sources').innerHTML = '<p class="muted">Ask a question to see the knowledge sources used.</p>';
      $('#tools-used').innerHTML = '<p class="muted">Ask a question to see the tools called.</p>';
      toast('Conversation cleared');
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });

  on('chatForm', 'submit', async event => {
    event.preventDefault();
    const input = $('#chatInput');
    const text = input.value.trim();
    if (!text) return;
    const button = $('#chatSend');
    const empty = $('#chatEmpty');
    if (empty) empty.remove();
    appendMessage('user', text);
    input.value = '';
    input.style.height = 'auto';
    setBusy(button, true);
    const pending = appendMessage('assistant', 'Thinking…');
    try {
      const result = await tenant('/ask', { method: 'POST', body: { text } });
      pending.innerHTML = `<strong>DAM Assistant</strong><div>${esc(result.answer || 'No answer returned.').replace(/\n/g, '<br>')}</div>`;
      renderDetails(result);
      state.chatHistory = (state.chatHistory || []).concat([
        { role: 'user', text, at: Date.now() / 1000 },
        { role: 'assistant', text: result.answer || '', at: Date.now() / 1000 },
      ]);
      _state = null;
    } catch (err) {
      pending.classList.add('error');
      pending.innerHTML = `<strong>DAM Assistant</strong><div>${esc(err.message)}</div>`;
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
      input.focus();
    }
  });

  on('chatInput', 'keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      $('#chatForm').requestSubmit();
    }
  });
  on('chatInput', 'input', event => {
    const el = event.target;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  });
};

/* ---------------------------------- tools --------------------------------- */
PAGES.tools = async function () {
  let state = await loadState(true);
  const list = $('#tool-list');

  function render() {
    const tools = state.tools || [];
    if (!tools.length) {
      list.innerHTML = '<p class="muted" data-filter-empty>No tool connections yet. Add an MCP server or REST API to get started.</p>';
      return;
    }
    list.innerHTML = tools.map(tool => `
      <div class="card content-card" data-filter-item style="margin-top:10px">
        <div class="row spread wrap">
          <div class="row"><span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-plug"></use></svg></span>
            <div><strong>${esc(tool.name || tool.id)}</strong><p class="muted">${esc((tool.type || 'mcp').toUpperCase())} · ${esc(tool.transport || 'http')}${tool.url ? ` · ${esc(tool.url)}` : ''}${tool.toolCount ? ` · ${tool.toolCount} tool${tool.toolCount === 1 ? '' : 's'}` : ''}</p></div>
          </div>
          <span class="badge ${tool.status === 'ok' ? 'green' : tool.status === 'error' ? 'red' : 'blue'}">${esc(tool.status || 'untested')}</span>
        </div>
        <div class="row spread wrap" style="margin-top:10px">
          <div class="row"><label class="switch"><input type="checkbox" role="switch" aria-label="Enable ${esc(tool.name)}" data-tool-toggle ${tool.enabled ? 'checked' : ''}><span aria-hidden="true"></span></label><span class="muted">${tool.enabled ? 'Enabled' : 'Disabled'}</span></div>
          <label class="check-row"><input type="checkbox" data-tool-link ${tool.inLink ? 'checked' : ''}> Include in MCP link</label>
          <div class="tool-actions">
            <button class="mini-btn" type="button" data-tool-test>Test</button>
            <button class="mini-btn" type="button" data-tool-notes>Notes</button>
            <button class="mini-btn danger" type="button" data-tool-delete>Delete</button>
          </div>
        </div>
        ${tool.notes ? `<p class="muted" style="margin-top:8px">${esc(tool.notes)}</p>` : ''}
      </div>`).join('');

    $$('[data-filter-item]', list).forEach(card => {
      const name = $('strong', card).textContent;
      const tool = (state.tools || []).find(t => (t.name || t.id) === name);
      if (!tool) return;
      const toggle = $('[data-tool-toggle]', card);
      const link = $('[data-tool-link]', card);
      const test = $('[data-tool-test]', card);
      const notes = $('[data-tool-notes]', card);
      const del = $('[data-tool-delete]', card);

      toggle.addEventListener('change', async () => {
        toggle.disabled = true;
        try {
          await tenant('/tools/toggle', { method: 'POST', body: { id: tool.id, enabled: toggle.checked } });
          tool.enabled = toggle.checked;
          toast(toggle.checked ? 'Tool enabled' : 'Tool disabled');
        } catch (err) {
          toggle.checked = !toggle.checked;
          toast(err.message, 'error');
        } finally { toggle.disabled = false; }
      });
      link.addEventListener('change', async () => {
        link.disabled = true;
        try {
          await tenant('/link/tool', { method: 'POST', body: { id: tool.id, inLink: link.checked } });
          tool.inLink = link.checked;
          toast(link.checked ? 'Added to MCP link' : 'Removed from MCP link');
        } catch (err) {
          link.checked = !link.checked;
          toast(err.message, 'error');
        } finally { link.disabled = false; }
      });
      test.addEventListener('click', async () => {
        setBusy(test, true);
        try {
          const result = await tenant('/tools/test', { method: 'POST', body: { id: tool.id } });
          tool.status = 'ok';
          tool.toolCount = result.toolCount || 0;
          toast(`Connected · ${result.toolCount || 0} tool${result.toolCount === 1 ? '' : 's'}`);
          render();
        } catch (err) {
          tool.status = 'error';
          toast(err.message, 'error');
          render();
        }
      });
      notes.addEventListener('click', async () => {
        const value = prompt('Notes for this tool connection', tool.notes || '');
        if (value === null) return;
        try {
          await tenant('/tools/notes', { method: 'POST', body: { id: tool.id, notes: value } });
          tool.notes = value;
          render();
          toast('Notes saved');
        } catch (err) { toast(err.message, 'error'); }
      });
      del.addEventListener('click', async () => {
        if (!confirm(`Delete "${tool.name}"?`)) return;
        del.disabled = true;
        try {
          await tenant('/tools/delete', { method: 'POST', body: { id: tool.id } });
          state.tools = (state.tools || []).filter(t => t.id !== tool.id);
          render();
          toast('Tool deleted');
        } catch (err) {
          del.disabled = false;
          toast(err.message, 'error');
        }
      });
    });
    filterContainer(list, $('#toolSearch').value);
  }

  on('toolSearch', 'input', event => filterContainer(list, event.target.value));

  const transport = $('#toolTransport');
  function syncTransportFields() {
    const value = transport.value;
    $('#toolUrlBox').hidden = value === 'stdio' || value === 'rest';
    $('#toolCmdBox').hidden = value !== 'stdio';
    $('#toolEndpointsBox').hidden = value !== 'rest';
    const urlInput = $('#toolUrl');
    if (value === 'rest') urlInput.placeholder = 'https://api.example.com';
    else urlInput.placeholder = 'https://mcp.example.com/mcp';
  }
  on(transport, 'change', syncTransportFields);
  syncTransportFields();

  on('addToolForm', 'submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    showReply('toolNote', '', true);
    const selected = $('#toolTransport').value;
    const payload = {
      name: $('#toolName').value.trim(),
      transport: selected,
      type: selected === 'rest' ? 'rest' : 'mcp',
      url: $('#toolUrl').value.trim(),
      command: $('#toolCmd').value.trim(),
      auth: $('#toolAuth').value,
      authValue: $('#toolToken').value.trim(),
      readOnly: $('#toolReadOnly').checked,
    };
    if (selected === 'rest') {
      const raw = $('#toolEndpoints').value.trim();
      try {
        payload.endpoints = raw ? JSON.parse(raw) : [];
      } catch (err) {
        setBusy(button, false);
        showReply('toolNote', 'Endpoints must be valid JSON.', false);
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
      syncTransportFields();
      const dialog = $('#add-tool');
      if (dialog) dialog.close();
      _state = null;
      state = await loadState(true);
      render();
      toast('Tool connection added');
    } catch (err) {
      showReply('toolNote', err.message, false);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false);
    }
  });

  render();
};

/* ---------------------------------- gmail --------------------------------- */
PAGES.gmail = async function () {
  let state = await loadState(true);
  const params = new URLSearchParams(location.search);
  const status = params.get('status');
  if (status === 'connected') {
    toast(`Gmail connected${params.get('account') ? `: ${params.get('account')}` : ''}`);
  } else if (status === 'error') {
    toast(params.get('message') || 'Gmail connection failed', 'error');
    showReply('gmailMsg', params.get('message') || 'Gmail connection failed', false);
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
    const badge = $('#gmailStatusBadge');
    const connected = accounts.length > 0;
    badge.textContent = connected ? `Connected (${accounts.length})` : 'Not connected';
    badge.classList.toggle('green', connected);
    $('#gmailEnabled').checked = !!gmail.enabled;
    const accountsBox = $('#gmailAccounts');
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
    const agentsBox = $('#gmailAgents');
    const agents = gmail.agents || [];
    agentsBox.innerHTML = agents.length
      ? agents.map(agent => `<span class="badge blue">${esc(agent)}</span>`).join('')
      : '<span class="muted">No agents enabled.</span>';
  }

  on('gmailEnabled', 'change', async event => {
    const input = event.currentTarget;
    input.disabled = true;
    try {
      await tenant('/google/gmail/settings', { method: 'POST', body: { enabled: input.checked } });
      state.gmail.enabled = input.checked;
      toast(input.checked ? 'Gmail tools enabled' : 'Gmail tools disabled');
      showReply('gmailMsg', '', true);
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
      setBusy(button, false);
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
  await loadState(true).catch(() => null);
  on('consentAllow', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    try {
      const result = await tenant('/google/gmail/start', { method: 'POST', body: {} });
      if (result.authUrl) location.href = result.authUrl;
      else throw new Error('No Google authorization URL returned');
    } catch (err) {
      showReply('consentMsg', err.message, false);
      toast(err.message, 'error');
      setBusy(button, false);
    }
  });
};

/* ---------------------------------- access -------------------------------- */
PAGES.access = async function () {
  const state = await loadState(true);
  const account = state.account || {};
  $('#ownerName').textContent = account.name || 'Workspace owner';
  $('#ownerEmail').textContent = account.email || '';
  $('#workspacePlan').textContent = `Workspace: ${state.workspace || '—'} · Plan: ${state.plan || 'free'}`;

  const groups = state.groups || [];
  const groupBox = $('#groupSources');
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

  const numbers = (state.privateChat && state.privateChat.numbers) || [];
  const numberBox = $('#numberSources');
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
        if (found) {
          const item = (state.privateChat.numbers || []).find(n => n.number === number);
          if (item) item.sources = found.sources;
        }
        toast('Number sources saved');
      } catch (err) { toast(err.message, 'error'); }
      finally { button.disabled = false; }
    });
  });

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
  let state = await loadState(true);
  const link = state.mcpLink || {};
  $('#mcpLinkUrl').textContent = link.url || 'Not available';
  const clients = link.clients || [];
  $('#mcpClientSummary').textContent = clients.length
    ? `${clients.length} active client${clients.length === 1 ? '' : 's'} authorized.`
    : 'No active clients yet. Share the link to authorize an AI client.';

  function renderClientsBox() {
    renderClients($('#mcpClients'), state, async () => {
      _state = null;
      state = await loadState(true);
      $('#mcpClientSummary').textContent = ((state.mcpLink && state.mcpLink.clients) || []).length
        ? `${state.mcpLink.clients.length} active client${state.mcpLink.clients.length === 1 ? '' : 's'} authorized.`
        : 'No active clients yet. Share the link to authorize an AI client.';
      renderClientsBox();
    });
  }
  renderClientsBox();

  const wa = link.wa || {};
  $('#mcpWaEnabled').checked = !!wa.enabled;
  $('#mcpWaDirect').checked = !!wa.direct;

  function renderWaGroups() {
    const groups = state.groups || [];
    const selected = new Set((state.mcpLink && state.mcpLink.wa && state.mcpLink.wa.groups) || []);
    const box = $('#mcpWaGroups');
    box.innerHTML = groups.length ? `<p class="muted" style="margin-top:8px">Groups available to this link</p>` + groups.map(group => `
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
          enabled: $('#mcpWaEnabled').checked,
          direct: $('#mcpWaDirect').checked,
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
  on('mcpWaEnabled', 'change', saveWaLink);
  on('mcpWaDirect', 'change', saveWaLink);
  renderWaGroups();

  const sourcesBox = $('#mcpToolSources');
  const tools = state.tools || [];
  sourcesBox.innerHTML = tools.length ? tools.map(tool => `
    <div class="list-row">
      <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-plug"></use></svg></span>
      <div class="grow"><strong>${esc(tool.name || tool.id)}</strong><p class="muted">${tool.toolCount || 0} tool${tool.toolCount === 1 ? '' : 's'} · ${esc(tool.status || 'untested')}${tool.enabled ? '' : ' · disabled'}</p></div>
      <label class="switch"><input type="checkbox" role="switch" aria-label="Include ${esc(tool.name)} in link" data-tool-in-link ${tool.inLink ? 'checked' : ''}><span aria-hidden="true"></span></label>
    </div>`).join('') : '<p class="muted">No tools connected yet.</p>';
  $$('[data-tool-in-link]', sourcesBox).forEach(input => {
    input.addEventListener('change', async () => {
      const row = input.closest('.list-row');
      const name = $('strong', row).textContent;
      const tool = (state.tools || []).find(t => (t.name || t.id) === name);
      if (!tool) return;
      input.disabled = true;
      try {
        await tenant('/link/tool', { method: 'POST', body: { id: tool.id, inLink: input.checked } });
        tool.inLink = input.checked;
        toast(input.checked ? 'Tool included in link' : 'Tool removed from link');
      } catch (err) {
        input.checked = !input.checked;
        toast(err.message, 'error');
      } finally { input.disabled = false; }
    });
  });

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
      setBusy(button, false);
    }
  });
};

/* --------------------------------- activity ------------------------------- */
PAGES.activity = async function () {
  let state = await loadState(true);
  const container = $('#activity-list');
  function render() {
    const items = state.activity || [];
    if (!items.length) {
      container.innerHTML = '<p class="muted" data-filter-empty>No activity recorded yet.</p>';
      return;
    }
    container.innerHTML = items.map(item => {
      const tools = (item.tools || []).filter(Boolean);
      return `<div class="list-row" data-filter-item>
        <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-activity"></use></svg></span>
        <div class="grow">
          <strong>${esc(item.who || 'Someone')} · ${esc(item.group || 'Chat')}</strong>
          <p class="muted">${esc(item.question || '')}</p>
          <p class="muted">${tools.length ? `Tools: ${esc(tools.join(', '))}` : 'No tools used'} · ${esc(fmtTime(item.at))}</p>
        </div>
      </div>`;
    }).join('');
    filterContainer(container, $('#activitySearch').value);
  }
  on('activitySearch', 'input', event => filterContainer(container, event.target.value));
  on('refreshActivity', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    try {
      state = await loadState(true);
      render();
      toast('Activity refreshed');
    } catch (err) { toast(err.message, 'error'); }
    finally { setBusy(button, false); }
  });
  render();
};

/* ----------------------------------- send --------------------------------- */
PAGES.send = async function () {
  const container = $('#sendLog');
  async function refresh() {
    container.innerHTML = '<p class="muted">Loading delivery log…</p>';
    try {
      const data = await api('/api/wagate?limit=100');
      const events = data.events || [];
      if (!events.length) {
        container.innerHTML = '<p class="muted" data-filter-empty>No WhatsApp events recorded yet.</p>';
        return;
      }
      container.innerHTML = events.map(event => {
        const status = event.status || 'unknown';
        const okStatus = ['replied', 'delivered', 'sent', 'ok'].includes(status);
        const badStatus = ['error', 'send_failed', 'invalid_signature', 'invalid_json', 'invalid_payload'].includes(status);
        const badgeClass = okStatus ? 'green' : badStatus ? 'red' : 'blue';
        const message = event.text || event.replyPreview || event.reason || event.error || '';
        return `<div class="list-row" data-filter-item>
          <span class="tile"><svg class="icon" aria-hidden="true"><use href="#icon-send"></use></svg></span>
          <div class="grow">
            <strong>${esc(event.sender || event.group || 'System')} <span class="badge ${badgeClass}">${esc(status)}</span></strong>
            <p class="muted">${esc(message)}</p>
            <p class="muted">${esc(fmtTime(event.at || event.time))}${event.error ? ` · ${esc(event.error)}` : ''}${event.reason && event.reason !== message ? ` · ${esc(event.reason)}` : ''}</p>
          </div>
        </div>`;
      }).join('');
      filterContainer(container, $('#sendSearch').value);
    } catch (err) {
      container.innerHTML = `<p class="muted">${esc(err.message)}</p>`;
    }
  }
  on('sendSearch', 'input', event => filterContainer(container, event.target.value));
  on('refreshSend', 'click', async event => {
    const button = event.currentTarget;
    setBusy(button, true);
    await refresh();
    setBusy(button, false);
    toast('Send log refreshed');
  });
  await refresh();
};

/* ---------------------------------- profile ------------------------------- */
PAGES.profile = async function () {
  const state = await loadState(true);
  const account = state.account || {};
  $('#profileName').value = account.name || '';
  $('#profileEmail').value = account.email || '';
  $('#profilePhone').value = account.phone || '';
  $('#profilePlan').value = state.plan || 'free';
  $('#profileWorkspace').value = state.workspace || '';
  $('#profileUid').value = account.uid || (_session && _session.uid) || '';
  $('#profileMcpUrl').textContent = (state.mcpLink && state.mcpLink.url) || 'Not available';

  const wa = state.whatsapp || {};
  $('#profileWaStatus').textContent = wa.connected ? 'Connected' : 'Not connected';
  $('#profileWaUrl').textContent = wa.connected ? (wa.wagateUrl || 'WaGate connected') : 'Connect a business number';
  const model = state.model || {};
  $('#profileModelStatus').textContent = model.hasKey ? 'Model configured' : 'API key needed';
  $('#profileModelName').textContent = model.model || 'No model selected';

  on('profileForm', 'submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('[type=submit]');
    setBusy(button, true);
    showReply('profileMsg', '', true);
    try {
      const result = await tenant('/account', {
        method: 'POST',
        body: {
          name: $('#profileName').value.trim(),
          email: $('#profileEmail').value.trim(),
          phone: $('#profilePhone').value.trim(),
        },
      });
      if (result.account) {
        patchState(s => { s.account = result.account; });
      }
      if (_session) {
        const updated = Object.assign({}, _session, {
          name: $('#profileName').value.trim(),
          email: $('#profileEmail').value.trim(),
          phone: $('#profilePhone').value.trim(),
        });
        saveSession(updated);
      }
      toast('Profile saved');
      showReply('profileMsg', 'Profile saved.', true);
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
      if (errorBox) errorBox.textContent = err.message;
      toast(err.message, 'error');
      setBusy(button, false, 'Log in');
    }
  });
}

/* --------------------------------- signup --------------------------------- */
function wireSignup() {
  let step = 'account';
  const form = $('#signupForm');
  if (!form) return;
  const steps = $$('[data-signup-step]', form);
  const dots = $$('.auth-steps span');
  function showStep(next) {
    step = next;
    steps.forEach(node => { node.hidden = node.dataset.signupStep !== next; });
    const order = ['account', 'connect', 'done'];
    const index = order.indexOf(next);
    dots.forEach((dot, i) => dot.classList.toggle('on', i <= index));
  }
  function error(message) {
    const box = $(`[data-signup-step="${step}"] .form-error`);
    if (box) box.textContent = message || '';
  }
  const params = new URLSearchParams(location.search);
  const planInput = form.querySelector('[name=plan]');
  if (planInput) planInput.value = params.get('plan') === 'paid' ? 'paid' : 'open';

  on(form, 'submit', async event => {
    event.preventDefault();
    error('');
    const button = form.querySelector('[type=submit]');
    setBusy(button, true);
    try {
      if (step === 'account') {
        const password = $('#signupPassword').value;
        if (password !== $('#signupConfirm').value) throw new Error('Passwords do not match');
        if (password.length < 6) throw new Error('Use at least 6 characters for your password');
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
        const webhook = data.session.webhookUrl || 'Loading webhook…';
        $('#signupWebhook').textContent = webhook;
        showStep('connect');
      } else if (step === 'connect') {
        const wagate = {
          action: 'wagate',
          uid: _session.uid,
          token: _session.token,
          user: _session,
          wagateUrl: $('#signupWagateUrl').value.trim() || 'https://wagate.opendrap.website/v1',
          wagateToken: $('#signupWagateToken').value.trim(),
          verifyToken: $('#signupVerifyToken').value.trim(),
        };
        const gateResult = await api('/api/auth/wagate', { method: 'POST', body: wagate });
        if (gateResult.session) saveSession(gateResult.session);
        const groq = {
          action: 'groq',
          uid: _session.uid,
          token: _session.token,
          user: _session,
          groqKey: $('#signupGroqKey').value.trim(),
          groqModel: $('#signupGroqModel').value.trim() || 'meta-llama/llama-3.1-8b-instant',
        };
        const groqResult = await api('/api/auth/groq', { method: 'POST', body: groq });
        if (groqResult.session) saveSession(groqResult.session);
        showStep('done');
      }
    } catch (err) {
      error(err.message);
      toast(err.message, 'error');
    } finally {
      setBusy(button, false, button.dataset.label || (step === 'account' ? 'Create account' : 'Finish setup'));
    }
  });

  on('signupCopyWebhook', 'click', async () => {
    const text = $('#signupWebhook').textContent;
    if (navigator.clipboard) await navigator.clipboard.writeText(text).catch(() => {});
    toast('Webhook copied');
  });
  showStep('account');
}

/* ------------------------------ landing contact --------------------------- */
function wireContact() {
  const form = $('#contactForm');
  if (!form) return;
  on(form, 'submit', async event => {
    event.preventDefault();
    const box = $('#contactMsg');
    const button = form.querySelector('[type=submit]');
    if (box) box.textContent = '';
    setBusy(button, true);
    try {
      await api('/api/contact', {
        method: 'POST',
        body: {
          name: $('#contactName').value.trim(),
          company: $('#contactCompany').value.trim(),
          phone: $('#contactPhone').value.trim(),
          email: $('#contactEmail').value.trim(),
          topic: $('#contactTopic').value,
          message: $('#contactMessage').value.trim(),
        },
      });
      form.reset();
      if (box) { box.textContent = 'Thank you — we received your message and will reply within one working day.'; box.classList.add('ok'); }
      toast('Message sent');
    } catch (err) {
      if (box) { box.textContent = err.message; box.classList.remove('ok'); }
      toast(err.message, 'error');
    } finally { setBusy(button, false); }
  });
}

/* ----------------------------------- boot --------------------------------- */
async function init() {
  wireCommon();
  const page = document.body.dataset.page || '';
  if (document.body.classList.contains('console')) {
    if (!_session) {
      const next = encodeURIComponent(location.pathname + location.search);
      location.replace(`/login?next=${next}`);
      return;
    }
    try {
      await loadState(true);
    } catch (err) {
      if (err.status === 401) {
        clearSession();
        location.replace('/login');
        return;
      }
      toast(err.message, 'error');
    }
    if (PAGES[page]) {
      try {
        await PAGES[page]();
      } catch (err) {
        if (err.status === 401) {
          clearSession();
          location.replace('/login');
          return;
        }
        toast(err.message, 'error');
        console.error(err);
      }
    }
  } else if (page === 'login') {
    wireLogin();
  } else if (page === 'signup') {
    wireSignup();
  } else {
    wireContact();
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
