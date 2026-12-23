/* Seasonal ceiling card on the Energy tab.
 *
 * Reads GET /api/energy/ceiling: today's clear-sky ceiling against the summer
 * solstice, the peak reachable against nameplate, and each measured day's share
 * of its own ceiling (yesterday, the last 30 days, and the year chart). The
 * value changes once a day, so the card loads on entering the tab and after a
 * PV-system save, never on a poll. The card owns its elements and its chart;
 * energy.js only calls in. The model: docs/solar-ceiling.md.
 */

'use strict';

import { jsonApi } from '../shared/api.js';
import { plural } from '../shared/format.js';
import { createCeilingChart, restyleCeiling, setCeilingData } from './ceiling-chart.js';

function byId(id) { return document.getElementById(id); }

const els = {
  headline: byId('ceilingHeadline'),
  bar: byId('ceilingBar'),
  vsLabel: byId('ceilingVsLabel'),
  pct: byId('ceilingPct'),
  solstice: byId('ceilingSolstice'),
  peak: byId('ceilingPeak'),
  peakSub: byId('ceilingPeakSub'),
  yesterday: byId('ceilingYesterday'),
  yesterdaySub: byId('ceilingYesterdaySub'),
  recent: byId('ceilingRecent'),
  chart: byId('ceilingChart'),
  empty: byId('ceilingEmpty'),
  note: byId('ceilingNote'),
  params: byId('ceilingParams'),
};

// The year chart, created once Chart.js is loaded (energy.js's ensureCharts).
let chart = null;

export function ensureCeilingChart() {
  if (!chart) chart = createCeilingChart(els.chart);
}

export function restyleCeilingChart() {
  restyleCeiling(chart);
}

const CEILING_NOTES = {
  not_configured: 'Add your panel rows in the PV system card in Settings to see the ceiling.',
  no_location: 'Set the home coordinates in the PV system card in Settings to see the ceiling.',
};

// Why a day was left out, as the note names it.
const EXCLUDED_LABELS = {
  incomplete: 'incomplete readings',
  near_zero: 'near-zero readings',
  implausible: 'readings above the ceiling',
};

function pct(share) {
  return share == null ? '—' : Math.round(share * 100) + '%';
}

function oneDecimal(value) {
  return Number(value).toFixed(1);
}

function dayLabel(iso) {
  return new Date(iso + 'T12:00').toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
}

function monthName(iso) {
  return new Date(iso + 'T12:00').toLocaleDateString('en-GB', { month: 'long' });
}

// The note under the chart: the best recent day, then every day an outlier
// rule left out, by reason — a dropped day is always counted, never silent.
function ceilingNote(body) {
  const parts = [];
  const best = body.recent && body.recent.best;
  if (best) parts.push('Best recent day: ' + dayLabel(best.date) + ', ' + pct(best.share) + ' of what was possible.');
  const counts = body.excluded_counts || {};
  const left = Object.keys(counts).map(function (reason) {
    return plural(counts[reason], 'day') + ' with ' + (EXCLUDED_LABELS[reason] || reason);
  });
  if (left.length) parts.push('Left out: ' + left.join(', ') + '.');
  return parts.join(' ');
}

function ceilingParams(body) {
  const sys = body.system || {};
  const parts = [oneDecimal(sys.kwp) + ' kWp', 'PR ' + Number(sys.system_loss_ratio).toFixed(2) + ' + panel temperature'];
  parts.push(sys.horizon_profile_enabled ? 'horizon on' : 'horizon off');
  if (body.installed_on) parts.push('since ' + dayLabel(body.installed_on));
  return parts.join(' · ');
}

function renderUnavailable(reason) {
  els.empty.hidden = false;
  els.empty.textContent = CEILING_NOTES[reason] || 'Seasonal ceiling is unavailable right now.';
  els.headline.textContent = '—';
  els.note.textContent = '';
  els.params.textContent = '';
  if (chart) setCeilingData(chart, [], null);
}

function renderCeiling(body) {
  if (!body || !body.available) return renderUnavailable(body && body.reason);
  const today = body.today;
  const share = today.share_of_solstice;
  els.empty.hidden = true;
  els.headline.textContent = 'A perfect day today gives at most ' + oneDecimal(today.kwh) + ' kWh';
  els.bar.style.transform = 'scaleX(' + Math.min(1, share || 0) + ')';
  els.bar.parentElement.setAttribute('aria-valuenow', String(Math.round((share || 0) * 100)));
  els.vsLabel.textContent = 'vs ' + monthName(body.solstice.date);
  els.pct.textContent = pct(share);
  els.solstice.textContent = 'of a summer-solstice day (' + oneDecimal(body.solstice.kwh) + ' kWh)';
  els.peak.textContent = oneDecimal(today.peak_kw) + ' kW';
  els.peakSub.textContent = 'of ' + oneDecimal(body.system.kwp) + ' kWp';
  const y = body.yesterday;
  els.yesterday.textContent = pct(y.share);
  els.yesterdaySub.textContent = y.share != null
    ? oneDecimal(y.measured_kwh) + ' of ' + oneDecimal(y.ceiling_kwh) + ' kWh'
    : (EXCLUDED_LABELS[y.excluded] || 'no reading');
  els.recent.textContent = pct(body.recent.mean_share);
  els.note.textContent = ceilingNote(body);
  els.params.textContent = ceilingParams(body);
  if (chart) setCeilingData(chart, body.days, today.date);
}

export async function loadCeiling() {
  try {
    renderCeiling(await jsonApi('/api/energy/ceiling'));
  } catch (_) {
    renderUnavailable('error');
  }
}
