/* Settings › Diagnostics › Measurements saved.
 *
 * One read-only row: whether the AC, circuit and energy samples are still
 * recorded and saved to their daily files. It asks only when Settings opens,
 * never on a poll, and says Unknown when the answer does not arrive.
 */

'use strict';

import { jsonApi } from '../shared/api.js';
import { fmtAgo } from '../shared/format.js';

const LABELS = { hvac: 'AC', circuit: 'circuits', energy: 'energy' };

// "13 Dec": the files are named by UTC day, so the label is too.
function shortDay(iso) {
  return new Date(iso + 'T00:00:00Z').toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });
}

// Only the names: the value beside them says Stopped or Unknown, and a longer
// line is cut off on a phone when all three are listed.
function names(sources) {
  const list = sources.map(function (s) { return LABELS[s.id] || s.id; }).join(', ');
  return list.charAt(0).toUpperCase() + list.slice(1);
}

function render(state, value, hint) {
  const valueEl = document.getElementById('measurementsValue');
  const hintEl = document.getElementById('measurementsHint');
  if (!valueEl || !hintEl) return;
  valueEl.textContent = value;
  if (state === 'ok') delete valueEl.dataset.tone;
  else valueEl.dataset.tone = 'attention';
  hintEl.textContent = hint;
}

function show(body) {
  const sources = body.sources || [];
  const bad = sources.filter(function (s) { return s.state !== 'ok'; });
  if (body.state === 'ok' && sources.length) {
    const oldest = Math.min.apply(null, sources.map(function (s) { return s.newest_ts; }));
    const day = sources.map(function (s) { return s.last_saved_day; }).sort()[0];
    render('ok', fmtAgo(oldest), 'In full up to ' + shortDay(day));
  } else if (body.state === 'stale') {
    render('stale', 'Stopped', names(bad.filter(function (s) { return s.state === 'stale'; })));
  } else {
    render('unknown', 'Unknown', names(bad) || 'No answer');
  }
}

export async function onMeasurementsTab(tab) {
  if (tab !== 'settings') return;
  try {
    show(await jsonApi('/api/measurements/freshness'));
  } catch (exc) {
    console.warn('measurement freshness unavailable', exc);
    show({ state: 'unknown', sources: [] });
  }
}
