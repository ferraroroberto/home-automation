/* Seasonal ceiling card on the Energy tab.
 *
 * Reads GET /api/energy/ceiling: today's clear-sky ceiling against the summer
 * solstice, the peak reachable against nameplate, and each measured day's share
 * of its own ceiling (yesterday, the last 30 days, and the year chart). The
 * value changes once a day, so the card loads on entering the tab and after a
 * PV-system save, never on a poll. The model: docs/solar-ceiling.md.
 */

'use strict';

import { state, els } from '../state.js';
import { jsonApi } from '../api.js';
import { plural } from '../format.js';
import { setCeilingData } from './charts.js';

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
  els.ceilingEmpty.hidden = false;
  els.ceilingEmpty.textContent = CEILING_NOTES[reason] || 'Seasonal ceiling is unavailable right now.';
  els.ceilingHeadline.textContent = '—';
  els.ceilingNote.textContent = '';
  els.ceilingParams.textContent = '';
  if (state.ceilingChart) setCeilingData(state.ceilingChart, [], null);
}

function renderCeiling(body) {
  if (!body || !body.available) return renderUnavailable(body && body.reason);
  const today = body.today;
  const share = today.share_of_solstice;
  els.ceilingEmpty.hidden = true;
  els.ceilingHeadline.textContent = 'A perfect day today gives at most ' + oneDecimal(today.kwh) + ' kWh';
  els.ceilingBar.style.transform = 'scaleX(' + Math.min(1, share || 0) + ')';
  els.ceilingBar.parentElement.setAttribute('aria-valuenow', String(Math.round((share || 0) * 100)));
  els.ceilingVsLabel.textContent = 'vs ' + monthName(body.solstice.date);
  els.ceilingPct.textContent = pct(share);
  els.ceilingSolstice.textContent = 'of a summer-solstice day (' + oneDecimal(body.solstice.kwh) + ' kWh)';
  els.ceilingPeak.textContent = oneDecimal(today.peak_kw) + ' kW';
  els.ceilingPeakSub.textContent = 'of ' + oneDecimal(body.system.kwp) + ' kWp';
  const y = body.yesterday;
  els.ceilingYesterday.textContent = pct(y.share);
  els.ceilingYesterdaySub.textContent = y.share != null
    ? oneDecimal(y.measured_kwh) + ' of ' + oneDecimal(y.ceiling_kwh) + ' kWh'
    : (EXCLUDED_LABELS[y.excluded] || 'no reading');
  els.ceilingRecent.textContent = pct(body.recent.mean_share);
  els.ceilingNote.textContent = ceilingNote(body);
  els.ceilingParams.textContent = ceilingParams(body);
  if (state.ceilingChart) setCeilingData(state.ceilingChart, body.days, today.date);
}

export async function loadCeiling() {
  try {
    renderCeiling(await jsonApi('/api/energy/ceiling'));
  } catch (_) {
    renderUnavailable('error');
  }
}
