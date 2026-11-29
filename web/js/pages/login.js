/* Login / register page: full-screen overlay + one card.

With zero config (no users in the DB) it does not appear: that is anonymous admin mode. Once
an account exists, an unauthenticated visitor lands here. Registration is self-service — the
first registrant becomes admin of the default application; admins then invite existing users in. */
import { login, register } from '../auth.js';
import { FieldHint } from '../components.js';
import { h } from '../dom.js';
import { t } from '../i18n/index.js';

let host = null;

export function hideLogin() {
  if (host && host.parentNode) host.parentNode.removeChild(host);
  host = null;
}

/**
 * Show the login page.
 * @param {{onSuccess?: Function, reason?: string, mode?: 'login'|'register'}} opts
 */
export function showLogin({ onSuccess, reason = '', mode = 'login' } = {}) {
  if (host) {
    const input = host.querySelector('input[name="username"]');
    if (input) input.focus();
    return;
  }

  let tab = mode === 'register' ? 'register' : 'login';
  const err = h('div.login__error');

  const username = h('input.input', {
    name: 'username',
    autocomplete: 'username',
    placeholder: t('Username'),
    autofocus: true,
  });
  const display = h('input.input', {
    name: 'display_name',
    autocomplete: 'nickname',
    placeholder: t('Optional'),
  });
  const password = h('input.input', {
    name: 'password',
    type: 'password',
    autocomplete: 'current-password',
    placeholder: t('Password'),
  });
  const confirm = h('input.input', {
    name: 'confirm',
    type: 'password',
    autocomplete: 'new-password',
    placeholder: t('Repeat password'),
  });
  const submit = h('button.btn.btn--primary.login__submit', { type: 'submit' }, t('Sign in'));

  const displayField = h('label.field', h('span.field__label', t('Display name (optional)')), display);
  const confirmField = h('label.field', h('span.field__label', t('Confirm password')), confirm);
  // Show the rules only for registration; login does not need them (old passwords may not match new rules)
  const passwordHint = FieldHint(t('At least 8 characters; not all digits, and must not contain the username'));
  const passwordField = h('label.field',
    h('span.field__label', t('Password'), passwordHint), password);

  const hint = h('div.login__hint');

  const tabs = h('div.login__tabs');
  const paintTabs = () => {
    const isReg = tab === 'register';
    tabs.replaceChildren(
      h('button', {
        type: 'button',
        class: `login__tab${isReg ? '' : ' is-on'}`,
        onclick: () => { if (tab !== 'login') { tab = 'login'; err.textContent = ''; paintTabs(); } },
      }, t('Sign in')),
      h('button', {
        type: 'button',
        class: `login__tab${isReg ? ' is-on' : ''}`,
        onclick: () => { if (tab !== 'register') { tab = 'register'; err.textContent = ''; paintTabs(); } },
      }, t('Register')));
    displayField.style.display = isReg ? '' : 'none';
    confirmField.style.display = isReg ? '' : 'none';
    passwordHint.style.display = isReg ? '' : 'none';
    submit.textContent = isReg ? t('Sign up and continue') : t('Sign in');
    password.setAttribute('autocomplete', isReg ? 'new-password' : 'current-password');
    hint.textContent = isReg
      ? t('After signing up you join the default application as its administrator; you can then create more applications and invite colleagues.')
      : t('No account yet? Use “Sign up” above to create one yourself.');
    username.focus();
  };
  paintTabs();

  const form = h('form.login__form', {
    onsubmit: async (e) => {
      e.preventDefault();
      err.textContent = '';
      const u = username.value.trim();
      const p = password.value;
      if (!u || !p) { err.textContent = t('Sign in with your username and password.'); return; }
      if (tab === 'register') {
        if (p.length < 8) { err.textContent = t('Password must be at least 8 characters'); return; }
        if (p !== confirm.value) { err.textContent = t('The two passwords do not match'); return; }
      }
      submit.disabled = true;
      submit.classList.add('is-loading');
      try {
        const user = tab === 'register'
          ? await register(u, p, display.value.trim())
          : await login(u, p);
        hideLogin();
        if (typeof onSuccess === 'function') onSuccess(user);
      } catch (ex) {
        let msg = ex.message || (tab === 'register' ? t('Registration failed') : t('Sign-in failed'));
        if (ex.status === 429) {
          msg = t('Too many attempts. Wait a minute and try again.');
        } else if (tab === 'register' && ex.status === 409) {
          // "Username already exists" almost always means the person's own earlier sign-up did
          // go through, and they came back here after the session dropped. Leaving them on the
          // registration form with an English server string reads as "registration is broken",
          // so flip to the login tab with the name kept.
          msg = t('This username is already registered. Enter its password to sign in, or pick another name.');
          tab = 'login';
          paintTabs();
          username.value = u;
        } else if (tab === 'register' && ex.status === 400 && /password/i.test(ex.message || '')) {
          msg = t('Password does not meet the rules: at least 8 characters, not all digits, and must not contain the username.');
        }
        err.textContent = msg;
        password.value = '';
        if (tab === 'register') confirm.value = '';
        password.focus();
      } finally {
        submit.disabled = false;
        submit.classList.remove('is-loading');
      }
    },
  },
    h('label.field',
      h('span.field__label', t('Username')),
      username),
    displayField,
    passwordField,
    confirmField,
    err,
    submit);

  host = h('div.login',
    h('div.login__card',
      h('div.login__brand',
        h('div.app__brand-mark', 'CF'),
        h('div',
          h('div.login__title', 'ClearFlight'),
          h('div.login__sub', t('Sign in to continue')))),
      reason ? h('div.login__reason', reason) : null,
      tabs,
      form,
      hint));

  // Do not mount(body): that would wipe .app and the toast container
  document.body.appendChild(host);
  setTimeout(() => username.focus(), 30);
}
