/* Component layer: status badges, empty/loading/error, toast, modal, run rows, stage, logs, artifacts. */

import {
  compileSearch, h, clear, esc, fmtAgo, fmtBytes, fmtDateTime, fmtDuration, fmtTime,
  highlight, isNode, renderList,
} from './dom.js';
import { state } from './store.js';
import { PAGE_SIZES } from './pagination.js';
import { t } from './i18n/index.js';

/* Use getters rather than plain properties: these must be re-evaluated after a language switch.
   A plain `success: t('Success')` call would freeze at module load, so a language switch would not take effect. */
export const STATUS_TEXT = {
  get success() { return t('Success'); },
  get failed() { return t('Failed'); },
  get running() { return t('Running'); },
  get pending() { return t('Queued'); },
  get skipped() { return t('Skipped'); },
  get canceled() { return t('Canceled'); },
  get timed_out() { return t('Timed out'); },
  get waiting() { return t('Waiting'); },
  get manual() { return t('Awaiting manual trigger'); },
};

/**
 * Status icon (UI-P1-1): inline SVG in the same colour family as the badge (currentColor).
 * Replaces the emoji in step rows (✅❌⏳🔶) — emoji degrade to tofu boxes on some Android/desktop browsers,
 * and they speak a completely different visual language from the coloured run/stage badges.
 *
 * The shape itself carries information: check / cross / spinner / pause / dash stay distinguishable
 * in greyscale or for colour-blind users between success and failed (this is UI-P1-1's acceptance point).
 */
const STATUS_PATHS = {
  // check
  success: 'M2.5 6.2 5 8.7 9.5 4',
  // cross
  failed: 'M3 3.6 9 9.6 M9 3.6 3 9.6',
  // partial failure (timed_out reuses the cross; copy and colour tell them apart)
  timed_out: 'M3 3.6 9 9.6 M9 3.6 3 9.6',
  // spinner uses an arc: CSS rotation
  running: 'M6 1.8a4.2 4.2 0 1 0 4.2 4.2',
  pending: 'M6 3v3.2l2.1 1.4',
  waiting: 'M6 3v3.2l2.1 1.4',
  manual: 'M4 3.2v5.6 M8 3.2v5.6',
  skipped: 'M3 6h6',
  canceled: 'M3.4 3.4l5.2 5.2 M8.6 3.4 3.4 8.6',
};

export function StatusIcon(status, { size = 12 } = {}) {
  const s = status || 'pending';
  const d = STATUS_PATHS[s] || STATUS_PATHS.pending;
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 12 12');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  svg.setAttribute('class', `status-icon status-icon--${s}`);
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('d', d);
  path.setAttribute('fill', 'none');
  path.setAttribute('stroke', 'currentColor');
  path.setAttribute('stroke-width', '1.7');
  path.setAttribute('stroke-linecap', 'round');
  path.setAttribute('stroke-linejoin', 'round');
  svg.appendChild(path);
  return svg;
}

/**
 * Status badge — the single status visual across the site (UI-P1-1).
 * run / release / stage / step all use it: **dot + very pale background + mid-tone text**.
 *
 * Simplified 2026-10: the badge used to hold a StatusIcon (check/cross/spinner). With dozens of
 * badges on screen those icons blur into noise, worse than one 6px dot.
 * The discriminating power of shape is carried on by step rows, stage headers and toasts
 * (one at a time there, easy to read), and the badge still falls back to "success/failed" text.
 *
 * `compact` keeps only the dot without text; `text` overrides the label.
 */
export function StatusBadge(status, { text, compact = false, title } = {}) {
  const s = status || 'pending';
  return h('span', {
    class: `badge badge--${s}${compact ? ' badge--compact' : ''}`,
    title: title || STATUS_TEXT[s] || s,
  },
    h('i.badge__dot', { 'aria-hidden': 'true' }),
    compact ? null : (text || STATUS_TEXT[s] || s));
}

/**
 * Status as a colour, not a word.
 *
 * The ledger has to fit eight stage columns on a 390px phone; a 52px pill that says "Succeeded"
 * spends the width of two more stages to repeat what the colour already says. So the table
 * drops the label and keeps a 12px dot -- the word survives in `title` (hover) and
 * `aria-label` (screen reader), which is where it is actually needed.
 *
 * A 3px halo in the same tint makes the dot read at arm's length without widening the cell:
 * the halo is a shadow, not box space. `skipped` / `pending` stay hollow, so "nothing
 * happened" is distinguishable from "it went fine" even in greyscale.
 */
export function StatusDot(status, { title } = {}) {
  const s = status || 'pending';
  const text = STATUS_TEXT[s] || s;
  return h('span', {
    class: `status-dot is-${s}`,
    title: title || text,
    role: 'img',
    'aria-label': text,
  });
}

/**
 * Component icon: gradient rounded square + the first letter of the component name (app-icon feel).
 *
 * The colour comes from a hash of the name — the same component is always the same colour,
 * so a glance at the card grid locates one by "colour + initial" without reading the title.
 * Hash the name rather than the tags, because tags may be empty or change and the colour would jump.
 */
const COMP_ICON_TONES = ['teal', 'blue', 'indigo', 'purple', 'orange', 'rose', 'gray'];

export function ComponentIcon(comp, { size = 40 } = {}) {
  const name = String((comp && (comp.name || comp.display)) || '?');
  let hash = 0;
  for (let i = 0; i < name.length; i += 1) hash = (hash * 31 + name.charCodeAt(i)) % 100000;
  const tone = COMP_ICON_TONES[hash % COMP_ICON_TONES.length];
  const letter = (name[0] || '?').toUpperCase();
  const el = h('span', {
    class: `comp-icon comp-icon--${tone}`,
    'aria-hidden': 'true',
    title: name,
  }, letter);
  if (size !== 40) {
    el.style.width = `${size}px`;
    el.style.height = `${size}px`;
    el.style.flexBasis = `${size}px`;
    el.style.fontSize = `${Math.round(size * 0.4)}px`;
    el.style.borderRadius = `${Math.round(size * 0.275)}px`;
  }
  return el;
}

/** Legacy compatibility: the `.dot` dot is still used (LiveDot / top bar), while the badge itself uses StatusIcon. */

/** Version badge: component cards and release rows use it to show "current version / next version". */
export function VersionBadge({ label, version, tone = 'brand', hint = '' }) {
  return h('div', { class: `ver-badge ver-badge--${tone}`, title: hint || label || '' },
    h('span.ver-badge__label', label),
    h('span.ver-badge__value', version || '—'));
}

/**
 * Binding tag. `default` (or empty) is not rendered — that means "not set"; drawing it is just noise.
 * Environment is not a dimension of this tool: this chip only distinguishes the several bindings of one component.
 */
export function EnvChip(env) {
  const v = String(env || '').trim();
  if (!v || v === 'default') return null;
  return h('span', { class: 'chip chip--env' }, v);
}

/**
 * Live connection indicator (UI-P0-3). When state.live=false the dot turns grey and the text becomes "disconnected, reconnecting…".
 * Rendered with the initial value from state.live; later changes are written by app.js's global
 * sync over every .js-live element (surviving a DOM swap on repaint).
 */
export function LiveDot({ label = t('Live'), downLabel = t('Disconnected, reconnecting…'), title = '' } = {}) {
  const down = !state.live;
  const dot = h('i', { class: `dot${down ? '' : ' dot--pulse'}` });
  const text = h('span', { dataset: { role: 'live-text' } }, down ? downLabel : label);
  return h('span', {
    class: `live-dot js-live${down ? ' is-down' : ''}`,
    dataset: { label, down: downLabel },
    title: title || (down ? t('Event stream lost. Reconnecting; polling keeps data fresh meanwhile.') : t('Event stream connected. This page updates live.')),
  }, dot, text);
}

/**
 * Page header note bar (UI-P0-1): one desc line always visible; click "what is this?" to expand the concept.
 * New users need no detour to the docs, and it takes no room for everyone else.
 */
export function PageIntro({ desc = '', details = null, open = false, ...rest }) {
  // Passing an unknown prop (e.g. title) used to drop it silently: the page lost a block,
  // the console said nothing, and only a human eye would notice. Throw instead, so smoke tests catch it.
  const unknown = Object.keys(rest);
  if (unknown.length) {
    console.error(`PageIntro got unknown props: ${unknown.join(', ')} (available: desc / details / open)`);
  }
  if (!details) return h('div.page-head__desc', desc);
  const body = h('div.page-intro__body', details);
  body.style.display = open ? '' : 'none';
  const toggle = h('button.page-intro__toggle', {
    type: 'button',
    'aria-expanded': String(!!open),
    onclick: () => {
      const shown = body.style.display !== 'none';
      body.style.display = shown ? 'none' : '';
      toggle.textContent = shown ? t('What\'s this?') : t('Collapse');
      toggle.setAttribute('aria-expanded', String(!shown));
    },
  }, open ? t('Collapse') : t('What\'s this?'));
  return h('div.page-head__desc',
    desc || null, desc ? ' ' : null,
    toggle,
    body);
}

/**
 * Unified time display (UI-P1-4): relative time within 24h, `YYYY-MM-DD HH:mm` for older,
 * `title` always carries the full ISO (works across years and timezones).
 *
 * Previously a column showed `fmtTime` (no year) next to `fmtAgo`, component cards had a third
 * `fmtAgoShort`, three rule sets at once — now there is only this one place.
 */
/**
 * Timestamp: relative while it is fresh ("3m ago"), absolute once it is older.
 *
 * UI-16: whichever one is shown, the tooltip carries the other. The run detail page used to
 * print "1 hour ago" for both start and end — two different moments rendered identically — and an
 * audit row is useless without the wall-clock time.
 */
export function TimeText(iso, { ago = true, prefix = '', fallback = '—' } = {}) {
  if (!iso) return h('span', fallback);
  const ts = new Date(iso).getTime();
  if (isNaN(ts)) return h('span', { title: String(iso) }, String(iso));
  const diff = Date.now() - ts;
  const relative = ago && diff >= 0 && diff < 86400000;
  const text = relative ? fmtAgo(iso) : fmtDateTime(iso);
  return h('span', {
    class: 'time-text',
    title: relative ? `${fmtDateTime(iso)}（${String(iso)}）` : `${fmtAgo(iso)}（${String(iso)}）`,
  }, prefix ? `${prefix}${text}` : text);
}

/**
 * New-user onboarding (UI-P0-1): a three-step relationship diagram, plus a pointer at where the
 * reference workflows live. Purely presentational -- nothing is installed. `examples/` is
 * documentation; the user copies the file they want into their own workflow directory or git
 * repository, which is also how a real project is brought in.
 */
export function WelcomeGuide({ compact = false } = {}) {
  const hint = h('div.welcome__hint',
    t('Copy a workflow from examples/ into this application\'s workflow directory (or your own git repository), then bind it to a component.'));

  const steps = h('div.welcome__steps',
    step('1', t('Components'), t('What you ship: a service or site, with its own version')),
    h('span.welcome__arrow', '→'),
    step('2', t('Pipelines'), t('Steps defined in YAML: build → deploy → verify → release')),
    h('span.welcome__arrow', '→'),
    step('3', t('Runs'), t('Every release creates a run: live logs, artifacts, rerunnable')));

  if (compact) {
    return h('div.welcome.welcome--compact',
      h('div.welcome__title', t('Nothing here yet')),
      steps,
      hint);
  }

  return h('div.welcome',
    h('div.welcome__title', t('Welcome to ClearFlight')),
    h('div.welcome__lead',
      t('No components or pipelines in this application yet. Start with the flow below, then add your first pipeline:')),
    steps,
    hint,
    h('div.welcome__hint',
      t('Afterwards open Components and click any card to start a release; follow its progress on the Releases page.')));
}

function step(no, title, desc) {
  return h('div.welcome__step',
    h('div.welcome__step-no', no),
    h('div.welcome__step-title', title),
    h('div.welcome__step-desc', desc));
}

/* Cards whose value is not a number.
 *
 * `badge`: pass a chip / role tag / status badge and it replaces the value slot entirely (UI-12,
 *   2.5.1). A 24px bold "Admin" sitting where every other card shows 316 reads as a broken number;
 *   the same words at chip size read as what they are -- a state. `text: true` (2.5.0) only made
 *   the text smaller, it was still pretending to be a value.
 * `hint`: string or node (a TimeText, a link).
 */
export function StatCard({ label, value, hint, tone, text = false, badge = null }) {
  const valueSlot = badge
    ? h('div.stat__value--badge', badge)
    : h('div', {
      class: `stat__value${tone ? ` stat__value--${tone}` : ''}${text ? ' stat__value--text' : ''}`,
    },
      text && tone ? h('span.stat__dot') : null,
      String(value));
  return h('div.stat',
    h('div.stat__label', label),
    valueSlot,
    hint ? h('div.stat__hint', hint) : null);
}

/* Empty-state icon: prefer a node passed in (inline SVG); strings still use the old large glyph style.
   A side benefit of UI-P1-1 — the 📦📋🗂 glyphs degrade to tofu boxes in some environments, so replace them one by one. */
export function EmptyState({ icon = 'folder', title = t('No data'), desc = '', action = null }) {
  const name = EMOJI_ALIAS[icon] || icon;
  const glyph = typeof name === 'string' && EMPTY_ICONS[name]
    ? h('span.empty__glyph', { html: EMPTY_ICONS[name] })
    : (icon && typeof icon === 'object' ? icon : h('span.empty__glyph', String(icon)));
  return h('div.empty',
    h('div.empty__icon', glyph),
    h('div.empty__title', title),
    desc ? h('div.empty__desc', desc) : null,
    action);
}

/* 24×24 stroked icons, all currentColor. Keys accept both semantic names and the old emoji,
   so call sites need not all change and no page suddenly goes blank because one was missed. */
const EMPTY_ICONS = {
  folder: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2.5h8a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>',
  list: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M8 6h12M8 12h12M8 18h12"/><path d="M4 6h.01M4 12h.01M4 18h.01"/></svg>',
  package: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 4 7v10l8 4 8-4V7z"/><path d="m4 7 8 4 8-4M12 11v10"/></svg>',
  search: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="6.5"/><path d="m16 16 4.5 4.5"/></svg>',
  key: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="15" r="4"/><path d="m11 12 8-8M17 4h3v3M14.5 6.5 17 9"/></svg>',
  rocket: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M13.5 4c3 0 6.5 3.5 6.5 6.5 0 0-5 6-9.5 8.5l-5-5C8 9.5 10.5 4 13.5 4z"/><circle cx="14.5" cy="9.5" r="1.6"/><path d="M7 15l-3 3 2 2 3-3"/></svg>',
  grid: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/></svg>',
  building: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20V6a2 2 0 0 1 2-2h6a2 2 0 0 1 2 2v14"/><path d="M14 10h4a2 2 0 0 1 2 2v8M3 20h18M7 8h2M7 12h2M7 16h2"/></svg>',
  /* UI-13: these had no matching icon, so they either degraded to emoji (the ruler/clock/rocket glyphs
     become tofu boxes without a colour font) or, worse, drew the name as text ('lock' / 'users' showed
     up as words). */
  lock: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="4.5" y="10" width="15" height="10" rx="2.5"/><path d="M8 10V7.5a4 4 0 0 1 8 0V10"/><path d="M12 14v2.5"/></svg>',
  users: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="8.5" r="3.2"/><path d="M3.5 19c0-3 2.5-5.2 5.5-5.2s5.5 2.2 5.5 5.2"/><path d="M16 5.6a3 3 0 0 1 0 5.8M17.5 13.9c2 .7 3.2 2.4 3.2 4.6"/></svg>',
  clock: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/></svg>',
  ruler: '<svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M15.5 3.5 20.5 8.5 8.5 20.5 3.5 15.5z"/><path d="M8 13l2 2M11 10l2 2M14 7l2 2"/></svg>',
};

/* Common emoji → semantic name (lets old call sites upgrade automatically) */
const EMOJI_ALIAS = {
  '🧩': 'grid', '🏢': 'building', '📋': 'list', '📦': 'package',
  '🔑': 'key', '🚀': 'rocket', '🧾': 'list', '🧠': 'search',
  '🔒': 'lock', '🕒': 'clock', '📐': 'ruler',
};

export function SkeletonRows(n = 4) {
  return h('div.stack',
    ...Array.from({ length: n }, () => h('div.skeleton.skeleton--block')));
}

/**
 * Shell-level placeholder shown the moment a route is entered (UI-04).
 *
 * The page module is imported lazily and then fetches its data, so between the click and the
 * first paint there used to be an empty `main` for 1–4s (8s on a cold cache): the user sees the
 * sidebar change colour and nothing else, and concludes the click did not register.
 * This keeps the page head's space reserved and draws three table-ish rows, so the transition
 * reads as "loading" instead of "broken".
 */
/* Placeholder shown the moment a route is entered (UI-04), shaped like what is coming (N3).
 *
 * 2.5.0 drew one tall grey rectangle plus five full-width bars. It killed the white flash but told
 * the user nothing: a bar that becomes a table is indistinguishable from a bar that becomes a chart.
 * Drawing the *structure* -- a stat strip and a table with columns, or a grid of cards -- makes the
 * wait legible ("a table is loading") and, more useful, makes the arrival calm: the blocks are
 * already where the content lands, so nothing jumps.
 */
export function PageSkeleton({ shape = 'table' } = {}) {
  const head = h('div.page-skeleton__head',
    h('div.skeleton.skeleton--title'),
    h('div.skeleton', { style: { height: '12px', width: '46%' } }));

  const stats = h('div.page-skeleton__stats',
    ...Array.from({ length: 4 }, () => h('div.skeleton.page-skeleton__stat')));

  const table = h('div.page-skeleton__table', { 'aria-hidden': 'true' },
    h('div.page-skeleton__row.page-skeleton__row--head',
      ...COLUMN_WIDTHS.map((w) => h('div.skeleton.page-skeleton__cell', { style: { flexBasis: w } }))),
    ...Array.from({ length: 6 }, () => h('div.page-skeleton__row',
      ...COLUMN_WIDTHS.map((w) => h('div.skeleton.page-skeleton__cell', { style: { flexBasis: w } })))));

  const cards = h('div.page-skeleton__cards', { 'aria-hidden': 'true' },
    ...Array.from({ length: 6 }, () => h('div.page-skeleton__card',
      h('div.skeleton', { style: { height: '14px', width: '40%' } }),
      h('div.skeleton', { style: { height: '10px', width: '78%', marginTop: '10px' } }),
      h('div.skeleton', { style: { height: '10px', width: '62%', marginTop: '6px' } }))));

  return h('div.page-skeleton', { 'aria-busy': 'true' }, head, stats, shape === 'cards' ? cards : table);
}

// Column widths of the table skeleton, as flex bases: a plausible table (name / state / actor /
// time) rather than four identical bars, which would read as a progress indicator.
const COLUMN_WIDTHS = ['26%', '16%', '34%', '12%'];

export function ErrorAlert(err, { onRetry } = {}) {
  const msg = err && err.message ? err.message : String(err || t('Unknown error'));
  // data-kind is language-independent: tests and tooling match on it instead of the
  // localized "Error:" label, which disappears the moment the UI language changes.
  return h('div.alert', { role: 'alert', 'data-kind': 'error' },
    h('div.grow', h('strong', t('Error:')), ' ', msg),
    onRetry ? h('div.alert__actions', h('button.btn.btn--sm', { onclick: onRetry }, t('Retry'))) : null);
}

/* ---------------------------------------------------------------- Toast */

let toastHost = null;

/* Global overlays (toast / modal) hang off document.body, while app.js's buildShell()
   rebuilds the shell with mount(document.body, …), which clears and re-inserts —
   so the host created by initToasts() in bootstrap() was wiped out, and every later toast
   hung on a detached node and vanished silently (no error, nothing shown).
   Now the host is rebuilt only when detached, which fixes the ordering problem by itself. */
function ensureHost(current, className) {
  if (current && current.isConnected) return current;
  const el = h(`div.${className}`);
  document.body.appendChild(el);
  return el;
}

export function initToasts() {
  toastHost = ensureHost(toastHost, 'toasts');
  toastHost.setAttribute('role', 'status');
  toastHost.setAttribute('aria-live', 'polite');
}

/* toast icon: the same inline SVG set as the status badges (UI-P1-1), no more emoji. */
const TOAST_STATUS = { success: 'success', error: 'failed', warn: 'manual', info: 'pending' };

export function toast(message, { title = '', kind = 'info', timeout = 4200 } = {}) {
  if (!toastHost || !toastHost.isConnected) initToasts();
  const node = h('div', { class: `toast toast--${kind}`, role: 'alert' },
    h('div.toast__icon', StatusIcon(TOAST_STATUS[kind] || 'pending', { size: 14 })),
    h('div.grow',
      title ? h('div.toast__title', title) : null,
      h('div.toast__desc', message)),
    h('button.toast__close', { 'aria-label': t('Close'), onclick: () => dismiss() }, '×'));

  const dismiss = () => {
    node.classList.add('is-out');
    setTimeout(() => node.remove(), 200);
  };
  toastHost.appendChild(node);
  if (timeout) setTimeout(dismiss, timeout);
  return dismiss;
}

/* ---------------------------------------------------------------- Modal */

let modalHost = null;

function host() {
  if (!modalHost || !modalHost.isConnected) {
    modalHost = h('div', { style: { display: 'contents' } });
    document.body.appendChild(modalHost);
  }
  return modalHost;
}

/**
 * Modal. UI-P1-3: if an action's onClick returns a Promise (async function), while it runs:
 *   · that button goes into loading (spinner + "…" label);
 *   · all action buttons and the × are disabled and overlay clicks / ESC do nothing — no double submit;
 *   · on failure the button is re-enabled, the modal stays and the error appears at the bottom (no silent toast).
 * A single action may set busyLabel for its loading text; otherwise "original label…" is used.
 */
export function Modal({ title, body, actions = [], onClose, width }) {
  let busy = false;
  const buttons = [];
  const errBox = h('div.modal__error', { role: 'alert', style: { display: 'none' } });
  const closeBtn = h('button.modal__close', { 'aria-label': t('Close') }, '×');

  /** Really remove the modal; while a request is in flight only user gestures (ESC / overlay / ×) are blocked, code calls still work. */
  const close = () => {
    root.remove();
    onClose && onClose();
    document.removeEventListener('keydown', onKey);
  };
  const dismiss = () => { if (!busy) close(); };
  const onKey = (e) => { if (e.key === 'Escape') dismiss(); };
  closeBtn.addEventListener('click', dismiss);

  const setBusy = (on, active) => {
    busy = on;
    buttons.forEach((b) => { b.disabled = on; });
    closeBtn.disabled = on;
    if (active) {
      active.classList.toggle('is-loading', on);
      active.textContent = on
        ? (active.dataset.busyLabel || `${active.dataset.label}…`)
        : active.dataset.label;
    }
  };
  const showError = (msg) => {
    errBox.textContent = msg || t('Action failed');
    errBox.style.display = '';
  };

  const foot = actions.length
    ? h('div.modal__foot',
        ...actions.map((a) => {
          const btn = h('button', {
            class: `btn ${a.kind ? `btn--${a.kind}` : ''}`,
            dataset: { label: a.label, busyLabel: a.busyLabel || '' },
          }, a.label);
          btn.addEventListener('click', () => {
            if (busy || !a.onClick) return;
            errBox.style.display = 'none';
            let out;
            try {
              out = a.onClick({ close, setBusy, showError });
            } catch (e) {
              showError(e && e.message);
              return;
            }
            // Only a returned Promise enters the loading state; synchronous buttons behave as before
            if (!out || typeof out.then !== 'function') return;
            setBusy(true, btn);
            Promise.resolve(out).then(
              () => { if (root.isConnected) setBusy(false, btn); },
              (e) => {
                if (!root.isConnected) return;   // already closed: the caller's toast owns the error
                setBusy(false, btn);
                showError((e && e.message) || t('Action failed'));
              });
          });
          buttons.push(btn);
          return btn;
        }))
    : null;

  const root = h('div.modal-backdrop', {
    onclick: (e) => { if (e.target === root) dismiss(); },
  },
    h('div', { class: 'modal', role: 'dialog', 'aria-modal': 'true', style: width ? { width } : null },
      h('div.modal__head', h('div.modal__title', title), closeBtn),
      h('div.modal__body', ...(Array.isArray(body) ? body : [body]), errBox),
      foot));

  document.addEventListener('keydown', onKey);
  host().appendChild(root);
  const first = root.querySelector('input, textarea, select, button.btn--primary');
  // Focus once, but never take the caret back: the timer exists because the node may not be
  // focusable until it is in the document, and by the time it fires the reader may already have
  // moved to the second field -- stealing focus there types into the wrong box.
  if (first) setTimeout(() => {
    if (root.isConnected && !root.contains(document.activeElement)) first.focus();
  }, 30);
  return { close, root, setBusy, showError };
}

/**
 * Confirm dialog. With onConfirm it takes the "double-submit guard + in-dialog error" path:
 * onConfirm resolves → resolve(true) and close; throws → the dialog stays, shows the error, and can be retried or cancelled.
 * Without onConfirm the old behaviour is kept (a click resolves(true)).
 */
export function confirmDialog({ title, message, confirmLabel = t('OK'), kind = 'danger', onConfirm, busyLabel }) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { if (!done) { done = true; resolve(v); } };
    const modal = Modal({
      title,
      body: h('div', { style: { fontSize: '14px', lineHeight: '1.6' } }, message),
      actions: [
        { label: t('Cancel'), onClick: ({ close }) => { finish(false); close(); } },
        {
          label: confirmLabel, kind, busyLabel,
          onClick: onConfirm
            ? async ({ close }) => { await onConfirm(); finish(true); close(); }
            : ({ close }) => { finish(true); close(); },
        },
      ],
      onClose: () => finish(false),
    });
    return modal;
  });
}

/* ---------------------------------------------------------------- run rows */

/** Human-readable actor source. An empty source (old run / identity not recorded) gets no explanation. */
const ACTOR_SOURCE_TEXT = {
  get session() { return t('Signed-in user'); },
  get token() { return t('Ops token'); },
  get anonymous() { return t('Anonymous (zero-config)'); },
  get client() { return t('API client'); },
  get cli() { return t('Command line'); },
  get schedule() { return t('Scheduled tasks'); },
};

/** Text for the "👤 alice" tooltip: who started it + where the identity came from. */
export function actorTitle(run) {
  const src = (run && ACTOR_SOURCE_TEXT[run.actor_source]) || '';
  return src ? `${t('Started by')} · ${src}` : t('Started by');
}

export const ACTOR_SVG = '<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor"'
  + ' stroke-width="1.5" stroke-linecap="round"><circle cx="8" cy="5.4" r="2.5"/>'
  + '<path d="M3 13.2c.7-2.4 2.7-3.8 5-3.8s4.3 1.4 5 3.8"/></svg>';

/* UI-11 (2.5.1): the run verdict is stored as an English sentence by the engine (it also lands in
 * the API, notification payloads and the audit trail, so it stays English there). The UI is the
 * only place that knows the reader's language, so translate the *generic* verdicts here and pass
 * everything else through untouched -- a failure message carries the failing command's own output,
 * which no dictionary can translate and should not be summarised away.
 *
 * Exact match, not prefix: the engine writes these five strings verbatim (clearflight/engine.py).
 */
const VERDICTS = {
  'All stages succeeded': 'All stages succeeded',
  'Some stage failed': 'Some stage failed',
  'Run canceled': 'Run canceled',
  'Rerun canceled': 'Rerun canceled',
  'Rerun finished, all stages succeeded': 'Rerun finished, all stages succeeded',
  'on_failure stage: only runs on failure': 'on_failure stage: only runs on failure',
  'on_failure stage: the rerun did not fail': 'on_failure stage: the rerun did not fail',
  'on_failure stage not executed': 'on_failure stage not executed',
  'Canceled': 'Canceled',
  'System restart, run canceled': 'System restart, run canceled',
  'Waiting for manual input submission (step declares inputs)': 'Waiting for manual input submission (step declares inputs)',
};

// Templates the engine builds with a number in them; capture the numbers instead of the sentence
const VERDICT_PATTERNS = [
  [/^Run timed out \(workflow timeout=(\d+)s\)/, 'Run timed out (workflow timeout={p0}s)', ['p0']],
  [/^rerun (\d+)\/(\d+) steps ok$/, 'Rerun: {p0}/{p1} steps ok', ['p0', 'p1']],
  [/^(\d+)\/(\d+) steps ok$/, '{p0}/{p1} steps ok', ['p0', 'p1']],
  [/^Approval gate timed out after (\d+)s/, 'Approval gate timed out after {p0}s without a response', ['p0']],
];

/** Localise a run / stage / step message, or hand it back unchanged.
 *
 * Only the engine's own bookkeeping sentences are translated. A failure message carries the
 * failing command's output -- no dictionary can or should touch that. */
export function runMessage(message) {
  if (!message) return '';
  const known = VERDICTS[message];
  if (known) return t(known);
  for (const [re, key, names] of VERDICT_PATTERNS) {
    const m = re.exec(message);
    if (m) return t(key, Object.fromEntries(names.map((n, i) => [n, m[i + 1]])));
  }
  return message;
}

/** Shared content of a run list item: status, progress bar, manual hint (used by RunItem and updateRunItem). */
function runItemParts(run) {
  const prog = run.progress || {};
  const total = prog.total || 0;
  const done = prog.done || 0;
  const pct = total ? Math.round((done / total) * 100) : 0;
  return [
    StatusBadge(run.status),
    h('div.run-item__main',
      h('div.run-item__title',
        h('span.nowrap', run.workflow || t('(unnamed)')),
        run.backend ? h('span.chip', `backend: ${run.backend}`) : null,
        run.manual_waiting ? h('span.chip.chip--warn', StatusIcon('manual', { size: 11 }), t('Awaiting manual trigger')) : null),
      h('div.run-item__meta',
        h('span', run.id),
        // Actor (m0019): hide the field when empty (old runs / data predating schedules)
        // UI-13: the 👤 glyph is missing from the fonts on Linux/Windows servers and rendered as
        // a tofu box; a 12px inline SVG has no font dependency.
        run.actor
          ? h('span.nowrap.run-actor', { title: actorTitle(run) },
              h('span.run-actor__icon', { html: ACTOR_SVG }), run.actor)
          : null,
        // UI-P1-4: "start HH:mm:ss" and "N minutes ago" used to sit side by side with two rule sets; merged into one
        TimeText(run.created_at, { prefix: t('Started ') }),
        run.message ? h('span.nowrap', { style: { maxWidth: '340px' } }, runMessage(run.message)) : null),
      h('div.run-item__meta',
        h('div.stage-dots', { title: t('Stage status') },
          ...(run.stages || []).map((s) => h('i', {
            class: `stage-dot is-${s.status}`, title: `${s.display || s.name}: ${STATUS_TEXT[s.status] || s.status}`,
          })))),
      total
        ? h('div.run-progress', { style: { marginTop: '6px' } },
          h('div.run-progress__bar', h('div.run-progress__fill', { style: { width: `${pct}%` } })),
          h('div.run-progress__label', `${done}/${total}`))
        : null),
    h('div.run-item__side',
      h('div', { class: 'mono subtle' }, fmtDuration(run.duration_ms)),
      h('span', { class: 'subtle' }, '›')),
  ];
}

export function RunItem(run) {
  return h('a', {
    class: `run-item is-${run.status}`,
    href: `#/runs/${run.id}`,
    'data-key': run.id,
  }, ...runItemParts(run));
}

export function updateRunItem(node, run) {
  node.className = `run-item is-${run.status}`;
  node.href = `#/runs/${run.id}`;
  clear(node);
  for (const child of runItemParts(run)) node.appendChild(child);
}

/* ---------------------------------------------------------------- release table row */

/* Stage order of the standard release flow lives in the backend now (m0003): the ledger's
   columns are configured per application and must not depend on the current page. Only the
   localized name of a built-in stage is still needed here. */
const STAGE_LABEL = {
  get build() { return t('Build'); },
  get deployment() { return t('Deploy'); },
  get test() { return t('Verify'); },
  get release() { return t('Release'); },
  get 'post-release'() { return t('Post-release'); },
};

/** Localized name of a built-in stage; empty string for a custom one. */
export function stageLabel(name) {
  return STAGE_LABEL[name] || '';
}

/* Field-level RAG. The verdict belongs to each field, not to the stage: a stage can exit 0
   while one of its checks is red, and "which check" is the whole point of the dots. */
const RAG_TEXT = {
  get green() { return t('Normal'); },
  get amber() { return t('Needs attention'); },
  get red() { return t('Abnormal'); },
};

/** One dot. A field without a verdict still renders (hollow) so positions line up row to row.

    The native tooltip is the only way to read a dot without opening the run, so it carries the
    field's value too ("Replicas: 3/6 ready · needs attention"). It is the nearest thing to `alt` an empty <i>
    can have: `alt` only exists on <img>, `title` shows on hover and `aria-label` reads out. */
export function RagDot(field) {
  const st = field.status || '';
  const label = field.label || field.key || '';
  const text = RAG_TEXT[st] || t('Not reported');
  const value = String(field.value || '');
  const name = value ? `${label}：${value}` : label;
  const tip = name ? `${name} · ${text}` : text;
  return h('i', {
    class: `rag-dot is-${st || 'none'}`,
    title: tip,
    role: 'img',
    'aria-label': tip,
  });
}

/** The report block inside an expanded stage: summary line + one row per field. */
function StageReport(report) {
  const fields = (report && report.fields) || [];
  if (!fields.length) return null;
  const rows = fields.map((f) => h('div.stage-report__row',
    h('span.stage-report__dot', RagDot(f)),
    h('span.stage-report__label', f.label || f.key || ''),
    h('span', { class: `stage-report__value${f.format === 'code' ? ' mono' : ''}` },
      f.format === 'link' && /^https?:\/\//i.test(String(f.value || ''))
        ? h('a', { href: f.value, target: '_blank', rel: 'noreferrer noopener' }, f.value)
        : String(f.value ?? ''))));
  return h('div.stage-report',
    report.summary ? h('div.stage-report__summary', report.summary) : null,
    h('div.stage-report__rows', ...rows));
}

/** One stage cell: status dot, then one dot per report field; — when absent.

    No per-stage duration here: the ledger already has a "total duration" column at the end, and
    repeating five to eight of them across the row pushed every stage column wider than its
    dots needed. The dot itself is bigger in this table (see `.stage-cell .status-dot`) because
    a row here is scanned horizontally, one stage at a time. */
export function StageCell(stage, rel) {
  if (!stage) {
    return h('td.stage-cell', { title: rel && rel.run_id ? t('This workflow has no such stage') : '' },
      h('span.stage-cell__none', '—'));
  }
  const text = STATUS_TEXT[stage.status] || stage.status;
  const name = stage.display || stage.name;
  const lights = (stage.report && stage.report.lights) || [];
  return h('td.stage-cell', { title: `${name}：${text}` },
    StatusDot(stage.status, { title: `${name}：${text}` }),
    lights.length
      ? h('span.rag-dots', ...lights.map((f) => RagDot(f)))
      : null);
}

/** Parse the label input: commas (both widths), spaces, and a leading `#` are all accepted. */
export function parseLabels(text) {
  const seen = new Set();
  const out = [];
  for (const piece of String(text || '').split(/[,，\s]+/)) {
    const label = piece.trim().replace(/^#+/, '').trim();
    if (!label) continue;
    const key = label.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(label);
  }
  return out;
}

export function ReleaseRow(rel, { columns = [], onCancel, selected, onSelect } = {}) {
  const running = ['running', 'pending', 'waiting'].includes(rel.status);
  const byName = new Map((rel.stages || []).map((s) => [s.name, s]));
  const href = rel.run_id ? `#/runs/${rel.run_id}` : null;
  const labels = rel.tags || [];
  // Checkbox lives inside the status cell: it keeps the two sticky columns (status / component)
  // exactly where they are, and the ledger is already wide enough without a 38px extra column.
  const pickable = typeof onSelect === 'function';
  return h('tr', { class: `rel-row is-${rel.status}${selected ? ' is-selected' : ''}`, 'data-key': rel.id },
    // One cell of its own (not folded into the status cell): the header has a checkbox column,
    // and a row that is one cell short shifts every value under the wrong heading.
    h('td.rel-col-check',
      pickable
        ? h('input.comp-check', {
          type: 'checkbox',
          checked: !!selected,
          'aria-label': t('Select {p0}', { p0: `${rel.component} ${rel.version}`.trim() }),
          onchange: (e) => onSelect(rel, e.target.checked),
        })
        : null),
    h('td.rel-row__status', StatusDot(rel.status)),
    h('td',
      href
        ? h('a.rel-row__title', { href, title: t('View run details') }, rel.component || t('(unnamed component)'))
        : h('span.rel-row__title', rel.component || t('(unnamed component)')),
      h('div.rel-row__sub',
        h('span.mono', rel.version || '—'),
        rel.created_by ? h('span', `by ${rel.created_by}`) : null,
        // Labels sit next to the version instead of in a column of their own: they are a note
        // about this release, not a dimension of it, and the ledger already has eight stages.
        labels.length
          ? h('span.rel-row__tags', { title: labels.map((x) => `#${x}`).join(' ') },
            ...labels.slice(0, 3).map((tag) => h('span.chip', `#${tag}`)),
            labels.length > 3
              ? h('span.chip.chip--muted', `+${labels.length - 3}`)
              : null)
          : null)),
    // Do not render env: the release ledger has no "environment" column — environment is not a dimension of the tool,
    // where it deploys is defined by the workflow (env on a component binding only labels multiple bindings).
    h('td', rel.workflow ? h('span.chip', { title: rel.workflow_path || rel.workflow }, rel.workflow) : '—'),
    ...columns.map((c) => StageCell(byName.get(c.name), rel)),
    h('td.num', fmtDuration(rel.duration_ms)),
    h('td.rel-row__ops',
      h('a.btn.btn--sm', { href: href || '#/', title: rel.run_id ? t('View run details') : t('Run record has been cleaned up') },
        rel.run_id ? t('Details') : t('No run')),
      // No "delete": the release ledger is an audit record, so a running one can only be cancelled, never deleted.
      // To reclaim disk, tighten the retention policy on the Operations page; there is no per-row delete.
      running && onCancel
        ? h('button.btn.btn--sm.btn--danger', { onclick: () => onCancel(rel) }, t('Cancel'))
        : null));
}

export function updateReleaseRow(node, rel, opts) {
  const fresh = ReleaseRow(rel, opts);
  node.className = fresh.className;
  clear(node);
  while (fresh.firstChild) node.appendChild(fresh.firstChild);
}

/* ---------------------------------------------------------------- Stage */

/* Only steps in a terminal state can be rerun: no button while pending / running, to avoid fighting the running engine */
const RERUNABLE = new Set(['success', 'failed', 'skipped', 'canceled']);

/* A step / stage can be collapsed or expanded by the reader, and the page is redrawn whenever the run
   moves on (a step event, the four-second poll). Keeping that state in the component instance meant every
   redraw threw it away: a step the reader had just opened snapped shut again, and an auto-opened one
   reopened — the page visibly jumping while a run was being watched. So the caller may hand in a
   `openState` map ({ get(key), set(key, value) } — a plain Map does) and the component remembers there.
   `undefined` means "the reader has not decided", and the status default applies. */
const rememberedOpen = (openState, key) => (
  openState && typeof openState.get === 'function' ? openState.get(key) : undefined);

const rememberOpen = (openState, key, value) => {
  if (openState && typeof openState.set === 'function') openState.set(key, value);
};

const isWaiting = (status) => status === 'waiting' || status === 'manual';

export function StepRow(step, {
  onPreview, onRerun, onTrigger, onInputs, inputSpecOf, liveLogs, stageName, onDownload, openState = null,
} = {}) {
  // running / waiting for a trigger / failed / cancelled expand by default (no extra click when debugging);
  // success / skipped collapse (normal state, keeps the overview compact).
  const decided = rememberedOpen(openState, `step:${step.id}`);
  const open = { value: decided === undefined
    ? ['running', 'waiting', 'manual', 'failed', 'canceled'].includes(step.status)
    : decided };
  // A panel that opened in front of the reader stays open until they close it: a step that finishes
  // used to snap its output shut on its own, moving everything below it while it was being read.
  if (decided === undefined && open.value) rememberOpen(openState, `step:${step.id}`, true);
  const out = h('div');
  const canRerun = typeof onRerun === 'function' && RERUNABLE.has(step.status);
  // A step with inputs: the form replaces the "trigger" button (triggering without values is rejected by the server)
  const inputSpec = typeof inputSpecOf === 'function' ? inputSpecOf(step) : null;
  const hasInputs = Array.isArray(inputSpec) && inputSpec.length > 0;
  const awaitingInputs = hasInputs && isWaiting(step.status);
  const canTrigger = typeof onTrigger === 'function' && isWaiting(step.status) && !hasInputs;
  const node = h('div.step', {
    'data-key': step.id,
    'data-stage': stageName || '',
    'data-step': step.name,
    class: `step${step.status === 'running' ? ' is-running' : ''}`
      + `${isWaiting(step.status) ? ' is-manual' : ''}${open.value ? ' is-open' : ''}`,
  },
    h('div.step__icon', StatusIcon(step.status, { size: 14 })),
    // UI-P2-9: this used to be a div + click listener — no pointer cursor, not tabbable, no Enter/Space.
    // Now a real <button>, so keyboard and screen readers can expand/collapse; the caret gives a visible affordance.
    h('button.step__toggle', {
      type: 'button',
      'aria-expanded': String(open.value),
      title: open.value ? t('Collapse step output') : t('Expand step output'),
      onclick: () => toggle(),
    },
      h('span.step__caret', '›'),
      h('span.step__toggle-text',
        h('span.step__name', step.name),
        h('span.step__module', step.module || ''))),
    h('div.step__meta', fmtDuration(step.duration_ms)),
    step.attempt > 1 ? h('span.chip', t('Attempt {p0}', { p0: step.attempt })) : null,
    // Roles required by the gate: say "who to ask for approval" up front instead of letting people hit a 403
    (step.roles && step.roles.length)
      ? h('span.chip.chip--warn', { title: t('Only people holding these roles can approve') },
        t('Requires {p0}', { p0: step.roles.join(' / ') }))
      : null,
    canRerun
      ? h('button.btn.btn--ghost.btn--sm', {
        title: t('Rerun this step and reset the downstream steps that depend on it'),
        onclick: (e) => { e.stopPropagation(); onRerun(step); },
      }, t('Rerun'))
      : null,
    canTrigger
      ? h('button.btn.btn--primary.btn--sm', {
        title: t('Trigger this step manually (releases the trigger=manual gate)'),
        onclick: (e) => { e.stopPropagation(); onTrigger(step); },
      }, StatusIcon('running', { size: 10 }), t('Trigger'))
      : null,
    StatusBadge(step.status));

  // A running step: the live console is a grid child of .step itself (always visible; CSS spans it across columns)
  const isLive = step.status === 'running' && typeof liveLogs === 'function';
  if (isLive) {
    const pre = h('pre.step__live',
      h('div.step__live-head', h('span.step__live-dot'), t('Live output')));
    for (const l of (liveLogs(stageName, step.name) || [])) pre.appendChild(liveLine(l));
    node.appendChild(pre);
  }

  const render = () => {
    clear(out);
    if (open.value) {
      // A gate waiting for input: put the form at the very top — it is the only action available right now
      if (hasInputs && typeof onInputs === 'function') {
        out.appendChild(h('div.step__form',
          h('div.step__form-title',
            awaitingInputs ? t('This step needs input to continue') : t('Step input')),
          StepInputForm({
            stage: stageName || '',
            step: step.name,
            spec: inputSpec,
            values: step.input_values || {},
            onSubmit: (vals) => onInputs(step, vals),
            disabled: !awaitingInputs,
          })));
      }
      if (step.stdout || step.stderr) {
        out.appendChild(h('pre.step__out',
          step.stdout ? h('span.step__out-label', 'stdout') : null,
          step.stdout || '',
          step.stderr ? h('span.step__out-label', { style: { marginTop: '8px' } }, 'stderr') : null,
          step.stderr || ''));
      }
      if (step.message) out.appendChild(h('div.step__meta.mt-2', step.message));
      if ((step.artifacts || []).length) {
        out.appendChild(h('div.step__art', ...step.artifacts.map((a) => ArtifactChip(a, onPreview, onDownload))));
      }
      if (!out.childNodes.length) out.appendChild(h('div.step__meta', t('(no output)')));
    }
    node.after(out);
  };
  const toggle = () => {
    open.value = !open.value;
    rememberOpen(openState, `step:${step.id}`, open.value);
    const btn = node.querySelector('.step__toggle');
    if (btn) {
      btn.setAttribute('aria-expanded', String(open.value));
      btn.title = open.value ? t('Collapse step output') : t('Expand step output');
    }
    node.classList.toggle('is-open', open.value);   // visual feedback: the caret rotates
    render();
  };
  if (open.value) render(); // a running step expands automatically and renders its live console
  return [node, out];
}

/** Live log line (shared by run-detail's incremental patch and StepRow's initial fill). */
export function liveLine(l) {
  return h('div', { class: `step__live-line step__live-line--${l.level || 'info'}` }, l.message || '');
}

/* ---------------------------------------------------------------- manual input form */

/**
 * Manual input gate form: render controls from step.inputs' field spec; submitting lets the step proceed.
 *
 * spec comes from GET /runs/{id}/steps/{stage}/{step}/inputs (the server already supplies initial values).
 * onSubmit(values) returns a Promise; server validation failures throw ApiError whose
 * details.errors is {field: reason}; each field is marked red and the first one is toasted.
 */
export function StepInputForm({ stage, step, spec = [], values = {}, onSubmit, disabled = false }) {
  const fields = Array.isArray(spec) ? spec : [];
  const inputs = new Map();      // key -> control element (for reading values)
  const errSlots = new Map();    // key -> error text container
  const form = h('form.step-input', { onsubmit: (e) => e.preventDefault() });

  const setError = (key, msg) => {
    const slot = errSlots.get(key);
    if (slot) slot.textContent = msg || '';
    const el = inputs.get(key);
    if (el) el.classList.toggle('is-invalid', !!msg);
  };
  const clearErrors = () => { for (const key of errSlots.keys()) setError(key, ''); };

  const valueOf = (key) => {
    const el = inputs.get(key);
    if (!el) return undefined;
    if (el.type === 'checkbox') return el.checked;
    return el.value;
  };

  const collect = () => {
    const out = {};
    for (const f of fields) out[f.key] = valueOf(f.key);
    return out;
  };

  for (const f of fields) {
    const initial = values && Object.prototype.hasOwnProperty.call(values, f.key)
      ? values[f.key]
      : (f.value !== undefined ? f.value : f.default);
    let control;
    if (f.type === 'bool') {
      control = h('input', { type: 'checkbox', class: 'input', id: `inp-${f.key}` });
      control.checked = initial === true || initial === 'true' || initial === 1;
    } else if (f.type === 'choice') {
      control = h('select', { class: 'select', id: `inp-${f.key}` },
        ...(f.choices || []).map((c) => {
          const opt = h('option', { value: c }, c);
          if (String(initial) === String(c)) opt.selected = true;
          return opt;
        }));
    } else {
      control = h('input', {
        class: 'input',
        id: `inp-${f.key}`,
        type: f.type === 'number' ? 'number' : 'text',
        placeholder: f.placeholder || '',
      });
      if (f.type === 'number') {
        if (initial !== undefined && initial !== null && initial !== '') {
          control.value = String(initial);
        }
      } else if (initial !== undefined && initial !== null) {
        control.value = String(initial);
      }
      if (f.pattern) control.setAttribute('pattern', f.pattern);
    }
    inputs.set(f.key, control);

    const errSlot = h('div.field__error');
    errSlots.set(f.key, errSlot);

    form.appendChild(h('div.field',
      h('label.field__label', { for: `inp-${f.key}` },
        f.label || f.key,
        f.required ? h('span.field__req', '*') : null,
        // The step author's help text, behind the "?" instead of under the control
        FieldHint(f.help || (f.type === 'bool' ? t('Check to set true') : ''))),
      f.type === 'bool' ? h('div.field__inline', control) : control,
      errSlot));
  }

  const submit = h('button.btn.btn--primary', { type: 'submit' }, t('Submit and continue'));
  const reset = h('button.btn.btn--ghost', {
    type: 'button',
    onclick: () => {
      clearErrors();
      // Prefer restoring the values the server gave, then fall back to the field default
      for (const f of fields) {
        const el = inputs.get(f.key);
        if (!el) continue;
        const hasSubmitted = values && Object.prototype.hasOwnProperty.call(values, f.key);
        const init = hasSubmitted ? values[f.key] : (f.value !== undefined ? f.value : f.default);
        if (el.type === 'checkbox') el.checked = init === true;
        else el.value = init === undefined || init === null ? '' : String(init);
      }
    },
  }, t('Reset'));

  if (disabled) {
    submit.disabled = true;
    submit.title = t('This step is not awaiting input');
    reset.disabled = true;
  }

  form.appendChild(h('div.step-input__actions',
    h('div.subtle.step-input__hint', `${stage} / ${step}`),
    reset, submit));

  // Submission goes through a single entry point, doSubmit: a re-entrancy guard stops a direct listener and
  // the root-node delegate from both firing. A common mobile race: the page repaints between touchstart and
  // click, the button becomes a detached node and the tap is lost — run-detail delegates on the root (form.__submit).
  let submitting = false;
  const doSubmit = async () => {
    if (submitting || disabled) return;
    submitting = true;
    clearErrors();
    submit.disabled = true;
    submit.textContent = t('Submitting…');
    submit.classList.add('is-loading');   // UI-P1-3: loading visuals consistent with other async buttons
    try {
      await onSubmit(collect());
    } catch (err) {
      const errs = (err && err.details && err.details.errors) || {};
      const keys = Object.keys(errs);
      if (keys.length) {
        for (const k of keys) setError(k, errs[k]);
        toast(`${errs[keys[0]]}（${keys[0]}）`, { title: t('Input validation failed'), kind: 'error' });
      } else {
        toast((err && err.message) || t('Submit failed'), { kind: 'error' });
      }
    } finally {
      submitting = false;
      submit.disabled = disabled;
      submit.classList.remove('is-loading');
      submit.textContent = t('Submit and continue');
    }
  };
  form.__submit = doSubmit;

  form.addEventListener('submit', (e) => { e.preventDefault(); doSubmit(); });
  submit.addEventListener('click', (e) => { e.preventDefault(); doSubmit(); });

  return form;
}

export function ArtifactChip(a, onPreview, onDownload) {
  const canPreview = a.kind === 'text';
  const url = typeof onDownload === 'function' ? onDownload(a) : null;
  return h('span.chip',
    h('span', a.name),
    h('span.subtle', fmtBytes(a.size)),
    canPreview && onPreview
      ? h('a', { href: 'javascript:void 0', onclick: () => onPreview(a) }, t('Preview'))
      : null,
    url
      ? h('a', { href: url, target: '_blank', rel: 'noopener', title: t('Download') }, t('Download'))
      : null);
}

export function StageCard(stage, { onPreview, onRerun, onTrigger, openByDefault = false, liveLogs, onDownload,
  onInputs, inputSpecOf, openState = null } = {}) {
  const key = stage.id;
  const decided = rememberedOpen(openState, `stage:${key}`);
  const isOpen = {
    value: decided === undefined ? (openByDefault || stage.status === 'failed' || stage.status === 'running') : decided,
  };
  // Same rule as a step: an open stage no longer collapses when its last step succeeds.
  if (decided === undefined && isOpen.value) rememberOpen(openState, `stage:${key}`, true);
  const body = h('div.stage__body');
  const card = h('div', { class: `stage is-${stage.status}${isOpen.value ? ' is-open' : ''}`, 'data-key': key },
    h('button.stage__head', {
      type: 'button',
      'aria-expanded': String(isOpen.value),
      onclick: () => {
        isOpen.value = !isOpen.value;
        rememberOpen(openState, `stage:${key}`, isOpen.value);
        card.classList.toggle('is-open', isOpen.value);
        card.querySelector('.stage__head').setAttribute('aria-expanded', String(isOpen.value));
        render();
      },
    },
      h('span.stage__caret', '›'),
      StageBadge(stage.status),
      h('span.stage__name', stage.display || stage.name),
      h('span.stage__display', stage.name !== stage.display ? stage.name : ''),
      h('span.stage__meta',
        h('span', t('{p0}/{p1} steps', {
          p0: (stage.steps || []).filter((s) => s.status === 'success').length,
          p1: (stage.steps || []).length,
        })),
        h('span', fmtDuration(stage.duration_ms)),
        stage.report && stage.report.summary
          ? h('span.nowrap.stage__summary', { style: { maxWidth: '320px' }, title: stage.report.summary },
            stage.report.summary)
          : null,
        stage.message ? h('span.nowrap', { style: { maxWidth: '260px' } }, runMessage(stage.message)) : null)));

  function render() {
    clear(body);
    if (!isOpen.value) { body.remove(); return; }
    card.appendChild(body);
    const report = StageReport(stage.report);
    if (report) body.appendChild(report);
    const list = h('div.step-list');
    // onRerun's signature is (stage, step): StepRow only knows the step, so add the stage name here
    const stepHandlers = {
      onPreview,
      onRerun: typeof onRerun === 'function' ? (st) => onRerun(stage, st) : null,
      onTrigger: typeof onTrigger === 'function' ? (st) => onTrigger(stage, st) : null,
      liveLogs,
      stageName: stage.name,
      onDownload,
      // inputs: pass the "submit" callback and "this step's form spec" through to StepRow;
      // when the spec is missing (old backend / non-input step) StepRow degrades to just the trigger button
      onInputs: typeof onInputs === 'function' ? (st, vals) => onInputs(stage, st, vals) : null,
      inputSpecOf: typeof inputSpecOf === 'function'
        ? (st) => inputSpecOf(stage.name, st.name) : null,
      openState,
    };
    for (const st of stage.steps || []) {
      const [row, out] = StepRow(st, stepHandlers);
      list.appendChild(row);
      list.appendChild(out);
    }
    body.appendChild(list);
    if ((stage.artifacts || []).length) {
      body.appendChild(h('div.mt-3',
        h('div.subtle.mb-3', t('Stage artifacts')),
        h('div.step__art', ...stage.artifacts.map((a) => ArtifactChip(a, onPreview, onDownload)))));
    }
  }
  render();
  return card;
}

/* Stage headers used to have a separate icon-less badge (a fourth variant); hand it all to StatusBadge. */
function StageBadge(status) {
  return StatusBadge(status);
}

/* ---------------------------------------------------------------- logs */

/**
 * Log console.
 * UI-P2-3: search supports "regex" and "case-sensitive" modes —
 *  - modes switch via setMode() and repaint immediately
 *  - a bad regex throws nothing and never blanks the page: it degrades to "no filter, no highlight" and reports the error via onStatus
 *  - onStatus({ error, matched, total }) lets the toolbar show "N / M lines matched" or the error
 *
 * Also fixes an existing defect: the filter used to be snapshotted at construction time, so after changing query/level
 * a paint() still used the old values (the search box and three dropdowns did nothing). Now it all goes through setFilter().
 *
 * The node is meant to be built once and kept: the run page redraws on every event, and a console rebuilt
 * each time re-rendered the whole buffer and snapped back to the top — the log tab visibly blinked while a
 * run was writing. `sync()` swaps the buffer without painting, so the page can move the same node into its
 * new place and paint it once, with the scroll position intact.
 */
export function LogConsole({
  lines: initialLines = [], query = '', level = '', stage = '', step = '',
  regex = false, caseSensitive = false, onStatus = null,
}) {
  const box = h('pre.log-view', { tabindex: '0' });
  let lines = Array.isArray(initialLines) ? initialLines : [];
  let mode = { regex, caseSensitive };
  let filter = { query, level, stage, step };
  // "Follow the tail" belongs to the reader, not to the geometry of this frame: on a node that has just
  // been detached the box measures 0 and every position looks like the bottom.
  let stick = true;
  let lastTop = 0;
  box.addEventListener('scroll', () => {
    lastTop = box.scrollTop;
    stick = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  }, { passive: true });

  const paint = () => {
    const { level: lv, stage: st, step: sp } = filter;
    const q = String(filter.query || '').trim();
    const re = compileSearch(q, { ...mode, global: true });
    // In regex mode a compile failure means the user typed an invalid regex: report it clearly instead of showing nothing
    const error = q && mode.regex && !re ? t('Invalid regular expression') : '';
    const filtered = lines.filter((l) => {
      if (lv && l.level !== lv) return false;
      if (st && l.stage !== st) return false;
      if (sp && l.step !== sp) return false;
      if (q && re) {
        const text = `${l.message || ''} ${l.stage || ''} ${l.step || ''}`;
        // re carries the g flag: test() advances lastIndex, so reset it or every other line is missed
        re.lastIndex = 0;
        if (!re.test(text)) return false;
      }
      return true;
    });
    const mark = (text) => highlight(text, q, { ...mode, re });
    // Highlighting is the expensive part (an innerHTML write per line). Only redo a line whose text, or
    // the query it was highlighted against, actually changed — a console that receives a line per second
    // then costs one write, not two thousand.
    const stamp = `${q}\u0000${mode.regex ? 1 : 0}${mode.caseSensitive ? 1 : 0}`;
    renderList(box, filtered, {
      key: (l, i) => `${l.ts}|${i}`,
      create: (l) => logLine(l, mark),
      update: (node, l) => {
        node.className = `log-line log-line--${l.level || 'info'}`;
        node.children[0].textContent = (l.ts || '').slice(11, 19);
        node.children[1].textContent = ctx(l);
        const raw = l.message || '';
        if (node.__raw !== raw || node.__stamp !== stamp) {
          node.__raw = raw;
          node.__stamp = stamp;
          node.children[2].innerHTML = mark(raw);
        }
      },
    });
    if (stick) box.scrollTop = box.scrollHeight;
    const info = { error, matched: filtered.length, total: lines.length };
    if (onStatus) onStatus(info);
    return info;
  };

  /** Switch match mode and repaint immediately (toolbar .* / Aa toggles). */
  const setMode = (patch = {}) => {
    mode = { ...mode, ...patch };
    paint();
  };

  /** Update filters and repaint immediately (search box / level / stage / step dropdowns). */
  const setFilter = (patch = {}) => {
    filter = { ...filter, ...patch };
    paint();
  };

  /** Take a new line buffer / filter / mode without painting — the caller repaints once, after mounting. */
  const sync = ({ lines: nextLines, filter: nextFilter, mode: nextMode } = {}) => {
    if (nextLines) lines = nextLines;
    if (nextFilter) filter = { ...filter, ...nextFilter };
    if (nextMode) mode = { ...mode, ...nextMode };
  };

  /** Put the reader back where they were once the node is in the page again (a moved node starts at 0). */
  const restore = () => {
    if (stick) box.scrollTop = box.scrollHeight;
    else if (lastTop) box.scrollTop = lastTop;
  };

  paint();
  return { node: box, paint, setMode, setFilter, sync, restore };
}

function ctx(l) {
  if (l.stage && l.step) return `${l.stage}/${l.step}`;
  return l.stage || l.step || '';
}

function logLine(l, mark) {
  return h('div', { class: `log-line log-line--${l.level || 'info'}` },
    h('span.log-line__ts', (l.ts || '').slice(11, 19)),
    h('span.log-line__ctx', ctx(l)),
    h('span.log-line__msg', { html: mark(l.message || '') }));
}

/* ---------------------------------------------------------------- artifacts */

/* Artifact kind icons (UI-P1-1: previously 🖼📦📄📁, same tofu-box risk) */
const ART_KIND_ICON = {
  image: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="5" width="17" height="14" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m4.5 17 4.5-4.5 3.5 3.5 3-2.5 4 3.5"/></svg>',
  archive: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="4.5" width="17" height="4.5" rx="1"/><path d="M5 9v9a1.5 1.5 0 0 0 1.5 1.5h11A1.5 1.5 0 0 0 19 18V9M10 13h4"/></svg>',
  text: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3.5h7l5 5V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z"/><path d="M13 3.5V9h5M8.5 13h7M8.5 16.5h4.5"/></svg>',
  file: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3.5h7l5 5V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z"/><path d="M13 3.5V9h5"/></svg>',
};

export function ArtifactList(items, { onPreview, onDownload }) {
  const box = h('div.art-list');
  renderList(box, items, {
    key: (a) => a.id,
    create: (a) => artRow(a, onPreview, onDownload),
    update: (node, a) => {
      const fresh = artRow(a, onPreview, onDownload);
      node.replaceWith(fresh);
      return fresh;
    },
  });
  return box;
}

function artRow(a, onPreview, onDownload) {
  const canPreview = a.kind === 'text';
  const downloadUrl = typeof onDownload === 'function' ? onDownload(a) : null;
  return h('div.art-item', { 'data-key': a.id },
    h('span.art-item__icon', { html: ART_KIND_ICON[a.kind] || ART_KIND_ICON.file }),
    h('div.grow',
      h('div.art-item__name', a.name),
      h('div.art-item__meta', `${a.rel_path} · ${fmtBytes(a.size)} · ${a.kind}`)),
    a.stage_name ? h('span.tag', a.stage_name) : null,
    h('div.art-item__actions',
      canPreview
        ? h('button.btn.btn--sm', { onclick: () => onPreview && onPreview(a) }, t('Preview'))
        : null,
      downloadUrl
        ? h('a.btn.btn--sm', { href: downloadUrl, target: '_blank', rel: 'noopener' }, t('Download'))
        : null));
}

/* ---------------------------------------------------------------- misc */

export function Toolbar(...children) {
  return h('div.toolbar', ...children);
}

/**
 * Pager for the cursor-paginated lists (see pagination.js for the state behind it).
 *
 * It used to be two buttons around "20 items": no page number, so "Previous" landing on page 1
 * looked like a jump rather than a bug; no rows-per-page choice; and both buttons stayed live while
 * a request was out, so a double click sent the same cursor twice. Now the strip says which page
 * this is and which rows it covers, offers the page sizes the API accepts, and goes dead — visibly
 * — for as long as a request is in flight.
 */
export function Pager({
  page = 1, size = 20, sizes = PAGE_SIZES, hasMore = false, busy = false,
  from = 0, to = 0, total = 0, onPrev, onNext, onSize,
}) {
  const range = from && to
    ? (total
      ? t('{p0}–{p1} of {p2}', { p0: from, p1: to, p2: total })
      : t('{p0}–{p1} items', { p0: from, p1: to }))
    : '';
  const info = [t('Page {p0}', { p0: page }), range].filter(Boolean).join(' · ');
  // Go dead on the click itself, not when the answer arrives: the repaint that would disable the
  // button is one round trip away, and in the meantime the button still looks pressable.
  const press = (fn) => (e) => {
    const btn = e && e.currentTarget;
    if (btn) btn.disabled = true;
    if (fn) fn();
  };

  return h('nav.pager', { 'aria-label': t('Pagination'), 'aria-busy': String(Boolean(busy)) },
    h('button.btn.btn--sm', {
      type: 'button', disabled: busy || page <= 1, onclick: press(onPrev),
    }, t('Previous')),
    h('span.pager__info', { 'aria-live': 'polite' }, info),
    h('button.btn.btn--sm', {
      type: 'button', disabled: busy || !hasMore, onclick: press(onNext),
    }, t('Next')),
    h('label.pager__size',
      h('span.pager__size-label', t('Rows per page')),
      h('select.select.select--sm', {
        'aria-label': t('Rows per page'),
        title: t('Rows per page'),
        onchange: (e) => { if (onSize) onSize(Number(e.target.value)); },
      }, ...sizes.map((n) => h('option', { value: String(n), selected: n === size }, String(n))))));
}

export function KeyValue(pairs) {
  return h('div.kv', ...pairs.flatMap(([k, v]) => [
    h('div.kv__k', k),
    // The value may be a DOM node (TimeText / a group with buttons): String() would turn it into
    // "[object HTMLSpanElement]", so let nodes through and only stringify scalars.

    h('div.kv__v', isNode(v) ? v
      : (v === null || v === undefined || v === '' ? '—' : String(v))),
  ]));
}

/**
 * "⋯" action menu: a primary action plus the rest folded away.
 *
 * Seven pills in a row made every application card look equally important, and put "Delete
 * application" next to "Switch to this application". One button that opens a list keeps the
 * occasional actions reachable without competing for attention.
 *
 * items: [{ label, onClick, danger, disabled, title } | '-' for a separator]
 */
export function ActionMenu({ items = [], label = t('More actions'), title = '' } = {}) {
  const wrap = h('div.menu-wrap');
  const panel = h('div.menu', { role: 'menu' });

  const btn = h('button.btn.btn--sm.btn--icon', {
    type: 'button',
    'aria-haspopup': 'menu',
    'aria-expanded': 'false',
    'aria-label': label,
    title: title || label,
    onclick: (e) => { e.stopPropagation(); setOpen(!wrap.classList.contains('is-open')); },
  }, '⋯');

  function onAway(e) {
    if (!wrap.contains(e.target)) setOpen(false);
  }

  function setOpen(open) {
    wrap.classList.toggle('is-open', open);
    btn.setAttribute('aria-expanded', String(open));
    if (open) {
      document.addEventListener('click', onAway);
      const first = panel.querySelector('.menu__item:not(:disabled)');
      if (first) first.focus();
    } else {
      document.removeEventListener('click', onAway);
    }
  }

  wrap.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { setOpen(false); btn.focus(); return; }
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    e.preventDefault();
    const list = [...panel.querySelectorAll('.menu__item:not(:disabled)')];
    if (!list.length) return;
    const i = list.indexOf(document.activeElement);
    const next = e.key === 'ArrowDown'
      ? (i + 1) % list.length
      : (i <= 0 ? list.length - 1 : i - 1);
    list[next].focus();
  });

  for (const it of items.filter((x) => x !== null && x !== undefined && x !== false)) {
    if (it === '-') { panel.appendChild(h('div.menu__sep', { role: 'separator' })); continue; }
    panel.appendChild(h('button.menu__item', {
      type: 'button',
      role: 'menuitem',
      class: it.danger ? 'menu__item--danger' : null,
      disabled: it.disabled ? true : null,
      title: it.title || it.label,
      onclick: () => { setOpen(false); it.onClick(); },
    }, it.label));
  }

  wrap.append(btn, panel);
  return wrap;
}

export function CodeBlock(text) {
  return h('pre.code', h('code', text || ''));
}

export { esc, fmtBytes, fmtDuration, fmtTime, fmtAgo, renderList };

/* ---------------------------------------------------------------- Field help (the "?" icon) */

const GAP = 8;       // between the icon and the bubble
const EDGE = 12;     // keep this far from the viewport edges
let open = null;     // { icon, tip } currently on screen

function place(icon, tip) {
  const r = icon.getBoundingClientRect();
  // Measure after it is visible but before positioning to avoid a flash at 0,0
  tip.style.left = '0px';
  tip.style.top = '0px';
  const w = tip.offsetWidth;
  const hgt = tip.offsetHeight;
  const clampTop = (value) => Math.max(EDGE, Math.min(value, window.innerHeight - EDGE - hgt));

  // Beside the name first: the row to the right of a field label is normally empty, so the bubble
  // covers neither the control underneath (the value being checked) nor the dialog title above.
  let top = clampTop(r.top - 2);
  let left = r.right + GAP;
  let side = 'right';
  if (left + w > window.innerWidth - EDGE) {
    const leftSide = r.left - GAP - w;
    if (leftSide >= EDGE) {
      left = leftSide;                       // flip to the other side of the name
      side = 'left';
    } else {
      // Phone width: no room beside, so hang it under the icon and stay inside the viewport
      left = Math.max(EDGE, Math.min(r.left, window.innerWidth - EDGE - w));
      top = clampTop(r.bottom + GAP);
      side = 'down';
    }
  }
  tip.dataset.side = side;
  tip.style.left = `${Math.round(left)}px`;
  tip.style.top = `${Math.round(top)}px`;
}

function show(icon, tip) {
  if (open && open.icon !== icon) hide(open.icon, open.tip, true);
  open = { icon, tip };
  icon.classList.add('is-open');
  icon.setAttribute('aria-expanded', 'true');
  tip.classList.add('is-open');
  place(icon, tip);
}

function hide(icon, tip, force = false) {
  // A pinned bubble (tapped on a touch screen) survives mouseleave; anything else closes it
  if (!force && icon.dataset.pinned === '1') return;
  icon.classList.remove('is-open');
  icon.setAttribute('aria-expanded', 'false');
  tip.classList.remove('is-open');
  icon.dataset.pinned = '';
  if (open && open.icon === icon) open = null;
}

function closeAll() {
  if (open) hide(open.icon, open.tip, true);
}

if (typeof document !== 'undefined') {
  // Registered once per page load: a tap anywhere else, or any scroll, puts the bubble away
  document.addEventListener('click', (e) => {
    if (!(e.target instanceof Element) || !e.target.closest('.fhint')) closeAll();
  }, true);
  window.addEventListener('scroll', closeAll, true);
  window.addEventListener('resize', closeAll);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeAll(); });
}

/**
 * The explanation for one field, as a "?" beside its name.
 *
 * @param {string} text     already-translated explanation; empty renders nothing
 * @param {object} [opts]
 * @param {string} [opts.label] accessible name for the icon (defaults to "Field help")
 */
export function FieldHint(text, { label = '' } = {}) {
  if (!text) return null;
  const body = String(text);

  const tip = h('span.fhint__tip', { role: 'tooltip' }, body);
  const icon = h('button.fhint', {
    type: 'button',
    'aria-label': label || t('Field help'),
    'aria-expanded': 'false',
    // The full text is also the accessible description, so screen readers get it without the bubble
    'aria-description': body,
    onclick: (e) => {
      // Inside a <label>: without this the click would also focus the input and close the bubble
      e.preventDefault();
      e.stopPropagation();
      if (icon.dataset.pinned === '1') hide(icon, tip, true);
      else { icon.dataset.pinned = '1'; show(icon, tip); }
    },
    onmouseenter: () => show(icon, tip),
    onmouseleave: () => hide(icon, tip),
    onfocus: () => show(icon, tip),
    onblur: () => hide(icon, tip),
    onkeydown: (e) => {
      if (e.key === 'Escape') { hide(icon, tip, true); icon.blur(); }
    },
  },
    h('span.fhint__mark', { 'aria-hidden': 'true' }, '?'),
    tip);

  return icon;
}
