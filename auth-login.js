(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const i18n = window.OpenPodcastI18n;
  const t = key => i18n.t('ux.auth_' + key);
  const options = JSON.parse($('auth-options').textContent);
  const form = $('loginForm'), password = $('pw'), name = $('username');
  const message = $('msg'), submit = $('submitBtn'), label = $('btnLabel');
  const branding = window.__BRANDING__;
  if (branding?.name) {
    document.title = i18n.t('login.title').replace('Podcast Studio', branding.name);
    document.querySelector('title').removeAttribute('data-i18n');
  }
  function notify(text, kind = 'err') {
    message.textContent = text;
    message.className = 'msg ' + kind;
  }
  form.hidden = !options.local;
  $('oidcLogin').hidden = !options.oidc;
  $('oidcLogin').textContent = t('sign_in_with').replace('{provider}', options.provider);
  $('oidcLogin').href = '/auth/oidc/start?' + new URLSearchParams({next: options.next});
  if (options.error) notify(i18n.t(options.error));
  else if (options.recovery) notify(t('recovery_mode'), 'info');
  if (options.local) name.focus();
  $('togglePw').addEventListener('click', () => {
    const showing = password.type === 'password';
    password.type = showing ? 'text' : 'password';
    $('togglePw').setAttribute('aria-pressed', String(showing));
    $('togglePw').textContent = showing ? '\u00d7' : '\u25c9';
    password.focus();
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (submit.disabled || !form.reportValidity()) return;
    submit.disabled = true;
    label.textContent = i18n.t('login.loading');
    message.className = 'msg';
    const data = new FormData(form);
    data.set('next', options.next);
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 20000);
    try {
      const response = await fetch('/login' + (options.recovery ? '?local=1' : ''), {
        method: 'POST', body: data, credentials: 'same-origin', signal: ctrl.signal
      });
      const result = await response.json();
      if (!response.ok || !result.ok) {
        const key = result.error || result.detail;
        notify(typeof key === 'string' && key.startsWith('ux.auth_') ? i18n.t(key) : t('invalid_credentials'));
        password.value = '';
        password.focus();
        return;
      }
      // Trust neither a query parameter nor an unexpected server redirect blindly.
      const destination = new URL(result.redirect || '/', location.origin);
      location.assign(destination.origin === location.origin ? destination.href : '/');
    } catch (_) {
      notify(t('connection_error'));
    } finally {
      clearTimeout(timer);
      submit.disabled = false;
      label.textContent = i18n.t('login.submit');
    }
  });
})();
