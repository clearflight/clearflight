/* Minimal i18n: a flat dictionary per locale + {var} interpolation + runtime switching.
 *
 * No i18n library under the zero-build constraint: an entry is a plain object, keys
 * simply happen to contain dots for readability, and lookups match the whole string
 * (no nested parsing — one less split, and no surprises with dots inside a key).
 *
 * Missing-entry policy: current locale → the key itself. English is the source
 * language, so a missing entry renders readable English instead of an opaque key.
 */

import zhCN from './zh-CN.js';
import zhTW from './zh-TW.js';
import en from './en.js';

export const LOCALES = [
  { id: 'zh-CN', label: '简体中文', short: '简' },
  { id: 'zh-TW', label: '繁體中文', short: '繁' },
  { id: 'en', label: 'English', short: 'EN' },
];

const DICTS = { 'zh-CN': zhCN, 'zh-TW': zhTW, en };

const PERSIST_KEY = 'clearflight.ui.prefs';

function detect() {
  try {
    const saved = JSON.parse(localStorage.getItem(PERSIST_KEY) || '{}').locale;
    if (saved && DICTS[saved]) return saved;
  } catch { /* ignore */ }
  // Browser language: zh-TW / zh-HK / zh-Hant → traditional; other zh → simplified
  const nav = String(navigator.language || '').toLowerCase();
  if (/^zh-(tw|hk|mo|hant)/.test(nav)) return 'zh-TW';
  if (nav.startsWith('zh')) return 'zh-CN';
  return 'en';
}

export const i18nState = { locale: detect() };

let listeners = new Set();

export function getLocale() { return i18nState.locale; }

export function onLocaleChange(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function setLocale(locale) {
  if (!DICTS[locale] || locale === i18nState.locale) return;
  i18nState.locale = locale;
  document.documentElement.lang = locale;
  try {
    const prefs = JSON.parse(localStorage.getItem(PERSIST_KEY) || '{}');
    prefs.locale = locale;
    localStorage.setItem(PERSIST_KEY, JSON.stringify(prefs));
  } catch { /* ignore */ }
  for (const fn of listeners) {
    try { fn(locale); } catch (err) { console.error('[clearflight] locale listener', err); }
  }
}

/** Look up an entry. `vars` values replace {name}; a missing entry falls back to the key. */
export function t(key, vars) {
  const dict = DICTS[i18nState.locale] || {};
  let s = dict[key];
  // English is the source language, so the key is already the text to render.
  // Do not return early: strings carrying {p0} still need the interpolation below.
  if (s === undefined) s = key;
  if (!vars) return s;
  return String(s).replace(/\{(\w+)\}/g, (m, k) => (
    Object.prototype.hasOwnProperty.call(vars, k) ? String(vars[k]) : m));
}

/** Sync <html lang> on first mount, for CSS :lang() and screen readers. */
export function applyLocaleAttrs() {
  document.documentElement.lang = i18nState.locale;
}

/* Common backend error codes → localized text.
 * The server returns English messages now; this keeps the short label consistent
 * with the UI language. Codes we do not cover fall back to the server message. */
const ERROR_KEYS = {
  not_found: 'err.notFound',
  bad_request: 'err.badRequest',
  conflict: 'err.conflict',
  forbidden: 'err.forbidden',
  unauthorized: 'err.unauthorized',
  rate_limited: 'err.rateLimited',
  internal: 'err.internal',
};

export function localizeError(err) {
  if (!err) return '';
  const key = ERROR_KEYS[err.code];
  if (!key) return err.message || String(err);
  const base = t(key);
  // The server message usually names the concrete object (component, path) — keep it
  const detail = err.message || '';
  // Full-width colon for Chinese locales: a half-width one reads as a mixed-script typo
  const sep = i18nState.locale === 'en' ? ': ' : '：';
  return detail ? `${base}${sep}${detail}` : base;
}
