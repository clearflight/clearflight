/* Does the signed-in person hold the tokens a workflow declares as personal?

   Checked in the Run dialog **before** Start, because the alternative is a run that is created
   and fails at preflight -- visible only after the queue, and attributing the failure to the
   pipeline rather than to "I never added my Jira token". The run itself still checks (the
   dialog is a convenience, not the boundary), so a failed lookup here never blocks a start
   that the server would allow. */

import { api } from './api.js';
import { h } from './dom.js';
import { t } from './i18n/index.js';

/** @returns {Promise<Array<{name, configured, expired}>>} only the names that are not usable */
export async function personalCredentialGaps(names) {
  const wanted = [...new Set((names || []).filter(Boolean))];
  if (!wanted.length) return [];
  try {
    const rows = await api.myCredentialStatus(wanted);
    return (rows || []).filter((r) => !r.configured || r.expired);
  } catch {
    return [];       // never turn "could not check" into "cannot start"
  }
}

export function credentialGapMessage(gaps) {
  const missing = gaps.filter((g) => !g.configured).map((g) => g.name);
  const expired = gaps.filter((g) => g.expired).map((g) => g.name);
  const parts = [];
  if (missing.length) {
    parts.push(t('Not configured: {p0}', { p0: missing.join(', ') }));
  }
  if (expired.length) {
    parts.push(t('Expired: {p0}', { p0: expired.join(', ') }));
  }
  return parts.join(' · ');
}

export function credentialGapNode(gaps) {
  if (!gaps.length) return null;
  return h('div.alert.alert--warn', { role: 'note' },
    h('div',
      h('strong', t('This pipeline uses your personal credentials.')),
      ' ',
      credentialGapMessage(gaps),
      '. ',
      t('Runs you start cannot continue until they are added.')),
    h('a.btn.btn--sm', {
      href: '#/my-credentials', target: '_blank', rel: 'noopener',
    }, t('Open My credentials')));
}
