(() => {
  'use strict';
  const root = document.getElementById('auth-management');
  if (!root) return;
  const {el, request, error} = PodcastUX;
  const t = key => window.OpenPodcastI18n.t('ux.auth_' + key);
  const text = (key, values = {}) => t(key).replace(/\{(\w+)\}/g, (all, key) => values[key] ?? all);
  const mark = (node, key) => { node.setAttribute('data-i18n', 'ux.auth_' + key); return node; };
  const button = (key, kind = '') => mark(el('button', t(key), {type: 'button', class: 'btn ' + kind}), key);
  let state = null, busy = false, settingsDirty = false, userID = null, groupID = null;
  const status = el('p', t('loading'), {role: 'status', 'aria-live': 'polite', class: 'auth-status'});
  const reload = button('reload');
  const top = el('div', undefined, {class: 'auth-actions'});
  top.append(reload, status);
  document.getElementById('auth-toolbar').append(top);

  function section(key, hint) {
    const node = el('section', undefined, {class: 'auth-section', 'aria-label': t(key)});
    node.append(mark(el('h4', t(key)), key), mark(el('p', t(hint), {class: 'sub'}), hint));
    document.getElementById('auth-directory').append(node);
    return node;
  }
  function field(form, key, type = 'text', hint) {
    const id = 'auth-' + key, row = el('div', undefined, {class: 'cfg-row'});
    const copy = el('div'), label = mark(el('label', t(key), {for: id}), key);
    const input = el(type === 'select' ? 'select' : type === 'textarea' ? 'textarea' : 'input', undefined,
      {id, ...(type === 'select' || type === 'textarea' ? {} : {type}), ...(type === 'password' ? {autocomplete: 'new-password'} : {})});
    copy.append(label);
    if (hint) {
      copy.append(mark(el('div', t(hint), {class: 'desc', id: id + '-hint'}), hint));
      input.setAttribute('aria-describedby', id + '-hint');
    }
    row.append(copy, input); form.append(row); return input;
  }
  function options(select, items) {
    for (const [value, label] of items) select.append(mark(el('option', t(label), {value}), label));
  }
  function setBusy(value) {
    busy = value;
    root.setAttribute('aria-busy', String(value));
    for (const control of root.querySelectorAll('input,select,textarea,button')) control.disabled = value || !state;
    reload.disabled = value;
    syncOidc();
    if (!value && state) {
      user.username.disabled = user.groups.disabled = user.password.disabled = Boolean(userID && state.users.find(u => u.id === userID)?.source === 'oidc');
    }
  }
  function showError(err) {
    status.textContent = error(err);
    if (err.status === 401 || err.status === 403 || err.status === 303) {
      status.textContent += ' ' + t('sign_in');
    }
  }
  async function load(fillSettings = false) {
    state = await request('/admin/auth');
    if (fillSettings) {
      for (const [key, input] of Object.entries(cfg)) {
        if (key === 'client_secret' || key === 'clear_client_secret') {
          if (input.type === 'checkbox') input.checked = false; else input.value = '';
        } else if (input.type === 'checkbox') input.checked = state.settings[key];
        else input.value = state.settings[key] || (key === 'redirect_uri' ? location.origin + '/auth/oidc/callback' : '');
      }
      settingsDirty = false;
    }
    secretHint.textContent = t(state.settings.secret_from_env ? 'secret_env' : state.settings.secret_configured ? 'secret_stored' : 'secret_missing');
    proof.textContent = t(state.provider_verified ? 'provider_verified' : 'provider_unverified');
    renderUsers(); renderGroups();
    const selected = new Set([...user.groups.selectedOptions].map(o => o.value));
    user.groups.replaceChildren();
    for (const group of state.groups) {
      const option = el('option', group.name + ' (' + t('role_' + group.role) + ')', {value: group.id});
      option.selected = selected.has(group.id); user.groups.append(option);
    }
  }
  async function action(callback, fillSettings = false) {
    if (busy) return;
    setBusy(true); status.textContent = t('saving');
    try {
      const result = await callback();
      if (result === 'reauth') {
        location.assign('/login?manual=1&next=' + encodeURIComponent('/admin#authentication'));
        return;
      }
      await load(fillSettings);
      status.textContent = t('saved');
    } catch (err) { showError(err); }
    finally { setBusy(false); }
  }

  const loginSection = document.getElementById('auth-login-options');
  const settingsForm = el('form'), cfg = {};
  loginSection.append(settingsForm);
  cfg.login_mode = field(settingsForm, 'login_mode', 'select', 'login_mode_hint');
  options(cfg.login_mode, [['local', 'mode_local'], ['both', 'mode_both'], ['oidc', 'mode_oidc']]);
  const oidcFields = el('fieldset', undefined, {class: 'auth-oidc-fields', hidden: '', disabled: ''});
  settingsForm.append(oidcFields);
  cfg.auto_redirect = field(oidcFields, 'auto_redirect', 'checkbox', 'auto_redirect_hint');
  cfg.provider_name = field(oidcFields, 'provider_name'); cfg.provider_name.maxLength = 80;
  cfg.issuer = field(oidcFields, 'issuer', 'url', 'issuer_hint');
  cfg.client_id = field(oidcFields, 'client_id');
  cfg.client_secret = field(oidcFields, 'client_secret', 'password', 'secret_hint');
  cfg.clear_client_secret = field(oidcFields, 'clear_client_secret', 'checkbox');
  const secretHint = el('p', '', {class: 'sub'}); oidcFields.append(secretHint);
  cfg.redirect_uri = field(oidcFields, 'redirect_uri', 'url', 'redirect_uri_hint');
  cfg.scopes = field(oidcFields, 'scopes');
  cfg.groups_claim = field(oidcFields, 'groups_claim', 'text', 'groups_claim_hint');
  cfg.token_endpoint_auth_method = field(oidcFields, 'token_endpoint_auth_method', 'select');
  options(cfg.token_endpoint_auth_method, [['client_secret_basic', 'method_basic'], ['client_secret_post', 'method_post']]);
  cfg.auto_provision = field(oidcFields, 'auto_provision', 'checkbox', 'auto_provision_hint');
  const proof = el('p', '', {class: 'sub', role: 'status'});
  const saveSettings = button('save_settings', 'btn-primary'); saveSettings.type = 'submit';
  const test = button('test_oidc');
  const loginActions = el('div', undefined, {class: 'auth-actions'});
  loginActions.append(saveSettings, test); oidcFields.append(proof); settingsForm.append(loginActions);
  function usesOidc() { return ['both', 'oidc'].includes(cfg.login_mode.value); }
  function syncOidc() {
    const enabled = usesOidc(), locked = busy || !state;
    oidcFields.hidden = !enabled; oidcFields.disabled = !enabled || locked;
    test.hidden = !enabled; test.disabled = !enabled || locked;
    document.getElementById('auth-login_mode-hint').hidden = !enabled;
    cfg.client_secret.disabled = cfg.clear_client_secret.disabled = locked || !!state?.settings.secret_from_env;
    group.oidc_names.closest('.cfg-row').hidden = !enabled;
    group.oidc_names.disabled = !enabled || locked;
  }
  cfg.login_mode.addEventListener('change', () => { syncOidc(); if (state) renderGroups(); });
  settingsForm.addEventListener('input', () => { settingsDirty = true; status.textContent = t('unsaved'); });
  settingsForm.addEventListener('change', () => { settingsDirty = true; status.textContent = t('unsaved'); });
  settingsForm.onsubmit = event => {
    event.preventDefault();
    if (!settingsForm.reportValidity()) return;
    // Do not validate, clear or post hidden drafts when selecting local login.
    const next = {login_mode: cfg.login_mode.value, auto_redirect: false};
    if (usesOidc()) for (const [key, input] of Object.entries(cfg)) {
      if (!input.disabled) next[key] = input.type === 'checkbox' ? input.checked : input.value;
    }
    action(async () => {
      await request('/admin/auth/settings', {method: 'PUT', body: JSON.stringify(next)});
      const current = state.users.find(u => u.id === state.current_user);
      if ((next.login_mode === 'oidc' && state.settings.login_mode !== 'oidc' && current?.source === 'local') || current?.source === 'oidc') return 'reauth';
    }, true);
  };
  test.onclick = () => {
    if (settingsDirty) { status.textContent = t('save_first'); return; }
    location.assign('/auth/oidc/start?next=' + encodeURIComponent('/admin#authentication'));
  };

  const usersSection = section('users', 'users_hint');
  const usersList = el('div', undefined, {class: 'auth-table-wrap'});
  const newUser = button('new_user'); usersSection.append(newUser, usersList);
  const userForm = el('form', undefined, {class: 'auth-editor'}); userForm.hidden = true;
  const userHeading = mark(el('h5', t('new_user')), 'new_user'); userForm.append(userHeading);
  const user = {};
  user.username = field(userForm, 'username', 'text', 'username_hint');
  user.username.autocomplete = 'off'; user.username.maxLength = 64; user.username.required = true;
  user.display_name = field(userForm, 'display_name'); user.display_name.maxLength = 120; user.display_name.required = true;
  user.password = field(userForm, 'password', 'password', 'password_hint'); user.password.minLength = 12;
  user.active = field(userForm, 'active', 'checkbox');
  user.groups = field(userForm, 'user_groups', 'select', 'user_groups_hint'); user.groups.multiple = true; user.groups.size = 5;
  const externalHint = mark(el('p', t('managed_externally'), {class: 'sub'}), 'managed_externally'); externalHint.hidden = true;
  const saveUser = button('save_user', 'btn-primary'); saveUser.type = 'submit';
  const cancelUser = button('cancel');
  const userActions = el('div', undefined, {class: 'auth-actions'}); userActions.append(saveUser, cancelUser);
  userForm.append(externalHint, userActions); usersSection.append(userForm);
  function editUser(item) {
    userID = item?.id || null; userForm.hidden = false;
    userHeading.textContent = t(item ? 'edit_user' : 'new_user');
    user.username.value = item?.username || '';
    user.display_name.value = item?.display_name || '';
    user.password.value = ''; user.password.required = !item;
    user.active.checked = item?.active ?? true;
    const defaultHost = !item ? state.groups.find(g => g.role === 'host')?.id : null;
    for (const option of user.groups.options) option.selected = item
      ? (item.groups || []).includes(option.value) : option.value === defaultHost;
    externalHint.hidden = item?.source !== 'oidc'; setBusy(false);
    (item?.source === 'oidc' ? user.display_name : user.username).focus();
  }
  newUser.onclick = () => editUser(null);
  cancelUser.onclick = () => { userForm.hidden = true; userID = null; user.password.value = ''; newUser.focus(); };
  userForm.onsubmit = event => {
    event.preventDefault(); if (!userForm.reportValidity()) return;
    const id = userID, item = state.users.find(u => u.id === id);
    const payload = {display_name: user.display_name.value, active: user.active.checked};
    if (item?.source !== 'oidc') {
      payload.username = user.username.value;
      payload.groups = [...user.groups.selectedOptions].map(option => option.value);
      if (user.password.value) payload.password = user.password.value;
    }
    action(async () => {
      await request('/admin/auth/users' + (id ? '/' + encodeURIComponent(id) : ''), {method: id ? 'PUT' : 'POST', body: JSON.stringify(payload)});
      user.password.value = ''; userForm.hidden = true; userID = null;
      if (id === state.current_user) return 'reauth';
    });
  };
  function table(headings) {
    const wrapper = el('table', undefined, {class: 'auth-table'}), head = el('thead'), row = el('tr'), body = el('tbody');
    for (const key of headings) row.append(el('th', t(key), {scope: 'col'}));
    head.append(row); wrapper.append(head, body); return {wrapper, body};
  }
  function renderUsers() {
    const {wrapper, body} = table(['username', 'source', 'user_groups', 'active', 'actions']);
    for (const item of state.users) {
      const row = el('tr'), identity = el('td'), actions = el('td');
      identity.append(el('strong', item.username, {translate: 'no', 'data-i18n-ignore': ''}), el('div', item.display_name, {translate: 'no', 'data-i18n-ignore': ''}));
      const names = item.groups.map(id => state.groups.find(g => g.id === id)?.name).filter(Boolean).join(', ') || t('no_groups');
      row.append(identity, el('td', t('source_' + item.source)), el('td', names, {translate: 'no', 'data-i18n-ignore': ''}), el('td', t(item.active ? 'yes' : 'no')));
      const edit = button('edit'), revoke = button('revoke'), remove = button('delete');
      for (const b of [edit, revoke, remove]) b.setAttribute('aria-label', b.textContent + ': ' + item.username);
      edit.onclick = () => editUser(item);
      revoke.onclick = () => {
        if (!confirm(text('confirm_revoke', {name: item.username}))) return;
        action(async () => {
          await request('/admin/auth/users/' + encodeURIComponent(item.id) + '/revoke', {method: 'POST'});
          if (item.id === state.current_user) return 'reauth';
        });
      };
      remove.onclick = () => {
        if (!confirm(text('confirm_delete_user', {name: item.username}))) return;
        action(async () => {
          await request('/admin/auth/users/' + encodeURIComponent(item.id), {method: 'DELETE'});
          if (item.id === state.current_user) return 'reauth';
        });
      };
      const buttons = el('div', undefined, {class: 'auth-actions'}); buttons.append(edit, revoke, remove); actions.append(buttons); row.append(actions); body.append(row);
    }
    usersList.replaceChildren(state.users.length ? wrapper : el('p', t('empty_users')));
  }

  const groupsSection = section('groups', 'groups_hint');
  const groupsList = el('div', undefined, {class: 'auth-table-wrap'});
  const newGroup = button('new_group'); groupsSection.append(newGroup, groupsList);
  const groupForm = el('form', undefined, {class: 'auth-editor'}); groupForm.hidden = true;
  const groupHeading = mark(el('h5', t('new_group')), 'new_group'); groupForm.append(groupHeading);
  const group = {};
  group.name = field(groupForm, 'group_name'); group.name.required = true; group.name.maxLength = 80;
  group.role = field(groupForm, 'role', 'select'); options(group.role, [['host', 'role_host'], ['admin', 'role_admin']]);
  group.oidc_names = field(groupForm, 'oidc_names', 'textarea', 'oidc_names_hint'); group.oidc_names.rows = 4;
  const saveGroup = button('save_group', 'btn-primary'); saveGroup.type = 'submit';
  const cancelGroup = button('cancel');
  const groupActions = el('div', undefined, {class: 'auth-actions'}); groupActions.append(saveGroup, cancelGroup);
  groupForm.append(groupActions); groupsSection.append(groupForm);
  function editGroup(item) {
    groupID = item?.id || null; groupForm.hidden = false;
    groupHeading.textContent = t(item ? 'edit_group' : 'new_group');
    group.name.value = item?.name || ''; group.role.value = item?.role || 'host';
    group.oidc_names.value = (item?.oidc_names || []).join('\n'); group.name.focus();
  }
  newGroup.onclick = () => editGroup(null);
  cancelGroup.onclick = () => { groupForm.hidden = true; groupID = null; newGroup.focus(); };
  function groupChangeNeedsLogin(id) {
    const current = state.users.find(u => u.id === state.current_user);
    return current?.source === 'oidc' || current?.groups.includes(id);
  }
  groupForm.onsubmit = event => {
    event.preventDefault(); if (!groupForm.reportValidity()) return;
    const id = groupID;
    const payload = {name: group.name.value, role: group.role.value};
    if (usesOidc()) payload.oidc_names = group.oidc_names.value.split('\n').map(s => s.trim()).filter(Boolean);
    action(async () => {
      await request('/admin/auth/groups' + (id ? '/' + encodeURIComponent(id) : ''), {method: id ? 'PUT' : 'POST', body: JSON.stringify(payload)});
      groupForm.hidden = true; groupID = null;
      if (groupChangeNeedsLogin(id)) return 'reauth';
    });
  };
  function renderGroups() {
    const {wrapper, body} = table(['group_name', 'role', ...(usesOidc() ? ['oidc_names'] : []), 'actions']);
    for (const item of state.groups) {
      const row = el('tr'), actions = el('td');
      row.append(el('td', item.name, {translate: 'no', 'data-i18n-ignore': ''}), el('td', t('role_' + item.role)));
      if (usesOidc()) row.append(el('td', item.oidc_names.join(', ') || t('none'), {translate: 'no', 'data-i18n-ignore': ''}));
      const edit = button('edit'), remove = button('delete');
      edit.setAttribute('aria-label', t('edit') + ': ' + item.name); remove.setAttribute('aria-label', t('delete') + ': ' + item.name);
      edit.onclick = () => editGroup(item);
      remove.onclick = () => {
        if (!confirm(text('confirm_delete_group', {name: item.name}))) return;
        action(async () => {
          await request('/admin/auth/groups/' + encodeURIComponent(item.id), {method: 'DELETE'});
          if (groupChangeNeedsLogin(item.id)) return 'reauth';
        });
      };
      const buttons = el('div', undefined, {class: 'auth-actions'}); buttons.append(edit, remove); actions.append(buttons); row.append(actions); body.append(row);
    }
    groupsList.replaceChildren(state.groups.length ? wrapper : el('p', t('empty_groups')));
  }
  reload.onclick = async () => {
    if (busy) return;
    setBusy(true); status.textContent = t('loading');
    try { await load(!state); status.textContent = settingsDirty ? t('unsaved') : t('loaded'); }
    catch (err) { showError(err); }
    finally { setBusy(false); }
  };
  document.addEventListener('i18n:applied', () => {
    window.OpenPodcastI18n.apply(root);
    if (!busy && state) status.textContent = settingsDirty ? t('unsaved') : t('loaded');
  });
  setBusy(true);
  load(true).then(() => { status.textContent = t('loaded'); }).catch(showError).finally(() => setBusy(false));
})();
