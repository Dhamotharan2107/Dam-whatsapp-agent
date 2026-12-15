/* Shared register / login / onboarding wizard. No jQuery, no dependencies. */
(function () {
  'use strict';

  var KEY = 'wa-auth-v2';
  var root = document.getElementById('authRoot');
  if (!root) return;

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

  function authPost(action, payload) {
    var body = Object.assign({}, payload || {}, { action: action });
    if (session && session.uid) { body.uid = session.uid; body.token = session.token; }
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

  var STEP_ORDER = ['account', 'wagate', 'connection', 'groq', 'done'];
  function progress() {
    var index = step === 'login' ? 0 : STEP_ORDER.indexOf(step) + 1;
    var total = 6;
    var html = '<div class="auth-progress">';
    for (var i = 1; i <= total; i += 1) html += '<span class="' + (i <= index ? 'on' : '') + '"></span>';
    return html + '</div>';
  }

  function stepMarkup() {
    if (step === 'login') {
      return '<section class="auth-step" data-step="login">' +
        '<h2>Welcome back</h2><p>Sign in with the email and password you created.</p>' +
        field('authEmail', 'Email', 'you@example.com', 'email') +
        field('authPassword', 'Password', 'your password', 'password') +
        '<div class="auth-error" id="authError"></div>' +
        '<button class="auth-btn primary" id="authGo">Login</button>' +
        '<button class="auth-link" data-step="account">New here? Create an account</button></section>';
    }
    if (step === 'account') {
      return '<section class="auth-step" data-step="account">' +
        '<h2>Create your account</h2><p>Step 1 of 4. These details belong only to your WhatsApp workspace.</p>' +
        field('authName', 'Full name', 'Your name') +
        field('authPhone', 'Phone number', '+91 98765 43210', 'tel') +
        field('authEmail', 'Email', 'you@example.com', 'email') +
        field('authPassword', 'Create password', 'at least 6 characters', 'password') +
        field('authConfirm', 'Confirm password', 'repeat password', 'password') +
        '<div class="auth-error" id="authError"></div>' +
        '<button class="auth-btn primary" id="authGo">Create account</button>' +
        '<button class="auth-link" data-step="login">Already registered? Login</button></section>';
    }
    if (step === 'wagate') {
      return '<section class="auth-step" data-step="wagate">' +
        '<h2>Connect WaGate</h2><p>Step 2 of 4. Add the sending URL and token from your WaGate dashboard.</p>' +
        field('authWagateUrl', 'WaGate URL', 'https://wagate.opendrap.website/v1', 'text', 'The base URL used to send WhatsApp messages.') +
        field('authWagateToken', 'WaGate token', 'your-wagate-token') +
        field('authVerifyToken', 'WaGate verify token', 'your-verify-token', 'text', 'Used to verify the webhook challenge from WaGate.') +
        '<div class="auth-error" id="authError"></div>' +
        '<button class="auth-btn primary" id="authGo">Save &amp; continue</button></section>';
    }
    if (step === 'connection') {
      var url = (session && session.webhookUrl) || '';
      return '<section class="auth-step" data-step="connection">' +
        '<h2>Your webhook is ready</h2>' +
        '<p>Step 3 of 4. Copy this unique URL and paste it as the receiving webhook in WaGate. Your user id is ' +
        esc(session && session.uid ? session.uid : '') + '.</p>' +
        '<code class="auth-webhook" id="authWebhook">' + esc(url) + '</code>' +
        '<div class="auth-row"><button class="auth-btn" id="authCopy">Copy URL</button>' +
        '<button class="auth-btn primary" id="authGo">I have connected it</button></div>' +
        '<div class="auth-error" id="authError"></div></section>';
    }
    if (step === 'groq') {
      return '<section class="auth-step" data-step="groq">' +
        '<h2>Connect GroqCloud</h2><p>Step 4 of 4. Add your Groq API key and the model name to use for replies.</p>' +
        field('authGroqKey', 'Groq API key', 'gsk_...') +
        field('authGroqModel', 'Model name', 'meta-llama/llama-3.1-8b-instant', 'text', 'Example: meta-llama/llama-3.1-8b-instant') +
        '<div class="auth-error" id="authError"></div>' +
        '<button class="auth-btn primary" id="authGo">Finish setup</button></section>';
    }
    return '<section class="auth-step auth-done" data-step="done">' +
      '<div class="check">✅</div><h2>Setup complete</h2>' +
      '<p>Your workspace is connected. Create or customise a workflow and templates, then open the chat.</p>' +
      '<button class="auth-btn primary" id="authWorkflow">Create / customise workflow</button>' +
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
      location.href = 'workflow-builder.html';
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
          if (!cfg.wagateUrl || !cfg.wagateToken) step = 'wagate';
          else if (!cfg.groqKey) step = 'groq';
          else { unlock(); return; }
          render();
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
        step = 'wagate'; render();
      }).catch(function () { error('Cannot reach the server'); setBusy(false); });
      return;
    }

    if (step === 'wagate') {
      authPost('wagate', {
        wagateUrl: val('#authWagateUrl') || 'https://wagate.opendrap.website/v1',
        wagateToken: val('#authWagateToken'),
        verifyToken: val('#authVerifyToken')
      }).then(function (data) {
        if (!data.ok) { error(data.error || 'Could not save WaGate details'); setBusy(false); return; }
        saveSession(data.session);
        step = 'connection'; render();
      }).catch(function () { error('Cannot reach the server'); setBusy(false); });
      return;
    }

    if (step === 'groq') {
      authPost('groq', {
        groqKey: val('#authGroqKey'),
        groqModel: val('#authGroqModel') || 'meta-llama/llama-3.1-8b-instant'
      }).then(function (data) {
        if (!data.ok) { error(data.error || 'Could not save Groq details'); setBusy(false); return; }
        saveSession(data.session);
        step = 'done'; render();
      }).catch(function () { error('Cannot reach the server'); setBusy(false); });
    }
  }

  function unlock() {
    document.body.classList.remove('locked');
    if ($('#authScreen')) $('#authScreen').hidden = true;
    window.dispatchEvent(new CustomEvent('wa:auth', { detail: session }));
  }

  window.WA_AUTH = {
    session: function () { return session; },
    clear: clearSession,
    unlock: unlock
  };

  // If a completed session exists, open straight into the app.
  if (session && session.uid && session.token) {
    var cfg = (session.config || {});
    if (cfg.wagateUrl && cfg.wagateToken && cfg.groqKey) {
      setTimeout(unlock, 0);
    } else {
      step = (!cfg.wagateUrl || !cfg.wagateToken) ? 'wagate' : 'groq';
      render();
    }
  } else {
    render();
  }
})();
