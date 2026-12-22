/* Shared register / login / onboarding wizard. No jQuery, no dependencies. */
(function () {
  'use strict';

  var KEY = 'wa-auth-v2';
  var root = document.getElementById('authRoot');
  var session = loadSession();
  var draft = {};
  var step = location.pathname === '/register' ? 'account' : 'login';
  var busy = false;

  function loadSession() {
    try { return JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (e) { return null; }
  }
  function saveSession(value) {
    if (!value || typeof value !== 'object' || !value.uid || !value.token) return;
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

  // Add the current user's id/token (and a session backup for serverless cold
  // starts where the server has no writable disk) to every API call.
  var nativeFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    var url = typeof input === 'string' ? input : (input && input.url) || '';
    var options = init || {};
    if (url.indexOf('/api/') !== -1 && session && session.uid && session.token) {
      var headers = new Headers(options.headers || (input && input.headers) || {});
      headers.set('X-User-Id', session.uid);
      headers.set('X-Session-Token', session.token);
      try { headers.set('X-User-Session', encodeURIComponent(JSON.stringify(session))); } catch (e) {}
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
        field('authCompany', 'Company name', 'Your company') +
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
        '<div class="auth-step-head"><span class="auth-step-icon">⚡</span><div><h2>Connect WhatsApp automation</h2><p>Step 2 of 3 — WaGate delivers messages, Groq powers replies.</p></div></div>' +

        '<div class="auth-section"><div class="auth-section-title"><span>1</span> WaGate delivery</div>' +
        field('authWagateUrl', 'WaGate URL', 'https://wagate.opendrap.website/v1', 'text', 'Your WaGate API base URL.') +
        '<div class="auth-grid-2">' +
        field('authWagateToken', 'WaGate token', 'your-wagate-token') +
        field('authVerifyToken', 'Verify token', 'your-verify-token') +
        '</div>' +
        '<code class="auth-webhook" id="authWebhook">' + esc(webhook) + '</code>' +
        '<button type="button" class="auth-mini" id="authCopy">Copy webhook</button></div>' +

        '<div class="auth-section"><div class="auth-section-title"><span>2</span> AI model (NVIDIA or Groq)</div>' +
        '<div class="auth-grid-2">' +
        field('authGroqKey', 'NVIDIA or Groq API key', 'nvapi-...') +
        field('authGroqModel', 'Model name', cfg.groqModel || 'meta-llama/llama-3.1-8b-instant') +
        '</div></div>' +

        '<div class="auth-error" id="authError"></div>' +
        '<button class="auth-btn primary" id="authGo">Finish setup →</button></section>';
    }

    return '<section class="auth-step auth-done" data-step="done">' +
      '<div class="check">✅</div><h2>You’re all set</h2>' +
      '<p>Step 3 of 3 — your workspace is connected. Open the dashboard to manage your modules, workflow and chat.</p>' +
      '<button class="auth-btn primary" id="authDashboard">Open dashboard</button>' +
      '<button class="auth-btn" id="authWorkflow">Open workflow builder</button>' +
      '<button class="auth-btn" id="authChat">Open chat</button>' +
      '<button class="auth-link" id="authLogout">Use a different account</button></section>';
  }

  function render() {
    root.innerHTML = '<div class="auth-screen" id="authScreen"><div class="auth-card">' +
      '<div class="auth-brand"><div class="mark">D</div><h1>DAM WhatsApp Agent</h1></div>' +
      progress() + stepMarkup() + '</div></div>';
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
    var workflow = $('#authWorkflow');
    if (workflow) workflow.addEventListener('click', function () {
      location.href = '/console#mcp';
    });
    var dashboard = $('#authDashboard');
    if (dashboard) dashboard.addEventListener('click', function () {
      if (location.pathname === '/console') unlock();
      else location.href = '/console';
    });
    var chat = $('#authChat');
    if (chat) chat.addEventListener('click', function () {
      location.href = '/console#chat';
    });
    var logout = $('#authLogout');
    if (logout) logout.addEventListener('click', function () {
      clearSession(); step = 'login'; render();
    });
  }

  function submit() {
    if (busy) return;
    error('');
    setBusy(true);

    if (step === 'login') {
      authPost('login', { email: val('#authEmail'), password: val('#authPassword') })
        .then(function (data) {
          if (!data.ok) { error(data.error || 'Login failed'); setBusy(false); return; }
          if (!data.session || !data.session.uid || !data.session.token) {
            error('Login failed — server returned no session. Please try again.');
            setBusy(false);
            return;
          }
          saveSession(data.session);
          // Always land on the console after a successful login.
          if (location.pathname === '/console') unlock();
          else location.href = '/console';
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
        company: val('#authCompany'), name: val('#authName'), phone: val('#authPhone'), email: val('#authEmail'),
        password: password, confirmPassword: val('#authConfirm'),
        plan: new URLSearchParams(location.search).get('plan') === 'paid' ? 'paid' : 'open'
      }).then(function (data) {
        if (!data.ok) { error(data.error || 'Registration failed'); setBusy(false); return; }
        if (!data.session || !data.session.uid || !data.session.token) {
          error('Registration failed — server returned no session. Please try again.');
          setBusy(false);
          return;
        }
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
        if (data.session) saveSession(data.session);
        return authPost('groq', groq);
      }).then(function (data) {
        if (!data || !data.ok) { error((data && data.error) || 'Could not save AI key'); setBusy(false); return; }
        if (data.session) saveSession(data.session);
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

  // Run page‑wide event bindings once a session is active.
  function applyBindings() {
    bind();
    window.removeEventListener('wa:auth', applyBindings);
  }

  function bind() {
    // WhatsApp Configure button — open the WaGate modal
    var waBtn = $('#openWa');
    if (waBtn) {
      waBtn.addEventListener('click', function () {
        var msgEl = $('#authError') || {};
        if (typeof msgEl === 'object' && msgEl.textContent) {
          msgEl.textContent = '';
        } else {
          var m = document.querySelector('#waMsg');
          if (m) m.textContent = '';
        }
        open('waModal');
      });
    }
    // Multi-MCP — navigate to the console section.
    var mcpBtn = $('#openMcp');
    if (mcpBtn) {
      mcpBtn.addEventListener('click', function () {
        window.location.href = '/console#mcp';
      });
    }
    // Logout
    var logoutBtn = $('#logout');
    if (logoutBtn) {
      logoutBtn.addEventListener('click', function () {
        clearSession();
        var landing = (location.pathname === '/console' || location.pathname.indexOf('dashboard.html') !== -1)
          ? '/console' : '/';
        location.replace(landing);
      });
    }
  }

  if (!root) return;

  // If a completed session exists, open straight into the app.
  if (session && session.uid && session.token) {
    setTimeout(unlock, 0);
  } else {
    render();
  }

  // Apply page‑wide bindings once the auth event fires (after session is known).
  window.addEventListener('wa:auth', applyBindings);
})();
