/* Human-readable cron, in the reader's language.

 * The server already ships `cron_text` -- but it is English by construction (clearflight/services/cron.py
 * builds "Every day at 05:00" from the expression) and it was the last English sentence left on an
 * otherwise Chinese page (UI-11, 2.5.1). Translating that sentence is not possible; translating the
 * *expression* is, because the expression is a formal grammar with a handful of shapes people
 * actually type.
 *
 * Only the shapes below are recognised. Anything else returns '' and the caller falls back to the
 * server text, which is honest: better an English sentence for an exotic expression than a wrong
 * Chinese one.
 */
import { getLocale, t } from './i18n/index.js';

const DAY_KEYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

// List separator follows the language: Chinese uses the enumeration comma, English a comma+space.
// Not a dictionary entry, because it is punctuation rather than a word.
const SEP = () => (getLocale().startsWith('zh') ? '、' : ', ');

const isNum = (s) => /^\d{1,2}$/.test(s);
const hhmm = (h, m) => `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`;

/** `1-5` / `1,3,5` / `1` -> [1,3,5] (only plain numbers, no ranges in lists) */
function dayList(field) {
  if (!/^[0-7](,[0-7])*$/.test(field) && !/^[1-5]-[1-5]$/.test(field)) return null;
  if (field.includes('-')) {
    const [a, b] = field.split('-').map(Number);
    if (b < a) return null;
    return Array.from({ length: b - a + 1 }, (_, i) => a + i);
  }
  return field.split(',').map(Number).map((d) => (d === 7 ? 0 : d));
}

export function cronText(expr) {
  const parts = String(expr || '').trim().split(/\s+/);
  if (parts.length !== 5) return '';
  const [mi, ho, dom, mon, dow] = parts;

  // Month / day-of-month rules have many combinations and read badly when compressed; leave them
  // to the server sentence, which is at least complete.
  if (mon !== '*' || dom !== '*') return '';

  if (mi === '*' && ho === '*') return t('Every minute');
  if (mi === '0' && ho === '*') return t('Every hour on the hour');

  const everyN = /^\*\/(\d{1,2})$/.exec(mi);
  if (everyN && ho === '*') return t('Every {p0} minutes', { p0: everyN[1] });

  if (dow === '*') {
    if (isNum(mi) && isNum(ho)) return t('Every day at {p0}', { p0: hhmm(ho, mi) });
    const hourStep = /^\*\/(\d{1,2})$/.exec(ho);
    if (isNum(mi) && hourStep) return t('Every {p0} hours at minute {p1}', { p0: hourStep[1], p1: mi });
    return '';
  }

  const days = dayList(dow);
  if (!days || !isNum(mi) || !isNum(ho)) return '';
  const at = hhmm(ho, mi);
  const names = days.map((d) => t(DAY_KEYS[d]));

  if (days.length === 5 && days.join() === '1,2,3,4,5') return t('Weekdays at {p0}', { p0: at });
  if (days.length === 2 && days.includes(0) && days.includes(6)) return t('Weekends at {p0}', { p0: at });
  return t('Every {p0} at {p1}', { p0: names.join(SEP()), p1: at });
}
