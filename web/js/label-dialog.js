/* Bulk label dialog: add *and* remove, shared by the component list and the release ledger.

   2.17 / 2.18 each page grew its own "add labels" dialog; adding the removal direction would
   have doubled that. The interaction is the same on both pages (pick a few rows → type or click
   labels → one request), only the wording, the candidate list and the submit call differ.

   Removal semantics worth knowing before changing this file: the API applies remove to every
   selected object and silently ignores the ones that never had the label. So the dialog has to
   say "3 of 6 selected have this label" *before* the click — otherwise "I removed it and half
   the rows kept it" looks like a bug. */

import { FieldHint, Modal, parseLabels, toast } from './components.js';
import { h } from './dom.js';
import { t } from './i18n/index.js';

/** Must match `MAX_LABELS` / `MAX_LABEL_LEN` in clearflight/services/labels.py. */
export const LABEL_MAX = 20;
export const LABEL_MAX_LEN = 32;

/** Most suggestions shown before the list starts scrolling. */
const CANDIDATE_CAP = 24;

const lower = (value) => String(value || '').toLowerCase();

/* Wording tables hold *functions* so the literal stays inside a `t(...)` call: the i18n
   coverage test only scans literal calls, and a bare key in a table would silently fall back
   to English and never fail a test. Calling at open time also keeps a language switch correct. */
const TITLE = {
  add: {
    component: () => t('Add labels to {p0} components'),
    release: () => t('Add labels to {p0} releases'),
  },
  remove: {
    component: () => t('Remove labels from {p0} components'),
    release: () => t('Remove labels from {p0} releases'),
  },
};
const UPDATED = {
  component: () => t('{p0} component(s) updated'),
  release: () => t('{p0} release(s) updated'),
};
const USED_BY = {
  component: () => t('Used by {p0} components'),
  release: () => t('Used by {p0} releases'),
};
const HINT = {
  component: () => t('Separate with commas or spaces. A label cannot contain spaces; max {p0} characters, {p1} per component.'),
  release: () => t('Separate with commas or spaces. A label cannot contain spaces; max {p0} characters, {p1} per release.'),
};

/**
 * Open the bulk label dialog.
 *
 * @param {object} opts
 * @param {'add'|'remove'} [opts.mode]
 * @param {'component'|'release'} [opts.scope]   wording only (components / releases)
 * @param {Array<{key: string, label: string, tags: string[]}>} opts.targets  the selected objects
 * @param {Array<{tag: string, n: number}>} [opts.suggestions]  labels already in use (add mode)
 * @param {(body: {add: string[], remove: string[]}) => Promise<object>} opts.submit
 * @param {() => void} [opts.onDone]   after a successful write (refresh, clear selection)
 */
export function openLabelDialog({
  mode = 'add', scope = 'component', targets = [], suggestions = [], submit, onDone,
}) {
  const removing = mode === 'remove';
  if (!targets.length || typeof submit !== 'function') return;

  const err = h('div.field__error');
  const preview = h('div.label-chips', { dataset: { role: 'label-preview' } });
  const input = h('input.input', {
    // An example label would read as "type this one" in remove mode; there the candidates
    // below are the point, so the hint says so.
    placeholder: t(removing ? 'Type a label or pick one below' : 'prod, core, team-payments'),
    autocomplete: 'off',
    oninput: () => paintPreview(),
  });
  /** Candidate chips currently in the input, so a click has visible feedback (2.19.0). */
  const picks = [];

  const has = (target, label) => (target.tags || []).some((x) => lower(x) === lower(label));
  const holders = (label) => targets.filter((target) => has(target, label)).length;

  /* In remove mode the candidate list is the union of what the selection actually carries:
     offering a label nobody has is an invitation to a no-op. Most-held first, so the shared
     label is the first chip. */
  const union = new Map();
  for (const target of targets) {
    for (const raw of target.tags || []) {
      const key = lower(raw);
      const hit = union.get(key);
      if (hit) hit.n += 1;
      else union.set(key, { tag: raw, n: 1 });
    }
  }
  const candidates = (removing
    ? [...union.values()].sort((a, b) => b.n - a.n || a.tag.localeCompare(b.tag))
    : suggestions).slice(0, CANDIDATE_CAP);

  function paintPreview() {
    preview.replaceChildren(...parseLabels(input.value).map((label) => {
      const n = holders(label);
      // "All of them have it" is the easy case; anything less has to be visible up front
      const partial = n < targets.length;
      const title = n === 0
        ? t('None of the selection has this label')
        : (partial ? t('{p0} of {p1} selected have this label', { p0: n, p1: targets.length }) : '');
      return h('span.chip', { class: `chip${partial ? ' chip--muted' : ''}`, title }, `#${label}`);
    }));
    // A clicked candidate must look clicked: without this, the chip row and the input
    // disagree and people click the same chip three times.
    const chosen = new Set(parseLabels(input.value).map(lower));
    for (const { tag, el } of picks) {
      const on = chosen.has(lower(tag));
      el.classList.toggle('chip--muted', on);
      el.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
  }
  paintPreview();

  function problem(labels) {
    for (const label of labels) {
      if (label.length > LABEL_MAX_LEN) {
        return t('Label is too long (max {p0} characters): {p1}', { p0: LABEL_MAX_LEN, p1: label });
      }
      if (/\s/.test(label)) return t('Label cannot contain spaces: {p0}', { p0: label });
    }
    if (removing) return '';      // removal can only shrink; the 20-label cap is about adding
    const full = targets.find((target) => {
      const added = labels.filter((l) => !has(target, l)).length;
      return (target.tags || []).length + added > LABEL_MAX;
    });
    if (full) {
      return t('{p0} already has {p1} labels, the limit is {p2}', {
        p0: full.label, p1: (full.tags || []).length, p2: LABEL_MAX,
      });
    }
    return '';
  }

  Modal({
    title: t(TITLE[mode][scope](), { p0: targets.length }),
    width: 'min(560px, 100%)',
    body: h('div.stack',
      h('div.label-chips',
        ...targets.slice(0, 12).map((target) => h('span.chip', target.label)),
        targets.length > 12
          ? h('span.chip.chip--muted', t('+{p0} more', { p0: targets.length - 12 }))
          : null),
      h('label.field',
        h('span.field__label', t('Labels'),
          FieldHint(removing
            ? t('Only labels the selection actually carries are removed; others are ignored.')
            : t(HINT[scope](), { p0: LABEL_MAX_LEN, p1: LABEL_MAX }))),
        input),
      preview,
      removing && !candidates.length
        ? h('span.field__hint', t('The selection has no labels yet'))
        : (candidates.length
          ? h('div.field',
            h('span.field__label', t(removing ? 'Labels on the selection' : 'Labels already in use')),
            h('div.label-chips.label-chips--scroll',
              ...candidates.map(({ tag, n }) => {
                const el = h('button.chip.chip--pick', {
                  type: 'button',
                  'aria-pressed': 'false',
                  title: removing
                    ? t('{p0} of {p1} selected have this label', { p0: n, p1: targets.length })
                    : t(USED_BY[scope](), { p0: n }),
                  onclick: () => {
                    const labels = parseLabels(input.value);
                    if (!labels.some((l) => lower(l) === lower(tag))) {
                      input.value = [...labels, tag].join(', ');
                    }
                    paintPreview();
                    input.focus();
                  },
                }, `#${tag}`);
                picks.push({ tag, el });
                return el;
              })),
            h('span.field__hint', t(removing
              ? 'Click one to remove it'
              : 'Click one to add it to the list above')))
          : null),
      err),
    actions: [
      { label: t('Cancel'), onClick: ({ close }) => close() },
      {
        label: t(removing ? 'Remove labels' : 'Add labels'),
        kind: 'primary',
        onClick: async ({ close }) => {
          err.textContent = '';
          const labels = parseLabels(input.value);
          if (!labels.length) {
            err.textContent = t('Enter at least one label');
            return;
          }
          const bad = problem(labels);
          if (bad) {
            err.textContent = bad;
            return;
          }
          const body = removing ? { add: [], remove: labels } : { add: labels, remove: [] };
          try {
            const res = await submit(body);
            const parts = [t(UPDATED[scope](), { p0: res.updated || 0 })];
            // `unchanged` covers both "already had it" and "never had it": same number to the
            // user, different sentence, and saying the wrong one makes a no-op look like a failure.
            if (res.unchanged) {
              parts.push(t(removing ? '{p0} did not have them' : '{p0} already had them',
                { p0: res.unchanged }));
            }
            if ((res.skipped || []).length) parts.push(t('{p0} skipped', { p0: res.skipped.length }));
            if ((res.missing || []).length) parts.push(t('{p0} no longer exist', { p0: res.missing.length }));
            toast(parts.join(' · '), {
              title: t(removing ? 'Labels removed' : 'Labels saved'),
              kind: 'success',
            });
            close();
            if (onDone) await onDone();
          } catch (e) {
            err.textContent = e.message || t('Save failed');
          }
        },
      },
    ],
  });
}
