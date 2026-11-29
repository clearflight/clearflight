/* Auth state: session token, current user, login/register/logout.

The session cookie is set by the server and invisible here (HttpOnly); this module only:
  - caches the current user (`authState.user`) so pages do not call /auth/me every time
  - puts user into state and broadcasts it after login, so the shell updates the top bar
  - clears it on logout/401

**Roles are not on user.** user carries `apps: [{id, name, role}]` — which applications
I joined and my role in each. `isAdmin()` therefore must ask "in which application",
defaulting to the currently selected one.

There is no "route guard" layer: when unauthenticated the backend returns 401 and the
shell overlays the login page on `clearflight:unauthorized`. The frontend only renders; the backend always has the final say.
*/

import { api } from './api.js';
import { t } from './i18n/index.js';
import { emit, state } from './store.js';

export const authState = {
  user: null,        // {id, username, display_name, apps:[{id,name,role}]}
  ready: false,      // whether /auth/me has been called yet
};

/** Operator channel (CLEARFLIGHT_AUTH_TOKEN) or zero-config anonymous: no user.id, allowed across applications. */
export function isOperator() {
  return !!authState.user && !authState.user.id;
}

/** Applications I joined (anonymous/operator gets all of them). */
export function myApps() {
  return (authState.user && authState.user.apps) || [];
}

/** My role in an application; empty string if I am not a member. */
export function appRole(appId = state.applicationId) {
  if (isOperator()) return 'admin';
  const hit = myApps().find((a) => a.id === appId);
  return (hit && hit.role) || '';
}

/** Whether I am an admin of an application (default: the current one). */
export function isAdmin(appId) {
  return appRole(appId) === 'admin';
}

/**
 * System administrator: manages system-wide release policy and the cross-application summary.
 *
 * Distinct from an application admin — administering one application does not grant the
 * right to write policy for every team; operator token / empty-DB anonymous count too (no user.id).
 */
export function isSystemAdmin() {
  if (!authState.user) return false;
  if (isOperator()) return true;
  return !!authState.user.is_system_admin;
}

/** May create applications ⇔ admin in any application. */
export function canCreateApp() {
  return isOperator() || myApps().some((a) => a.role === 'admin');
}

/**
 * The name to put next to an avatar.
 *
 * A display name is the person's own data and is never translated — switching the
 * interface to English must not rename a colleague. The built-in `admin` account is
 * the exception: it starts with no display name, because "system administrator" is a
 * role, not a name. Label it in the current language instead of showing the bare
 * username, and fall back to the username for everyone else who left it empty.
 */
export function personName(u) {
  if (!u) return '';
  if (u.display_name) return u.display_name;
  if (u.username === 'admin' && u.is_system_admin) return t('System administrator');
  return u.username || '?';
}

export function setUser(user) {
  authState.user = user || null;
  state.user = authState.user;
  authState.ready = true;
  emit('user', authState.user);
}

export async function login(username, password) {
  // The session arrives as an HttpOnly cookie; there is nothing to store on this side.
  const out = await api.login(username, password);
  setUser(out.user);
  return out.user;
}

/** Register: server creates the account → auto-joins the default application as admin → returns a session. */
export async function register(username, password, displayName = '') {
  const out = await api.register(username, password, displayName);
  setUser(out.user);
  return out.user;
}

export async function logout() {
  try { await api.logout(); } catch { /* session may already be invalid, ignore */ }
  setUser(null);
}

/** Fetch the current identity. Returns null on 401 (the caller decides whether to show login). */
export async function loadMe() {
  try {
    const user = await api.me();
    setUser(user);
    return user;
  } catch (err) {
    if (err.status === 401) {
      setUser(null);
      return null;
    }
    throw err;
  }
}
