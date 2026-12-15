/* Shared register / login / onboarding wizard. No jQuery, no dependencies. */
(function () {
  'use strict';

  var KEY = 'wa-auth-v2';
  var root = document.getElementById('authRoot');
  var session = loadSession();
  var draft = {};
  var step = 'login';
  var busy = false;

  function loadSession() {
    try { return JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (e) { return null; }
  }
  function saveSession(value) {
    session = value;
    try { localStorage.setItem(KEY, JSON.stringify(value)); } catch (e) {}
  }
  function clearSession() {
    session = null;
    try { localStorage.removeItem(KEY); } catch (e) {}
  }
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function $(sel) { return document.querySelector(sel); }
  function field(id, label, placeholder, type, hint) {
    return '<div class="auth-field"><label for="' + id + '">' + label + '</label>' +
      '<input id="' + id + '" type="' + (type || 'text') + '" placeholder="' + esc(placeholder || '') + '"' +
      (type === 'password' ? ' autocomplete="new-password"' : '') + ' />' +
      (hint ? '<span class="auth-hint">' + hint + '</span>' : '') + '</div>';
  }

  // Add the current user's id/token to every API call made by the page.
  var nativeFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    var url = typeof input === 'string' ? input : (input && input.url) || '';
    var options = init || {};
    if (url.indexOf('/api/') !== -1 && session && session.uid && session.token) {
      var headers = new Headers(options.headers || (input && input.headers) || {});
      headers.set('X-User-Id', session.uid);
      headers.set('X-Session-Token', session.token);
      if (input && typeof input.clone === 'function') {
        input = new Request(input, { headers: headers });
      } else {
        options = Object.assign({}, options, { headers: headers });
      }
    }
    return nativeFetch(input, options);
  };

  // Available on every page (including dashboard) even when no auth UI is mounted.
  window.WA_AUTH = {
    session: function () { return session; },
    clear: clearSession,
    save: saveSession,
    unlock: unlock
  };

  function authPost(action, payload) {
    var body = Object.assign({}, payload || {}, { action: action });
    if (session && session.uid) {
      body.uid = session.uid;
      body.token = session.token;
      // Sent so setup steps still work when the server has no writable disk.
      body.user = session;
    }
    return nativeFetch('/api/auth/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    }).then(function (res) {
      return res.json().catch(function () { return { ok: false, error: 'Bad response from server' }; });
    });
  }

  function val(id) { var el = $(id); return el ? String(el.value || '').trim() : ''; }
  function error(message) { var el = $('#authError'); if (el) el.textContent = message || ''; }
  function setBusy(on) {
    busy = on;
    document.querySelectorAll('.auth-btn').forEach(function (b) { b.disabled = on; });
  }

  var STEP_ORDER = ['account', 'connect', 'done'];
  function progress() {
    var index = step === 'login' ? 0 : STEP_ORDER.indexOf(step) + 1;
    var total = 3;
    var html = '<div class="auth-progress">';
    for (var i = 1; i <= total; i += 1) html += '<span class="' + (i <= index ? 'on' : '') + '"></span>';
    return html + '</div>';
  }

  function renderAuthMcpList() {
    var list = $('#authMcpList');
    if (!list) return;
    var servers = (session && session.mcpServers) || [];
    list.innerHTML = servers.length
      ? servers.map(function (m) {
          return '<div class="tpl-item" data-mcp="' + esc(m.id) + '"><strong>' + esc(m.name) +
            ' <span class="auth-hint">' + esc(m.transport || 'http') + '</span></strong>' +
            '<button type="button" data-mcp-act="test">Test</button>' +
            '<button type="button" data-mcp-act="delete">Delete</button></div>';
        }).join('')
      : '<p class="auth-hint">No MCP servers yet — optional, add one below.</p>';
  }

  function stepMarkup() {
    if (step === 'login') {
      return '<section class="auth-step" data-step="login">' +
        '<div class="auth-step-head"><span class="auth-step-icon">🔐</span><div><h2>Welcome back</h2><p>Sign in to open your dashboard.</p></div></div>' +
        field('authEmail', 'Email', 'you@example.com', 'email') +
        field('authPassword', 'Password', 'your password', 'password') +
        '<div class="auth-error" id="authError"></div>' +
        '<button class="auth-btn primary" id="authGo">Login</button>' +
        '<button class="auth-link" data-step="account">New here? Create an account</button></section>';
    }

    if (step === 'account') {
      return '<section class="auth-step" data-step="account">' +
        '<div class="auth-step-head"><span class="auth-step-icon">👤</span><div><h2>Create your account</h2><p>Step 1 of 3 — the details for your private workspace.</p></div></div>' +
        field('authName', 'Full name', 'Your name') +
        field('authPhone', 'Phone number', '+91 98765 43210', 'tel') +
        field('authEmail', 'Email', 'you@example.com', 'email') +
        field('authPassword', 'Create password', 'at least 6 characters', 'password') +
        field('authConfirm', 'Confirm password', 'repeat password', 'password') +
        '<div class="auth-error" id="authError"></div>' +
        '<button class="auth-btn primary" id="authGo">Create account →</button>' +
        '<button class="auth-link" data-step="login">Already registered? Login</button></section>';
    }

    if (step === 'connect') {
      var webhook = (session && session.webhookUrl) || 'https://dam-whatsapp-agent.vercel.app/' + (session && session.uid ? session.uid : 'uidXXXX') + '/webhook';
      var cfg = (session && session.config) || {};
      return '<section class="auth-step" data-step="connect">' +
        '<div class="auth-step-head"><span class="auth-step-icon">⚡</span><div><h2>Connect your workspace</h2><p>Step 2 of 3 — WaGate sends, Groq thinks, MCP adds tools.</p></div></div>' +

        '<div class="auth-section"><div class="auth-section-title"><span>1</span> WaGate delivery</div>' +
        field('authWagateUrl', 'WaGate URL', 'https://wagate.opendrap.website/v1', 'text', 'Your WaGate API base URL.') +
        '<div class="auth-grid-2">' +
        field('authWagateToken', 'WaGate token', 'your-wagate-token') +
        field('authVerifyToken', 'Verify token', 'your-verify-token') +
        '</div>' +
        '<code class="auth-webhook" id="authWebhook">' + esc(webhook) + '</code>' +
        '<button type="button" class="auth-mini" id="authCopy">Copy webhook</button></div>' +

        '<div class="auth-section"><div class="auth-section-title"><span>2</span> GroqCloud AI</div>' +
        '<div class="auth-grid-2">' +
        field('authGroqKey', 'Groq API key', 'gsk_...') +
        field('authGroqModel', 'Model name', cfg.groqModel || 'meta-llama/llama-3.1-8b-instant') +
        '</div></div>' +

        '<div class="auth-section"><div class="auth-section-title"><span>3</span> MCP servers <em>optional</em></div>' +
        '<div class="auth-grid-2">' +
        field('authMcpName', 'Connection name', 'Filesystem MCP') +
        '<div class="auth-field"><label for="authMcpTransport">Transport</label><select id="authMcpTransport">' +
        '<option value="http">HTTP / Streamable HTTP</option><option value="sse">SSE</option>' +
        '<option value="stdio">stdio / local command</option></select></div>' +
        '</div>' +
        field('authMcpUrl', 'Server URL', 'https://mcp.example.com/mcp') +
        field('authMcpToken', 'Bearer token (optional)', 'token') +
        '<button type="button" class="auth-mini" id="authMcpAdd">+ Add MCP server</button>' +
        '<div class="tpl-list" id="authMcpList"></div></div>' +

        '<div class="auth-error" id="authError"></div>' +
        '<button class="auth-btn primary" id="authGo">Finish setup →</button></section>';
    }

    return '<section class="auth-step auth-done" data-step="done">' +
      '<div class="check">✅</div><h2>You’re all set</h2>' +
      '<p>Step 3 of 3 — your workspace is connected. Open the dashboard to manage MCP servers, WhatsApp automation, workflow and chat.</p>' +
      '<button class="auth-btn primary" id="authDashboard">Open dashboard</button>' +
      '<button class="auth-btn" id="authWorkflow">Open workflow builder</button>' +
      '<button class="auth-btn" id="authChat">Open chat</button>' +
      '<button class="auth-link" id="authLogout">Use a different account</button></section>';
  }

  function render() {
    root.innerHTML = '<div class="auth-screen" id="authScreen"><div class="auth-card">' +
      '<div class="auth-brand"><div class="mark">D</div><h1>DAM WhatsApp Agent</h1></div>' +
      progress() + stepMarkup() + '</div></div>';
    renderAuthMcpList();
    bindStep();
  }

  function bindStep() {
    document.querySelectorAll('[data-step]').forEach(function (el) {
      if (el.tagName === 'BUTTON') el.addEventListener('click', function () {
        step = el.getAttribute('data-step');
        error('');
        render();
      });
    });
    var go = $('#authGo');
    if (go) go.addEventListener('click', submit);
    var copy = $('#authCopy');
    if (copy) copy.addEventListener('click', function () {
      var text = $('#authWebhook').textContent;
      if (navigator.clipboard) navigator.clipboard.writeText(text).then(function () { copy.textContent = 'Copied'; });
      else { copy.textContent = 'Copy the URL above'; }
    });
    var addMcp = $('#authMcpAdd');
    if (addMcp) addMcp.addEventListener('click', addMcpServer);
    var mcpList = $('#authMcpList');
    if (mcpList && step === 'connect') {
      mcpList.addEventListener('click', function (event) {
        var item = event.target.closest('[data-mcp]');
        if (!item) return;
        var id = item.getAttribute('data-mcp');
        var action = event.target.closest('[data-mcp-act]');
        if (!action) return;
        var act = action.getAttribute('data-mcp-act');
        error('');
        setBusy(true);
        authPost(act === 'test' ? 'mcp_test' : 'mcp_delete', { id: id })
          .then(function (data) {
            setBusy(false);
            if (!data.ok) { error(data.error || 'Action failed'); return; }
            if (data.session) saveSession(data.session);
            if (data.message) { error(data.message); }
            renderAuthMcpList();
          })
          .catch(function () { error('Cannot reach the server'); setBusy(false); });
      });
    }
    var workflow = $('#authWorkflow');
    if (workflow) workflow.addEventListener('click', function () {
      location.href = 'workflow-builder.html';
    });
    var dashboard = $('#authDashboard');
    if (dashboard) dashboard.addEventListener('click', function () {
      if (location.pathname.indexOf('dashboard.html') !== -1) unlock();
      else location.href = 'dashboard.html';
    });
    var chat = $('#authChat');
    if (chat) chat.addEventListener('click', function () {
      if (document.querySelector('.phone')) unlock();
      else location.href = 'chat-ui.html';
    });
    var logout = $('#authLogout');
    if (logout) logout.addEventListener('click', function () {
      clearSession(); step = 'login'; render();
    });
  }

  function addMcpServer() {
    if (busy) return;
    var transport = ($('#authMcpTransport') && $('#authMcpTransport').value) || 'http';
    var payload = {
      name: val('#authMcpName'),
      transport: transport,
      url: val('#authMcpUrl'),
      command: val('#authMcpCommand'),
      accessToken: val('#authMcpToken')
    };
    if (!payload.name) { error('Give the connection a name.'); return; }
    if (transport === 'stdio' && !payload.command) { error('A command is required for stdio.'); return; }
    if (transport !== 'stdio' && !payload.url) { error('A URL is required for HTTP/SSE.'); return; }
    error('');
    setBusy(true);
    authPost('mcp_add', payload).then(function (data) {
      setBusy(false);
      if (!data.ok) { error(data.error || 'Could not add MCP server'); return; }
      if (data.session) saveSession(data.session);
      renderAuthMcpList();
      $('#authMcpName').value = '';
      $('#authMcpUrl').value = '';
      $('#authMcpToken').value = '';
    }).catch(function () { error('Cannot reach the server'); setBusy(false); });
  }

  function submit() {
    if (busy) return;
    error('');
    setBusy(true);

    if (step === 'login') {
      authPost('login', { email: val('#authEmail'), password: val('#authPassword') })
        .then(function (data) {
          if (!data.ok) { error(data.error || 'Login failed'); setBusy(false); return; }
          saveSession(data.session);
          var cfg = (data.session && data.session.config) || {};
          if (!cfg.wagateToken || !cfg.groqKey) {
            step = 'connect'; render(); return;
          }
          // Always land on the dashboard after a successful login.
          if (location.pathname.indexOf('dashboard.html') !== -1) unlock();
          else location.href = 'dashboard.html';
          return;
        })
        .catch(function () { error('Cannot reach the server'); setBusy(false); });
      return;
    }

    if (step === 'account') {
      var password = val('#authPassword');
      if (password !== val('#authConfirm')) { error('Passwords do not match'); setBusy(false); return; }
      if (password.length < 6) { error('Use at least 6 characters'); setBusy(false); return; }
      authPost('register', {
        name: val('#authName'), phone: val('#authPhone'), email: val('#authEmail'),
        password: password, confirmPassword: val('#authConfirm')
      }).then(function (data) {
        if (!data.ok) { error(data.error || 'Registration failed'); setBusy(false); return; }
        saveSession(data.session);
        step = 'connect'; render();
      }).catch(function () { error('Cannot reach the server'); setBusy(false); });
      return;
    }

    if (step === 'connect') {
      var wagate = {
        wagateUrl: val('#authWagateUrl') || 'https://wagate.opendrap.website/v1',
        wagateToken: val('#authWagateToken'),
        verifyToken: val('#authVerifyToken')
      };
      var groq = {
        groqKey: val('#authGroqKey'),
        groqModel: val('#authGroqModel') || 'meta-llama/llama-3.1-8b-instant'
      };
      authPost('wagate', wagate).then(function (data) {
        if (!data.ok) { error(data.error || 'Could not save WaGate details'); setBusy(false); return; }
        saveSession(data.session);
        return authPost('groq', groq);
      }).then(function (data) {
        if (!data || !data.ok) { error((data && data.error) || 'Could not save Groq details'); setBusy(false); return; }
        saveSession(data.session);
        setBusy(false);
        step = 'done'; render();
      }).catch(function () { error('Cannot reach the server'); setBusy(false); });
    }
  }

  function unlock() {
    document.body.classList.remove('locked');
    if ($('#authScreen')) $('#authScreen').hidden = true;
    window.dispatchEvent(new CustomEvent('wa:auth', { detail: session }));
  }

  if (!root) return;

  // If a completed session exists, open straight into the app.
  if (session && session.uid && session.token) {
    var cfg = (session.config || {});
    if (cfg.wagateUrl && cfg.wagateToken && cfg.groqKey) {
      setTimeout(unlock, 0);
    } else {
      step = 'connect';
      render();
    }
  } else {
    render();
  }
})();
