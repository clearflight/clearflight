/* Run ledger: the read-only projection of one run (3.3.0).
 *
 * One renderer, two call sites — the Release evidence tab on the run page and the editor's preview. The
 * data comes from `GET /runs/{id}/ledger` or `POST /ledger-templates/preview`; both answer the
 * same shape, so a draft looks exactly like the finished tab. Duplicating this in the editor
 * would let the preview drift from the page in the one place a preview matters.
 */

import { CodeBlock, StatusBadge, TimeText } from './components.js';
import { fmtDuration, h } from './dom.js';
import { t } from './i18n/index.js';

//: A step report's verdict borrows the badge colours; the word stays the report's own.
const RAG_STATUS = { green: 'success', amber: 'manual', red: 'failed' };

/* The backend writes these sentences once, for the API and the Markdown export; the UI shows them
   in the reader's language, the same way `runMessage()` handles run verdicts. Anything not matched
   is shown exactly as it arrived — an unknown warning is still worth reading. */
const WARNING_PATTERNS = [
  [/^(.+) has no value in this run$/, '{p0} has no value in this run'],
  [/^artifact (.+) matched nothing$/, 'Nothing matched {p0}'],
  [/^Only the first (\d+) context and artifact rows were scanned$/,
   'Only the first {p0} context and artifact rows were scanned'],
];

function ledgerWarning(text) {
  for (const [pattern, key] of WARNING_PATTERNS) {
    const match = pattern.exec(text);
    if (match) return t(key, { p0: match[1] });
  }
  return text;
}

/** The sections of a resolved ledger, as cards. Warnings are a muted line, not an alert. */
export function LedgerView(data) {
  const stack = h('div.stack');
  for (const section of (data && data.sections) || []) {
    // `fallback: "hide"` means the field exists for the export but should not draw an empty row
    const fields = (section.fields || []).filter(
      (f) => !(f.status === 'missing' && f.fallback === 'hide'));
    if (!fields.length) continue;
    stack.appendChild(h('div.card',
      section.label
        ? h('div.card__head', h('div',
          h('div.card__title', section.label),
          section.description ? h('div.card__sub', section.description) : null))
        : null,
      h('div', { class: section.columns === 1 ? 'ledger-grid ledger-grid--one' : 'ledger-grid' },
        ...fields.map(ledgerField))));
  }

  const warnings = (data && data.warnings) || [];
  if (warnings.length) {
    // Three is enough to say "this run did not write these"; a failed run can produce a dozen,
    // and a wall of muted lines under the last card reads as an error state, which a missing
    // artifact is not. The rest stays available in the tooltip.
    const shown = warnings.slice(0, 3);
    stack.appendChild(h('div.ledger-warnings',
      ...shown.map((w) => h('div', { title: ledgerWarning(w) }, `· ${ledgerWarning(w)}`)),
      warnings.length > shown.length
        ? h('div', { title: warnings.slice(shown.length).map(ledgerWarning).join('\n') },
          t('…and {p0} more', { p0: warnings.length - shown.length }))
        : null));
  }
  return stack;
}

export function ledgerField(field) {
  const empty = field.status === 'missing' || field.status === 'error';
  return h('div', { class: `ledger-field${field.width === 'full' ? ' ledger-field--full' : ''}` },
    h('div.ledger-label', field.label),
    ledgerValue(field, empty),
    h('div.ledger-source', { title: ledgerSourceTitle(field) }, ledgerSource(field)));
}

function ledgerValue(field, empty) {
  if (empty) {
    const fallback = field.fallback;
    const text = !fallback || fallback === 'dash' ? '—' : fallback;
    // A broken ref (status=error) carries a message worth hovering; a missing key just says
    // "this run did not write it".
    const title = field.status === 'error' ? String(field.display || '') : null;
    return h('div', { class: 'ledger-value ledger-value--empty', title }, text);
  }

  const value = field.value;
  if (Array.isArray(value)) return artifactList(value);

  const cls = `ledger-value${field.emphasis ? ' ledger-value--emphasis' : ''}`
    + `${field.format === 'code' ? ' ledger-value--code' : ''}`;
  if (field.format === 'time') return h('div', { class: cls }, TimeText(String(value)));
  if (field.format === 'duration') return h('div', { class: cls }, fmtDuration(Number(value) || 0));
  if (field.format === 'bytes') return h('div', { class: cls }, fmtBytes(Number(value) || 0));
  if (field.format === 'status') {
    const word = String(value);
    return h('div', { class: 'ledger-value' },
      StatusBadge(RAG_STATUS[word] || word, { text: word, title: word }));
  }
  if (field.format === 'link') {
    const href = String(value);
    // Only a real web link becomes an anchor: an artifact path is workspace-relative, and the
    // ledger is not a download surface.
    if (/^https?:\/\//i.test(href)) {
      return h('div', { class: cls },
        h('a', { href, target: '_blank', rel: 'noopener noreferrer' }, href));
    }
    return h('div', { class: cls, title: href }, href);
  }
  if (field.format === 'json') {
    return h('div', { class: 'ledger-value ledger-value--code' },
      CodeBlock(typeof value === 'string' ? value : (field.display || '')));
  }
  const text = String(field.display ?? value);
  return h('div', { class: cls, title: text.length > 40 ? text : null }, text);
}

/** `pick: all` — the matched artifacts, in collection order, five rows then a count. */
function artifactList(files) {
  const shown = files.slice(0, 5);
  const total = files.reduce((sum, a) => sum + (Number(a.size) || 0), 0);
  return h('div.ledger-list',
    ...shown.map((a) => h('div.ledger-list__item',
      h('span.mono.ledger-list__path', { title: a.path || a.name }, a.path || a.name),
      h('span.ledger-list__size', fmtBytes(Number(a.size) || 0)))),
    files.length > shown.length
      ? h('div.ledger-list__more', t('…and {p0} more files', { p0: files.length - shown.length }))
      : null,
    h('div.ledger-list__total', t('{p0} files · {p1}', { p0: files.length, p1: fmtBytes(total) })));
}

function ledgerSource(field) {
  const parts = [field.source];
  // `origin` is the concrete place a value was found. Skip it when it only repeats something the
  // row already shows: an artifact's `pick: path` origin *is* the value, a `literal`'s ref is the
  // sentence itself, and a `run` field's origin is `run.<key>` — printing any of them again makes
  // the line noise instead of provenance.
  const origin = field.origin === `${field.source}.${field.ref}` ? field.ref : field.origin;
  if (origin && origin !== field.source && origin !== field.display) {
    parts.push(origin);
  } else if (field.source !== 'literal' && field.ref && field.ref !== origin) {
    // `var` / `context` resolve to `origin === source`, so the key is what identifies the place
    parts.push(field.ref);
  }
  if (field.pick && (field.source === 'artifact' || field.source === 'report')) {
    parts.push(field.pick);
  }
  // The stage is only worth naming when it is not already spelled out by the origin
  // (`approval/release_approval`, `package-release/dist/…`), otherwise the line ends with a
  // duplicate of its own first token.
  const spoken = !field.stage || parts.some(
    (p) => p === field.stage || p.startsWith(`${field.stage}/`));
  if (field.stage && field.source !== 'context' && !spoken) parts.push(field.stage);
  return parts.filter(Boolean).join(' · ');
}

function ledgerSourceTitle(field) {
  const where = field.stage && field.step ? `${field.stage} / ${field.step}` : (field.stage || '');
  return [field.key, field.ref, where].filter(Boolean).join(' · ');
}

/** Bytes for the ledger: one decimal, because "1.0 MB" and "1 MB" are the same fact. */
export function fmtBytes(size) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = Math.max(0, Number(size) || 0);
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
  return unit === 0 ? `${Math.round(value)} B` : `${value.toFixed(1)} ${units[unit]}`;
}
