/* Minimal DOM helpers: create elements, escape, keyed incremental list updates. No deps, no build. */

import { t } from './i18n/index.js';
export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

/**
 * Create an element: h('div.card', {onclick}, child, 'text')
 * If the second argument is not a props object (string / number / node / array), it is a child.
 */
export function h(tag, props, ...children) {
  const [name, ...classes] = String(tag).split('.');
  const el = document.createElement(name || 'div');
  if (classes.length) el.className = classes.join(' ');

  const isProps = props !== null && typeof props === 'object'
    && !Array.isArray(props) && !isNode(props);
  if (!isProps && props !== null && props !== undefined && props !== false) {
    children.unshift(props);
  } else if (isProps) {
    for (const [k, v] of Object.entries(props)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class' || k === 'className') el.className = [el.className, v].filter(Boolean).join(' ');
      else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
      else if (k === 'dataset') Object.assign(el.dataset, v);
      else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2).toLowerCase(), v);
      else if (k === 'html') el.innerHTML = v;
      else if (k === 'text') el.textContent = v;
      else if (k === 'ref' && typeof v === 'function') v(el);
      else if (k in el && k !== 'list' && typeof v !== 'object') el[k] = v;
      else el.setAttribute(k, v === true ? '' : String(v));
    }
  }
  append(el, children);
  return el;
}

export function isNode(v) {
  return v !== null && typeof v === 'object'
    && (typeof Node !== 'undefined' ? v instanceof Node : typeof v.nodeType === 'number');
}

function append(el, children) {
  for (const c of children.flat(4)) {
    if (c === null || c === undefined || c === false || c === true) continue;
    if (isNode(c)) { el.appendChild(c); continue; }
    // Embedding a node in a template string yields literals like "[object HTMLSpanElement]"; dropping is safer
    if (typeof c === 'object') continue;
    el.appendChild(document.createTextNode(String(c)));
  }
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

export function mount(parent, ...children) {
  clear(parent);
  append(parent, children);
  return parent;
}

/** HTML escape: every dynamic value interpolated into innerHTML must pass through this */
export function esc(value) {
  if (value === null || value === undefined) return '';
  return String(value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

/**
 * Compile a user search term into a RegExp.
 * UI-P2-3: log search gained "regex" and "case-sensitive" modes —
 *  - regex=false: literal match, all regex metacharacters escaped (old behaviour; .*() in input is harmless)
 *  - regex=true: input is used as the regex source; returns null on compile failure (caller hints the user)
 * @returns {RegExp|null}
 */
export function compileSearch(query, { regex = false, caseSensitive = false, global = false } = {}) {
  const q = String(query || '').trim();
  if (!q) return null;
  const src = regex ? q : q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  try {
    return new RegExp(src, `${caseSensitive ? '' : 'i'}${global ? 'g' : ''}`);
  } catch {
    return null; // invalid regex (e.g. `[` or `a(`): let the caller degrade gracefully
  }
}

/**
 * Highlight search hits (escape first, then wrap in mark).
 * Pass re to reuse an already compiled regex and avoid recompiling it per line.
 */
export function highlight(text, query, { regex = false, caseSensitive = false, re = null } = {}) {
  const safe = esc(text ?? '');
  const q = String(query || '').trim();
  if (!q) return safe;
  const use = re || compileSearch(q, { regex, caseSensitive, global: true });
  if (!use) return safe;
  return safe.replace(use, (m) => `<span class="log-mark">${m}</span>`);
}

/**
 * Keyed incremental list update: only create/move/update/remove the nodes that differ,
 * so a full innerHTML repaint does not lose scroll position or expanded state.
 */
export function renderList(container, items, { key, create, update }) {
  const existing = new Map();
  for (const node of Array.from(container.children)) {
    existing.set(node.dataset.key, node);
  }
  const seen = new Set();
  let cursor = null; // last node already in place

  for (const item of items) {
    const k = String(key(item));
    seen.add(k);
    let node = existing.get(k);
    if (node) {
      update(node, item);
      existing.delete(k);
    } else {
      node = create(item);
      node.dataset.key = k;
    }
    const target = cursor ? cursor.nextSibling : container.firstChild;
    if (node !== target) container.insertBefore(node, target);
    cursor = node;
  }
  for (const [, node] of existing) {
    if (!seen.has(node.dataset.key)) node.remove();
  }
  return container;
}

/* ------------------------------------------------------------ formatting */

export function fmtDuration(ms) {
  if (ms === null || ms === undefined) return '—';
  const v = Number(ms);
  if (!isFinite(v)) return '—';
  if (v < 1000) return `${Math.round(v)}ms`;
  if (v < 60000) return `${(v / 1000).toFixed(1)}s`;
  const m = Math.floor(v / 60000);
  const s = Math.round((v % 60000) / 1000);
  return `${m}m${String(s).padStart(2, '0')}s`;
}

export function fmtBytes(n) {
  const v = Number(n || 0);
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  return `${(v / 1024 / 1024).toFixed(2)} MB`;
}

export function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

/** Full date-time `YYYY-MM-DD HH:mm` (includes the year, so cross-year records stay distinct). */
export function fmtDateTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

export function fmtAgo(iso) {
  if (!iso) return '—';
  const ts = new Date(iso).getTime();
  if (isNaN(ts)) return String(iso);
  const diff = Date.now() - ts;
  if (diff < 0) return t('just now');
  const s = Math.floor(diff / 1000);
  if (s < 60) return t('{p0}s ago', { p0: s });
  const m = Math.floor(s / 60);
  if (m < 60) return t('{p0}m ago', { p0: m });
  const hr = Math.floor(m / 60);
  if (hr < 24) return t('{p0}h ago', { p0: hr });
  const d = Math.floor(hr / 24);
  if (d < 30) return t('{p0}d ago', { p0: d });
  return fmtTime(iso);
}

export function debounce(fn, wait = 200) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), wait);
  };
}

export function throttle(fn, wait = 1000) {
  let last = 0;
  let timer = null;
  return (...args) => {
    const now = Date.now();
    if (now - last >= wait) { last = now; fn(...args); }
    else if (!timer) {
      timer = setTimeout(() => { last = Date.now(); timer = null; fn(...args); }, wait - (now - last));
    }
  };
}
